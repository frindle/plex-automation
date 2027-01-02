"""stitch.py proof tool: EBML primitives, Void padding, a synthetic segment, cluster writing, NAL
helpers and the envelope alignment. Pure Python, no ffmpeg."""
import inspect
import json
import math
import os
import random
import struct
import subprocess
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from fractions import Fraction
from types import SimpleNamespace
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from tiering.offload import avistitch, mp4stitch  # noqa: E402
from tiering.offload import stitch as st  # noqa: E402


@pytest.mark.parametrize("v", [0, 1, 126, 127, 128, 16382, 16383, 2 ** 21, 2 ** 28 - 2, 2 ** 35])
def test_size_round_trip(v):
    b = st.enc_size(v)
    assert st.read_size(b, 0) == (v, len(b))


def test_vint_edges():
    assert st.enc_size(126) == b"\xfe"
    assert len(st.enc_size(127)) == 2           # all ones is "unknown", so 127 needs two bytes
    assert st.enc_size(5, 4) == b"\x10\x00\x00\x05"
    assert st.read_size(b"\xff", 0) == (None, 1)
    assert st.read_size(b"\x01\xff\xff\xff\xff\xff\xff\xff", 0)[0] is None
    with pytest.raises(ValueError):
        st.vint_len(0)


def test_ids():
    assert st.read_id(st.enc_id(st.CLUSTER), 0) == (st.CLUSTER, 4)
    assert st.read_id(st.enc_id(st.TSCALE), 0) == (st.TSCALE, 3)
    assert st.enc_id(st.VOID) == b"\xec"


@pytest.mark.parametrize("n", list(range(2, 21)) + [127, 128, 129, 130, 1000, 16383, 16384, 16385, 300000])
def test_void_is_exact(n):
    v = st.void(n)
    assert len(v) == n
    eid, p = st.read_id(v, 0)
    size, p = st.read_size(v, p)
    assert eid == st.VOID and p + size == n


def test_void_one_byte_is_impossible():
    with pytest.raises(ValueError):
        st.void(1)


@pytest.mark.parametrize("avail_extra", list(range(0, 24)) + [1000, 70000])
def test_pack_fills_exactly(avail_extra):
    blocks = [st.block_bytes(1, 0, True, b"x" * 50), st.block_bytes(2, 3, False, b"y" * 9)]
    need = len(st.cluster_bytes(10, blocks))
    out = st.pack_interval(10, blocks, need + avail_extra)
    assert len(out) == need + avail_extra
    assert st.pack_interval(10, blocks, need - 1) is None


def test_cluster_round_trip():
    blocks = [st.block_bytes(1, 0, True, b"key"), st.block_bytes(1, 40, False, b"delta"),
              st.block_bytes(3, 5, False, b"hello", dur=2000)]
    buf = st.cluster_bytes(123456, blocks)
    eid, p = st.read_id(buf, 0)
    size, p = st.read_size(buf, p)
    assert eid == st.CLUSTER and p + size == len(buf)
    ts, got = st.parse_cluster(buf[p:])
    assert ts == 123456
    assert got == [(1, 123456, True, b"key", None), (1, 123496, False, b"delta", None),
                   (3, 123461, True, b"hello", 2000)]


def test_laced_blocks_keep_their_lacing_when_copied():
    # a laced audio block (several frames behind a lace header) read and written again keeps its
    # lacing bits: without them a player decodes the lace header plus all frames as one frame
    frames = b"\x02" + bytes([3, 3]) + b"aaabbbccc"  # Xiph lacing: 3 frames, sizes 3, 3, rest
    raw = st.enc_size(2) + struct.pack(">hB", 7, 0x80 | 0x02) + frames
    plain = st.block_bytes(2, 9, True, b"one frame")
    buf = st.cluster_bytes(1000, [st.element(st.SIMPLEBLOCK, raw), plain])
    _, p = st.read_id(buf, 0)
    _, p = st.read_size(buf, p)
    _, got = st.parse_cluster(buf[p:])
    (tr, t, key, data, dur), second = got
    assert (tr, t, key, data, dur) == (2, 1007, True, frames, None) and data.lace == 0x02
    assert getattr(second[3], "lace", 0) == 0
    # written back: the same flags byte, as a SimpleBlock and inside a BlockGroup
    again = st.block_bytes(2, 7, True, data)
    assert again == st.element(st.SIMPLEBLOCK, raw)
    _, got2 = st.parse_cluster(st.element(st.TIMESTAMP, st.uint(0)) + st.block_bytes(2, 7, True, data, dur=32))
    assert got2[0][3] == frames and got2[0][3].lace == 0x02 and got2[0][4] == 32


def _track(num, ty, codec, **kw):
    p = st.element(st.TRACKNUMBER, st.uint(num)) + st.element(st.TRACKTYPE, st.uint(ty))
    p += st.element(st.CODECID, codec.encode())
    if "lang" in kw:
        p += st.element(st.LANGUAGE, kw["lang"].encode())
    if "uid" in kw:
        p += st.element(st.TRACKUID, st.uint(kw["uid"]))
    if "dd" in kw:
        p += st.element(st.DEFDUR, st.uint(kw["dd"]))
    if "w" in kw:
        p += st.element(st.VIDEO, st.element(st.PIXW, st.uint(kw["w"])) + st.element(st.PIXH, st.uint(kw["h"])))
    if "ch" in kw:
        p += st.element(st.AUDIO, st.element(st.SAMPFREQ, struct.pack(">d", 48000.0))
                        + st.element(st.CHANNELS, st.uint(kw["ch"]))
                        + (st.element(st.BITDEPTH, st.uint(kw["bits"])) if "bits" in kw else b""))
    if "cp" in kw:
        p += st.element(st.CODECPRIVATE, kw["cp"])
    return st.element(st.TRACKENTRY, p)


DEFAULT_TRACKS = (_track(1, 1, "V_MPEGH/ISO/HEVC", w=1920, h=800, dd=41708333)
                  + _track(2, 2, "A_EAC3", lang="fre", ch=6) + _track(3, 17, "S_TEXT/UTF8", lang="eng"))


def make_mkv(path, n_clusters=4, tracks_body=DEFAULT_TRACKS, cues=True, vdata=None, cue_idx=None, dur=8000.0, tags=b"", key=None):
    ebml = st.element(st.EBML_HDR, st.element(0x4282, b"matroska"))
    info = st.element(st.INFO, st.element(st.TSCALE, st.uint(1000000)) + st.element(st.DURATION, struct.pack(">d", dur)))
    tracks = st.element(st.TRACKS, tracks_body)
    clusters = [st.cluster_bytes(i * 2000, [st.block_bytes(1, 0, key is None or key(i), (vdata(i) if callable(vdata) else vdata) or b"k%d" % i), st.block_bytes(2, 10, False, b"a")])
                for i in range(n_clusters)]
    # SeekHead and Cues have fixed sizes, so positions can be computed with placeholders
    def seek(eid, pos):
        return st.element(st.SEEK, st.element(st.SEEKID, st.enc_id(eid)) + st.element(st.SEEKPOS, st.uint(pos, 4)))

    def seekhead(pi, pt, pc):
        return st.element(st.SEEKHEAD, seek(st.INFO, pi) + seek(st.TRACKS, pt) + seek(st.CUES, pc))
    sh_len = len(seekhead(0, 0, 0))
    pos_info = sh_len
    pos_tracks = pos_info + len(info)
    pos_cl = pos_tracks + len(tracks) + len(tags)
    rel, cur = [], pos_cl
    for c in clusters:
        rel.append(cur)
        cur += len(c)
    pos_cues = cur
    cues = st.element(st.CUES, b"".join(
        st.element(st.CUEPOINT, st.element(st.CUETIME, st.uint(i * 2000)) + st.element(
            st.CUETRACKPOS, st.element(st.CUETRACK, st.uint(1)) + st.element(st.CUECLUSTERPOS, st.uint(r))))
        for i, r in enumerate(rel) if cue_idx is None or i in cue_idx)) if cues else st.element(st.CUES, b"")
    seg = seekhead(pos_info, pos_tracks, pos_cues) + info + tracks + tags + b"".join(clusters) + cues
    data = ebml + st.enc_id(st.SEGMENT) + st.enc_size(len(seg), 8) + seg
    with open(path, "wb") as f:
        f.write(data)
    return len(ebml) + 4 + 8, rel


def _duration_tag(uid, text):
    simple = st.element(st.SIMPLETAG, st.element(st.TAGNAME, b"DURATION") + st.element(st.TAGSTRING, text.encode()))
    return st.element(st.TAGS, st.element(st.TAG, st.element(st.TARGETS, st.element(st.TAGTRACKUID, st.uint(uid))) + simple))


def _sound_why(tmp_path, tags):
    p = str(tmp_path / "s.mkv")
    body = _track(1, 1, "V_MPEG4/ISO/AVC", w=1920, h=800, uid=11) + _track(2, 2, "A_AC3", ch=6, uid=22)
    make_mkv(p, tracks_body=body, dur=2430000.0, tags=tags)  # a 40.5 min picture
    return st.rebuild_blockers(p) or ""


def test_first_sound_track_far_shorter_than_the_picture_is_refused(tmp_path):
    assert _sound_why(tmp_path, _duration_tag(22, "00:00:28.600000000")) == "first sound track ends at 29 s of 2430 s"


def test_sound_ending_a_little_early_or_unmeasured_is_not_refused(tmp_path):
    assert "sound track" not in _sound_why(tmp_path, _duration_tag(22, "00:39:50.000000000"))  # credits roll: normal
    assert "sound track" not in _sound_why(tmp_path, b"")  # no duration known
    assert "sound track" not in _sound_why(tmp_path, _duration_tag(99, "00:00:28.600000000"))  # tag of another track


def test_synthetic_segment_parses(tmp_path):
    p = str(tmp_path / "s.mkv")
    seg0, rel = make_mkv(p)
    m = st.MkvLayout(p)
    assert m.seg == seg0 and m.scale == 1000000 and m.duration == 8000.0
    assert m.tracks[1]["codec"] == "V_MPEGH/ISO/HEVC" and (m.tracks[1]["w"], m.tracks[1]["h"]) == (1920, 800)
    assert m.tracks[1]["dd"] == 41708333
    assert (m.tracks[2]["lang"], m.tracks[2]["ch"], m.tracks[2]["rate"]) == ("fra", 6, 48000.0)
    assert m.first_cluster == seg0 + rel[0]
    assert m.vcues() == [(i * 2000, seg0 + r) for i, r in enumerate(rel)]
    got = list(m.clusters(seg0 + rel[1], seg0 + rel[3]))
    assert [g[0] for g in got] == [seg0 + rel[1], seg0 + rel[2]]
    assert got[0][3][0] == (1, 2000, True, b"k1", None)
    # the same range read non-strictly up to the Cues stops cleanly
    assert len(list(m.clusters(m.first_cluster, m.end, strict=False))) == 4


def _expect_cues(m, seg0, rel):
    return m.vcues() == [(i * 2000, seg0 + r) for i, r in enumerate(rel)]


def test_a_damaged_index_size_never_reads_the_rest_of_the_file_into_memory(tmp_path, monkeypatch):
    p = str(tmp_path / "s.mkv")
    seg0, rel = make_mkv(p)
    with open(p, "r+b") as f:  # the Cues say they run on for an unknown size
        f.seek(f.read().rindex(st.enc_id(st.CUES)) + 4)
        f.write(b"\xff")
    reads, real = [], st.MkvLayout._read
    monkeypatch.setattr(st.MkvLayout, "_read", lambda self, pos, n: reads.append(n) or real(self, pos, n))
    assert _expect_cues(st.MkvLayout(p), seg0, rel)  # read to the end of the segment
    assert all(n is not None and n <= os.path.getsize(p) for n in reads)
    monkeypatch.setattr(st, "INDEX_MAX", 8)
    with pytest.raises(st.Unsupported, match="index element"):
        st.MkvLayout(p)


def _bad_seek(data, eid, pos):
    """the SeekHead entry of eid pointing at pos"""
    key = st.element(st.SEEKID, st.enc_id(eid)) + st.enc_id(st.SEEKPOS) + b"\x84"
    at = data.index(key) + len(key)
    return data[:at] + pos.to_bytes(4, "big") + data[at + 4:]


@pytest.mark.parametrize("where", ["inside a cluster", "past the end"])
def test_wrong_seekhead_entry_is_ignored_and_the_element_found_by_walking(tmp_path, where):
    # Ozark S02E06 (bad vint) and Running Point S02E09 (index out of range): the SeekHead's Cues entry
    # is not an element start / is beyond the file
    p = str(tmp_path / "s.mkv")
    seg0, rel = make_mkv(p)
    data = open(p, "rb").read()
    at = rel[1] + 4 + 5  # the first byte after a cluster's id, size and Timestamp header
    pos = 10 ** 8 if where == "past the end" else at
    for eid in (st.INFO, st.TRACKS, st.CUES):
        data = _bad_seek(data, eid, pos)
    open(p, "wb").write(data)
    m = st.MkvLayout(p)
    assert m.scale == 1000000 and m.tracks[1]["codec"] == "V_MPEGH/ISO/HEVC" and _expect_cues(m, seg0, rel)
    assert st.rebuild_blockers(p) != "not Matroska stitch can read"


def test_cut_off_cues_keeps_its_cue_points_and_indexes_the_rest_from_block_headers(tmp_path):
    # Ozark S01E10: element overruns its parent inside Cues
    p = str(tmp_path / "s.mkv")
    seg0, rel = make_mkv(p, n_clusters=6)
    data = open(p, "rb").read()
    open(p, "wb").write(data[:-9])  # inside the last CuePoint
    m = st.MkvLayout(p)
    assert len(m.cue_refs) == 5 and m.cues_crc is None and _expect_cues(m, seg0, rel)
    with pytest.raises(ValueError):
        st.cue_refs(data[-60:])  # strict stays strict
    open(p, "wb").write(data[:-9 - 20])  # inside the first cue points
    assert _expect_cues(st.MkvLayout(p), seg0, rel)
    open(p, "wb").write(data[:data.rindex(st.enc_id(st.CUES))])  # the whole Cues cut off, the SeekHead still names it
    assert _expect_cues(st.MkvLayout(p), seg0, rel)


def _damage_cues(data):
    """the empty Cues of make_mkv(cues=False) holding one CuePoint that overruns it; the Segment of unknown size so
    clusters can follow"""
    cues = st.enc_id(st.CUES) + b"\x80"
    assert data.count(cues) == 1
    data = data.replace(cues, st.enc_id(st.CUES) + b"\x83\xbb\x85\x00")
    at = data.index(st.enc_id(st.SEGMENT)) + 4
    return data[:at] + b"\x01\xff\xff\xff\xff\xff\xff\xff" + data[at + 8:]


def test_damaged_cues_are_indexed_from_block_headers_incl_block_groups_and_unknown_size_clusters(tmp_path):
    p = str(tmp_path / "s.mkv")
    # cluster 1 with unknown size
    hdr = st.enc_id(st.CLUSTER) + st.enc_size(len(st.cluster_bytes(2000, [st.block_bytes(1, 0, True, b"k1"),
                                                                          st.block_bytes(2, 10, False, b"a")])) - 8, 4)
    seg0, rel = make_mkv(p, cues=False)
    data = bytearray(open(p, "rb").read())
    i = data.index(hdr)
    data[i + 4:i + 8] = b"\x1f\xff\xff\xff"
    open(p, "wb").write(_damage_cues(bytes(data)))
    m = st.MkvLayout(p)
    assert m.cue_refs == [] and _expect_cues(m, seg0, rel)
    # a BlockGroup keyframe, a BlockGroup delta (ReferenceBlock), a cluster whose keyframe is its second block
    c = [st.cluster_bytes(0, [st.element(st.BLOCKGROUP, st.element(st.BLOCK, st.enc_size(1) + b"\x00\x00\x00k") + st.element(st.BLOCKDUR, st.uint(5)))]),
         st.cluster_bytes(1000, [st.element(st.BLOCKGROUP, st.element(st.BLOCK, st.enc_size(1) + b"\x00\x00\x00d") + st.element(st.REFBLOCK, st.uint(1)))]),
         st.cluster_bytes(2000, [st.block_bytes(2, 0, True, b"a"), st.block_bytes(1, 7, True, b"k")])]
    q = str(tmp_path / "g.mkv")
    make_mkv(q, n_clusters=0, cues=False)
    d = _damage_cues(open(q, "rb").read())
    open(q, "wb").write(d + b"".join(c))
    assert st.MkvLayout(q).vcues() == [(0, len(d)), (2007, len(d) + len(c[0]) + len(c[1]))]


def test_cluster_size_short_of_its_bytes_refuses_and_padding_after_the_segment_reads(tmp_path):
    # the Ozark files: a cluster holds 16 KiB its size does not cover, so the next element starts mid-block. Players
    # resync past it, but the cue offsets after it are off by that much: the gate keeps refusing such a file.
    p = str(tmp_path / "s.mkv")
    make_mkv(p, vdata=bytes(8))
    data = open(p, "rb").read()
    c0 = st.cluster_bytes(0, [st.block_bytes(1, 0, True, bytes(8)), st.block_bytes(2, 10, False, b"a")])
    i = data.index(st.enc_id(st.CLUSTER) + st.enc_size(len(c0) - 8, 4))
    data = data[:i + 4] + st.enc_size(len(c0) - 8 - 12, 4) + data[i + 8:]
    open(p, "wb").write(data.replace(st.enc_id(st.CUES), b"\x12\x54\xc3\x67", 1))  # no Cues in the SeekHead: the walk reads every cluster
    assert "not Matroska stitch can read" in st.rebuild_blockers(p)
    q = str(tmp_path / "t.mkv")
    make_mkv(q)
    open(q, "ab").write(bytes(16))  # padding after the Segment
    assert st.MkvLayout(q).vcues()


def test_audio_encoders_cover_mp2_mp3_and_pcm_by_bit_depth():
    a = lambda codec, bits=0: st.audio_enc({"codec": codec, "bits": bits})  # noqa: E731
    assert (a("A_MPEG/L2"), a("A_MPEG/L3"), a("A_EAC3")) == ("mp2", "libmp3lame", "eac3")
    assert (a("A_PCM/INT/LIT", 16), a("A_PCM/INT/LIT", 24), a("A_PCM/INT/BIG", 24)) == \
        ("pcm_s16le", "pcm_s24le", "pcm_s24be")
    assert a("A_PCM/FLOAT/IEEE", 32) == "pcm_f32le"
    # PCM of a depth nothing makes, or one the file does not state, has no encoder
    assert a("A_PCM/INT/LIT", 20) is None and a("A_PCM/INT/LIT") is None
    assert a("A_REAL/COOK") is None and a("A_VORBIS") == "libvorbis" and a("A_AAC/MPEG4/LC") == "aac" and a("A_PCM/INT/LIT", 16) and "A_PCM/INT/LIT" in st.LOSSLESS


def test_mpeg_audio_below_32_khz_takes_the_lower_rates():
    assert st.fixed_kbps({"codec": "A_MPEG/L2", "rate": 24000.0})[-1] == 160
    assert st.fixed_kbps({"codec": "A_MPEG/L3", "rate": 48000.0})[-1] == 320
    assert st.fixed_kbps({"codec": "A_AC3", "rate": 48000.0}) is st.AC3_KBPS
    assert st.fixed_kbps({"codec": "A_AAC", "rate": 48000.0}) is None


def test_dts_rates_hold_the_frame_and_stay_in_the_cores_table():
    t = {"codec": "A_DTS", "ch": 6, "rate": 48000.0}
    k = st.fixed_kbps(t)
    assert k[0] == 768 and k[-1] == 1536  # dcaenc: 7149 bits a frame for 5.1 is 670 kbit/s at 48 kHz
    assert st.fixed_kbps(dict(t, ch=2))[0] == 320  # a DTS-HD MA track's 3.8 Mbit/s snaps to 1536, not to a rate dcaenc refuses
    assert min(k, key=lambda x: abs(x * 1000 - 3843453)) == 1536


def test_encoder_lead_cancels_the_delay_a_container_states():
    t = {"codec": "A_AC3", "rate": 48000.0, "ch": 2}
    assert st.enc_lead(t, 0.0) == 256 / 48000  # a track that states no delay: the stretch is moved on by the encoder's own
    assert abs(st.enc_lead(t, -256 / 48000)) < 1e-9  # one that does (ffmpeg-made): the seek's -so already moved it
    assert st.enc_lead({"codec": "A_FLAC", "rate": 48000.0, "ch": 2}, 0.0) == 0.0
    assert st.enc_lead(dict(t, rate=44100.0), 0.0) == 256 / 44100


def test_opus_encode_starts_a_frame_early_and_moves_back():
    t = {"codec": "A_OPUS", "rate": 48000.0, "ch": 2}
    assert st.enc_pad(t) == 0.02 and st.enc_lead(t, -0.007) == st.enc_lead(t, 0.0) == -0.02  # the same whatever the track states
    assert st.enc_pad({"codec": "A_AC3", "rate": 48000.0, "ch": 2}) == 0.0


def test_implicit_sbr_takes_its_output_rate_from_the_probe():
    t = {"codec": "A_AAC", "rate": 24000.0, "ch": 2, "private": bytes([0x13, 0x10])}  # LC, 24 kHz, stereo: no extension
    assert st.aac_core(t)[1] is None and st.fdk_profile(t) is None  # plain LC: it would decode 19 ms late under the SBR track
    assert st.sbr_rate(t, {"profile": "HE-AAC", "sample_rate": "48000"}) == 48000.0
    t["orate"] = 48000.0
    assert st.fdk_profile(t) == 5 and st.sbr_rate(t, {"profile": "HE-AAC", "sample_rate": "48000"}) is None
    t2 = dict(t, orate=None)
    assert st.sbr_rate(t2, {"profile": "LC", "sample_rate": "24000"}) is None and st.sbr_rate(t2, None) is None
    assert st.sbr_rate(t2, {"profile": "HE-AAC", "sample_rate": "x"}) is None


def test_parse_tracks_reads_the_bit_depth(tmp_path):
    p = str(tmp_path / "pcm.mkv")
    make_mkv(p, tracks_body=_track(1, 1, "V_MPEG4/ISO/AVC", w=640, h=360) + _track(2, 2, "A_PCM/INT/LIT", ch=2, bits=24))
    m = st.MkvLayout(p)
    try:
        assert (m.tracks[2]["bits"], m.tracks[1]["bits"]) == (24, 0)
    finally:
        m.f.close()


@pytest.mark.parametrize("body,cues,why", [
    (DEFAULT_TRACKS, True, None),
    (_track(1, 1, "V_MPEG4/ISO/AVC", w=640, h=360) + _track(2, 2, "A_PCM/INT/LIT", ch=2, bits=16), True, None),
    (_track(1, 1, "V_AV1", w=640, h=360) + _track(2, 2, "A_OPUS", ch=2), True, "AV1 key frame cannot be read"),
    (_track(1, 1, "V_VP8", w=640, h=360) + _track(2, 2, "A_OPUS", ch=2), True, "video codec V_VP8"),
    (_track(1, 1, "V_MPEGH/ISO/HEVC", w=640, h=360) + _track(2, 2, "A_REAL/COOK", ch=2), True,
     "no encoder for audio A_REAL/COOK"),
    (_track(1, 1, "V_MPEGH/ISO/HEVC", w=640, h=360) + _track(2, 2, "A_PCM/INT/LIT", ch=2, bits=20), True,
     "no encoder for audio A_PCM/INT/LIT/20"),
    (_track(1, 1, "V_MPEGH/ISO/HEVC", w=640, h=360) + _track(2, 1, "V_MPEGH/ISO/HEVC", w=640, h=360), True, None),
    (_track(1, 1, "V_MPEGH/ISO/HEVC", w=640, h=360) + _track(2, 1, "V_AV1", w=640, h=360), True,
     "video codec V_AV1 on video track 2"),
    (_track(1, 1, "V_MPEGH/ISO/HEVC", w=640, h=360) + _track(2, 18, "B_VOBBTN"), True, "track type 18"),
    (DEFAULT_TRACKS, False, "fewer than 2 video cues"),
])
def test_rebuild_blockers(tmp_path, body, cues, why):
    p = str(tmp_path / "f.mkv")
    make_mkv(p, tracks_body=body, cues=cues)
    assert st.rebuild_blockers(p) == why


def test_rebuild_blockers_refuses_a_single_video_cue(tmp_path):
    p = str(tmp_path / "f.mkv")
    make_mkv(p, n_clusters=1)
    assert st.rebuild_blockers(p) == "fewer than 2 video cues"


def _punched(tmp_path, dur=80000.0, **kw):
    """a stub beside its kept cues: keep_cues ran on the whole file, then a middle of it reads zeros"""
    p = str(tmp_path / "id1.mkv")
    make_mkv(p, n_clusters=40, dur=dur, **kw)
    assert st.keep_cues(p) is None
    pos = [q for _t, q in st.MkvLayout(p).vcues()]
    with open(p, "r+b") as f:
        f.seek(pos[5])
        f.write(bytes(pos[35] - pos[5]))
    return p


def test_cues_that_stop_early_are_walked_from_the_cluster_headers(tmp_path):
    p = str(tmp_path / "f.mkv")
    make_mkv(p, n_clusters=40, cue_idx=range(5), dur=80000.0)  # cues cover 0-8 s of an 80 s file
    assert st.rebuild_blockers(p) is None
    assert len(st.MkvLayout(p).vcues()) == 5  # a layout takes the kept record only, never a walk's memory


def test_a_header_duration_longer_than_the_data_does_not_refuse(tmp_path):
    p = str(tmp_path / "f.mkv")
    make_mkv(p, n_clusters=20, dur=200000.0)  # complete Cues, data ends at 38 s
    assert st.rebuild_blockers(p) is None


def test_a_cut_off_copy_with_a_long_header_is_still_refused(tmp_path):
    p = str(tmp_path / "f.mkv")
    make_mkv(p, n_clusters=20, cue_idx=range(10), dur=200000.0)
    os.truncate(p, os.path.getsize(p) - len(st.element(st.CUES, b"")) - 1)  # the last clusters are all there; the Segment size still says more
    assert (st.rebuild_blockers(p) or "").startswith("video cues stop")


def test_a_cluster_size_past_the_end_is_no_proof_of_where_the_data_ends(tmp_path):
    p = str(tmp_path / "f.mkv")
    make_mkv(p, n_clusters=20, cue_idx=range(10), dur=200000.0)
    m = st.MkvLayout(p)
    at = m.seg + m._key_cues(1)[12][2]
    with open(p, "r+b") as f:
        f.seek(at)
        _, q = st.read_id(h := f.read(16), 0)
        _, e = st.read_size(h, q)
        f.seek(at + q)
        f.write(((1 << 7 * (e - q)) | (1 << 7 * (e - q)) - 2).to_bytes(e - q, "big"))  # the largest size its field holds
    assert (st.rebuild_blockers(p) or "").startswith("video cues stop")


def test_a_long_header_on_a_punched_stub_needs_the_kept_end(tmp_path):
    p = _punched(tmp_path, dur=200000.0)
    assert st.rebuild_blockers(p) is None
    side = st.cues_path(p)
    d = json.load(open(side))
    del d["end"]
    json.dump(d, open(side, "w"))
    assert st.rebuild_blockers(p).startswith("video cues stop at")


def test_a_tail_without_keys_is_still_refused_and_a_failed_walk_says_so(tmp_path, monkeypatch):
    p = str(tmp_path / "f.mkv")
    make_mkv(p, n_clusters=100, cue_idx=range(10), dur=200000.0, key=lambda i: i < 10)
    assert st.rebuild_blockers(p) == "video cues stop at 18 s of 198 s"
    q = str(tmp_path / "g.mkv")
    make_mkv(q, n_clusters=40, cue_idx=range(5), dur=80000.0)

    def boom(*a, **k):
        raise st.Unsupported("boom")
    monkeypatch.setattr(st.MkvLayout, "_key_cues", boom)
    assert st.rebuild_blockers(q) == "video cues stop at 8 s of 80 s (cluster walk failed: boom)"


def test_a_cue_gap_is_walked_too(tmp_path):
    p = str(tmp_path / "f.mkv")
    make_mkv(p, n_clusters=40, cue_idx={0, 1, 2, 35, 36, 37, 38, 39}, dur=80000.0)
    assert st.rebuild_blockers(p) is None


def test_kept_cues_serve_a_punched_stub_and_a_missing_or_damaged_file_refuses(tmp_path):
    p = _punched(tmp_path, cue_idx=range(5))
    assert st.rebuild_blockers(p) is None  # no walk possible (zeros), the kept entries carry it
    assert len(st.MkvLayout(p).vcues()) == 40
    side = st.cues_path(p)
    good = open(side).read()
    open(side, "w").write(good.replace('"cues": [[', '"cues": [[1, ', 1))  # changed entries: the sum differs
    assert st.rebuild_blockers(p).startswith("video cues stop at 8 s of 80 s")
    open(side, "w").write("{")
    assert st.rebuild_blockers(p).startswith("video cues stop at 8 s of 80 s")
    os.unlink(side)
    assert st.rebuild_blockers(p).startswith("video cues stop at 8 s of 80 s")


def test_kept_cues_are_for_one_file_only(tmp_path):
    p = _punched(tmp_path, cue_idx=range(5))
    with open(p, "ab") as f:
        f.write(b"\0")  # another size: an outdated record
    assert st.rebuild_blockers(p).startswith("video cues stop at 8 s of 80 s")


def test_a_file_with_nothing_missing_keeps_no_cues(tmp_path):
    p = str(tmp_path / "id2.mkv")
    make_mkv(p, n_clusters=40, dur=80000.0)
    assert st.keep_cues(p) is None and not os.path.exists(st.cues_path(p))


def test_rebuild_blockers_refuses_avi_and_garbage(tmp_path):
    for name, data in (("a.avi", b"RIFF\0\0\0\0AVI LIST" + b"\0" * 100), ("e.mkv", b"")):
        p = tmp_path / name
        p.write_bytes(data)
        assert st.rebuild_blockers(str(p)).startswith(
            "avi stitch cannot read" if name.endswith(".avi") else "not Matroska stitch can read")


def test_cluster_range_rejects_other_elements(tmp_path):
    p = str(tmp_path / "s.mkv")
    seg0, rel = make_mkv(p)
    m = st.MkvLayout(p)
    with pytest.raises(st.Unsupported):
        list(m.clusters(seg0 + rel[0], m.end))


def test_gap_clusters_repacked_into_same_range(tmp_path):
    p = str(tmp_path / "s.mkv")
    seg0, rel = make_mkv(p)
    A, B = seg0 + rel[1], seg0 + rel[3]
    avail_each = [rel[2] - rel[1], rel[3] - rel[2]]
    new = b"".join(st.pack_interval(t, [st.block_bytes(1, 0, True, b"z" * 5)], n) for t, n in zip((2000, 4000), avail_each))
    assert len(new) == B - A
    data = bytearray(open(p, "rb").read())
    data[A:B] = new
    open(p, "wb").write(bytes(data))
    m = st.MkvLayout(p)
    assert [c[0] for c in m.clusters(A, B)] == [A, seg0 + rel[2]]
    assert m.vcues()[1][1] == A


def test_nal_length_conversion():
    nals = [b"\x40\x01abc", b"\x42\x01" + b"z" * 300]
    four = st.length_prefixed(nals, 4)
    two = st.convert_nal_length(four, 4, 2)
    assert two == st.length_prefixed(nals, 2)
    assert st.convert_nal_length(two, 2, 4) == four
    assert list(st.split_nals(four, 4)) == nals
    with pytest.raises(ValueError):
        st.convert_nal_length(four, 4, 1)
    assert st.convert_nal_length(four, 4, 4) is four


def test_cra_to_bla():
    cra = bytes([21 << 1, 0x01]) + b"payload"
    bla = st.cra_to_bla(cra)
    assert bla[0] >> 1 == 16 and bla[1:] == cra[1:]
    # forbidden bit and the layer id's high bit are kept
    assert st.cra_to_bla(bytes([0x80 | (21 << 1) | 1, 0x09]))[0] == 0x80 | (16 << 1) | 1
    idr = bytes([19 << 1, 1, 9])
    assert st.cra_to_bla(idr) == idr
    assert st.nal_class("V_MPEGH/ISO/HEVC", 21) == "CRA" and st.nal_class("V_MPEGH/ISO/HEVC", 19) == "IDR"
    assert st.first_picture_nal("V_MPEGH/ISO/HEVC", st.length_prefixed([bytes([39 << 1, 1, 0]), cra], 4), 4) == 21


def test_hvcc_and_avcc_parse():
    vps, sps, pps = bytes([32 << 1, 1, 1]), bytes([33 << 1, 1, 2]), bytes([34 << 1, 1, 3])
    hv = bytearray(22) + bytes([3])
    hv[21] = 0xFC | 3
    for t, n in ((32, vps), (33, sps), (34, pps)):
        hv += bytes([0x80 | t]) + struct.pack(">H", 1) + struct.pack(">H", len(n)) + n
    r = st.parse_cp("V_MPEGH/ISO/HEVC", bytes(hv))
    assert r == {"nal_len": 4, "nals": [vps, sps, pps]}
    s, p = bytes([0x67, 100, 0, 40]), bytes([0x68, 0xEE])
    av = bytes([1, 100, 0, 40, 0xFC | 1, 0xE0 | 1]) + struct.pack(">H", len(s)) + s + b"\x01" + struct.pack(">H", len(p)) + p
    assert st.parse_cp("V_MPEG4/ISO/AVC", av) == {"nal_len": 2, "nals": [s, p]}


def test_h264_pps_flags():
    # pps id 0, sps id 0, cabac 1, ..., weighted_pred 1, transform_8x8_mode 1
    bits = "1110" "1111" "00" "111" "000" "1" "1"  # ... transform_8x8_mode, stop bit
    bits += "0" * (-len(bits) % 8)
    raw = bytes([0x68]) + int(bits, 2).to_bytes(len(bits) // 8, "big")
    info = st.h264_pps_info(raw)
    assert info.get("cabac") == 1 and info.get("weighted") == 1 and info.get("t8x8") == 1


def test_alignment_finds_known_lag():
    rng = random.Random(7)
    sig = [abs(rng.gauss(0, 1)) * (1 + (i // 40) % 3) for i in range(3000)]
    n, maxlag, start = 1200, 300, 800
    a = sig[start:start + n]
    for lag in (-250, -17, 0, 42, 299):
        b = sig[start - lag - maxlag:start - lag - maxlag + n + 2 * maxlag]
        got, score = st.best_lag(a, b, maxlag)
        assert got == lag and score > 0.99
    noise = [rng.random() for _ in range(n + 2 * maxlag)]
    assert st.best_lag(a, noise, maxlag)[1] < 0.3


class FakeAlign:
    """align() answers per window: the short one before the gap, the full one, the one after the gap"""
    def __init__(self, short, full, after):
        self.short, self.full, self.after, self.calls = short, full, after, []

    def __call__(self, po, pr, ws, wlen, search=15.0, off0=0.0, reads=None, fine=False):
        kind = "after" if search == 2.0 else "short" if wlen == st.QUICK_ALIGN_S else "full"
        self.calls.append(kind)
        return getattr(self, kind)


def test_find_offset_keeps_a_clear_short_match_confirmed_after_the_gap(monkeypatch):
    fa = FakeAlign(short=(1.25, 0.9), full=(1.0, 0.7), after=(1.26, 0.8))
    monkeypatch.setattr(st, "align", fa)
    rep = {}
    assert st.find_offset("o", "r", 600.0, 700.0, 20.0, rep) == 1.25
    assert fa.calls == ["short", "after"]  # no 90 s read of the replacement
    assert rep["align"]["window_s"] == st.QUICK_ALIGN_S


def test_find_offset_uses_the_full_window_when_the_short_one_is_unclear_or_unconfirmed(monkeypatch):
    for short in ((1.0, 0.4), (9.0, 0.9)):  # unclear; clear but the audio after the gap disagrees
        fa = FakeAlign(short=short, full=(1.0, 0.7), after=(1.0, 0.9))
        monkeypatch.setattr(st, "align", fa)
        rep = {}
        assert st.find_offset("o", "r", 600.0, 700.0, 20.0, rep) == 1.0
        assert "full" in fa.calls and rep["align"]["window_s"] == 90.0 and rep["align"]["path"] == "full"


def test_find_offset_refuses_like_before(monkeypatch):
    monkeypatch.setattr(st, "align", FakeAlign(short=(1.0, 0.2), full=(1.0, 0.2), after=(1.0, 0.9)))
    with pytest.raises(st.Refuse):
        st.find_offset("o", "r", 600.0, 700.0, 20.0, {})
    monkeypatch.setattr(st, "align", FakeAlign(short=(1.0, 0.9), full=(1.0, 0.7), after=(1.5, 0.9)))
    with pytest.raises(st.Refuse):
        st.find_offset("o", "r", 600.0, 700.0, 20.0, {})  # other cut: the audio after the gap moved
    with pytest.raises(st.Refuse):
        st.find_offset("o", "r", st.BEFORE_GAP_S - 0.1, 700.0, 20.0, {}, pre=st.SEAM_AUDIO_MAX_S)  # under 10 s of audio before the gap
    monkeypatch.setattr(st, "align", FakeAlign(short=(1.0, 0.9), full=(1.0, 0.9), after=(1.0, 0.9)))
    for pre in (2.0, st.SEAM_AUDIO_MAX_S):  # an MP4's sound may end that long before the gap
        assert st.find_offset("o", "r", st.BEFORE_GAP_S, 700.0, 20.0, {}, pre=pre) == 1.0  # the least a fully remote file keeps


def test_an_original_window_that_decoded_to_nothing_is_a_read_error_not_a_division(monkeypatch):
    # live rebuild abc275af (12-22): ZeroDivisionError in the plan; best_lag took the mean of an empty envelope
    with pytest.raises(st.ToolError, match="decoded to nothing"):
        st.best_lag([], [1.0, 2.0], 5)
    monkeypatch.setattr(st, "envelope", lambda path, start, dur, track=0, rate=1000: [] if path == "o" else [1] * 5000)
    with pytest.raises(st.ToolError):
        st.align("o", "r", 600.0, 20.0)  # fewer than 10 samples pool to nothing as well
    monkeypatch.setattr(st, "envelope", lambda path, start, dur, track=0, rate=1000: [5] * 7 if path == "o" else [1] * 5000)
    with pytest.raises(st.ToolError):
        st.align("o", "r", 600.0, 20.0)


def test_hdr_meta_reads_an_unset_rational_as_no_mastering_display(monkeypatch):
    def probe(vals):
        sd = [{"side_data_type": "Mastering display metadata", **{k: v for k, v in zip(st.MASTER_KEYS, vals)}},
              {"side_data_type": "Content light level metadata", "max_content": 1000, "max_average": 400}]
        return lambda path, *a: {"frames": [{"side_data_list": sd}]}
    good = ["13250/50000", "34500/50000", "7500/50000", "3000/50000", "34000/50000", "16000/50000", "15635/50000", "16450/50000",
            "10000000/10000", "1/10000"]
    monkeypatch.setattr(st, "ffprobe_json", probe(good))
    assert st.hdr_meta("x")["master"] == "G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)"
    monkeypatch.setattr(st, "ffprobe_json", probe(good[:9] + ["0/0"]))
    got = st.hdr_meta("x")
    assert got["master"] is None and got["cll"] == "1000,400"


def test_match_offsets_and_pool():
    o = [(1.0, True, b"a", None), (2.0, False, b"b", None), (3.0, False, b"c", None)]
    r = [(5.01, True, b"a", None), (6.01, False, b"b", None), (9.0, False, b"x", None)]
    assert st.match_offsets(o, r, 4.0) == [pytest.approx(4.01), pytest.approx(4.01)]
    assert st.pool([1, 3, 5, 7], 2) == [2.0, 6.0]


def test_pick_stream_language_and_fallback():
    streams = [{"codec_type": "video"}, {"codec_type": "audio", "codec_name": "ac3", "tags": {"language": "eng"}},
               {"codec_type": "audio", "codec_name": "eac3", "tags": {"language": "fre"}}]
    assert st.pick_stream(streams, "audio", "fra", set(), "eac3") == (1, "")
    idx, note = st.pick_stream(streams, "audio", "deu", set())
    assert idx == 0 and "no deu" in note
    assert st.pick_stream(streams, "subtitle", "eng", set())[0] is None


def test_pick_stream_with_no_language_match_still_takes_the_main_track_of_the_right_kind():
    # a donor whose tracks carry no language tag, a commentary first: our English main sound is never fed from it
    def a(ch, comment=False):
        return {"codec_type": "audio", "codec_name": "ac3", "channels": ch, "disposition": {"comment": int(comment)}}
    streams = [{"codec_type": "video"}, a(2, True), a(6)]
    used = set()
    i, note = st.pick_stream(streams, "audio", "eng", used, "ac3", och=6)
    assert i == 1 and "eng" in note
    used.add(i)
    assert st.pick_stream(streams, "audio", "eng", used, "ac3", och=2, ocomment=True)[0] == 0  # our commentary, theirs


def test_pick_stream_keeps_the_donors_first_track_for_a_foreign_track_of_ours():
    # sv here, swe in the donor: no match by spelling, the English dub must not outrank the donor's first track
    streams = [{"codec_type": "video"}, _snd("ac3", 6, "swe"), _snd("ac3", 6, "eng")]
    used, got = set(), []
    for lang in ("sv", "eng"):
        i, _ = st.pick_stream(streams, "audio", lang, used, "ac3", och=6)
        used.add(i)
        got.append(i)
    assert got == [0, 1]


def test_pick_stream_without_a_language_match_ranks_a_commentary_last_even_with_more_channels():
    streams = [{"codec_type": "video"}, {**_snd("ac3", 6), "disposition": {"comment": 1}}, _snd("ac3", 6)]
    assert st.pick_stream(streams, "audio", "eng", set(), "ac3", och=2)[0] == 1


def _snd(codec, ch, lang=None):
    return {"codec_type": "audio", "codec_name": codec, "channels": ch, "tags": {"language": lang} if lang else {}}


@pytest.mark.parametrize("lang, donor, ours, want", [
    # a track of ours with no language tag never lands on a foreign donor track while an English one exists
    ("und", [_snd("truehd", 8, "eng"), _snd("ac3", 6, "fra")], [("truehd", 8, False), ("ac3", 6, False)], [0, 0]),
    ("und", [_snd("truehd", 6, "eng"), _snd("truehd", 6, "ita")], [("ac3", 6, False), ("truehd", 6, True)], [0, 0]),
    ("und", [_snd("ac3", 6, "eng"), _snd("truehd", 6, "ita")], [("ac3", 6, False), ("truehd", 6, True)], [0, 0]),
    # a foreign track of ours: the donor's first track, whatever stands behind it
    ("sv", [_snd("ac3", 2, "swe"), _snd("truehd", 8, "eng")], [("truehd", 8, True)], [0]),
    ("sv", [{**_snd("ac3", 6, "swe"), "disposition": {"comment": 1}}, _snd("ac3", 6, "eng")], [("ac3", 6, False)], [0]),
    ("eng", [_snd("ac3", 6, "fra"), _snd("ac3", 6)], [("ac3", 6, False)], [1]),
    ("eng", [_snd("ac3", 2), _snd("ac3", 6), _snd("truehd", 6)], [("truehd", 6, True)], [0]),
    # an untagged donor: ties stay with its first track, not an unused track of unknown content
    ("eng", [_snd("truehd", 8), _snd("ac3", 2), _snd("ac3", 6)], [("truehd", 8, True), ("ac3", 6, False)], [0, 0]),
])
def test_pick_stream_without_a_language_match_prefers_english_and_the_first_track(lang, donor, ours, want):
    streams = [{"codec_type": "video"}] + donor
    used, got = set(), []
    for codec, ch, lossless in ours:
        i, _ = st.pick_stream(streams, "audio", lang, used, codec, och=ch, olossless=lossless)
        used.add(i)
        got.append(i)
    assert got == want


def test_pick_stream_takes_the_surround_main_track_not_an_unused_stereo_one():
    # the release of row 1e5babf2 (job 1144): FLAC stereo, DTS-HD MA 5.1, two AC-3 commentaries.
    # Ours: DTS-HD MA 5.1 then an E-AC3 5.1 copy of the same mix, then a commentary.
    def a(codec, ch, comment=False):
        return {"codec_type": "audio", "codec_name": codec, "channels": ch,
                "tags": {"language": "eng"}, "disposition": {"comment": int(comment)}}
    streams = [{"codec_type": "video"}, a("flac", 2), a("dts", 6), a("ac3", 2, True), a("ac3", 2, True)]
    used = set()
    i, _ = st.pick_stream(streams, "audio", "eng", used, "dts", och=6)
    assert i == 1
    used.add(i)
    i, _ = st.pick_stream(streams, "audio", "eng", used, "eac3", och=6)
    assert i == 1  # the same 5.1 source again, never the stereo FLAC
    i, _ = st.pick_stream(streams, "audio", "eng", used, "ac3", och=2, ocomment=True)
    assert i == 2
    used.add(i)
    assert st.pick_stream(streams, "audio", "eng", used, "ac3", och=2, ocomment=True)[0] == 3
    # a stereo track of ours still takes the unused stereo main track
    assert st.pick_stream(streams, "audio", "eng", used, "aac", och=2)[0] == 0


def test_pick_stream_feeds_a_lossless_track_from_the_lossless_stream_and_reads_commentary_titles():
    def a(codec, ch, profile=None, title=None):
        s = {"codec_type": "audio", "codec_name": codec, "channels": ch, "tags": {"language": "eng"}}
        if profile:
            s["profile"] = profile
        if title:
            s["tags"]["title"] = title
        return s
    streams = [a("eac3", 6), a("dts", 6, "DTS-HD MA"), a("ac3", 2, title="Director's Commentary"), a("ac3", 2)]
    ours_truehd = {"codec_name": "truehd", "channels": 6}
    assert st._is_lossless(ours_truehd) and st._is_lossless(streams[1]) and not st._is_lossless(streams[0])
    # our TrueHD 5.1 is made from the DTS-HD MA 5.1, not the lossy E-AC3 listed first
    assert st.pick_stream(streams, "audio", "eng", set(), "truehd", och=6, olossless=True)[0] == 1
    # a lossy 5.1 of ours keeps taking the first 5.1
    assert st.pick_stream(streams, "audio", "eng", set(), "eac3", och=6)[0] == 0
    # a commentary named only by its title is a commentary: our stereo downmix never gets it
    assert st._is_comment(streams[2]) and not st._is_comment(streams[3])
    assert st.pick_stream(streams, "audio", "eng", {0, 1}, "ac3", och=2)[0] == 3
    assert st.pick_stream(streams, "audio", "eng", {0, 1}, "ac3", och=2, ocomment=True)[0] == 2
    # subtitles: the commentary key does not apply
    subs = [{"codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng", "title": "Commentary"}},
            {"codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng"}}]
    assert st.pick_stream(subs, "subtitle", "eng", set(), "subrip")[0] == 0


def test_audio_stored_ahead_of_the_keyframe_stays_in_its_cluster():
    # Cues at 1000 and 2000, gap ends at 3000. Like mkvmerge, each cluster holds the audio frames
    # (32 ticks apart) from 32 ticks before its keyframe on.
    ivt, end_t = [1000, 2000], 3000
    iv0 = [(1, 1000)] + [(2, t) for t in range(968, 1968, 32)]
    iv1 = [(1, 2000)] + [(2, t) for t in range(1968, 2968, 32)]
    lay = st.aux_layout([iv0, iv1], [(1, 3000), (2, 2968), (2, 3000)], 1, ivt, end_t)
    assert lay[2] == (968, 2968, [968, 1968])
    where = lambda t: st.place(2, t, lay, ivt, end_t, 2)  # noqa: E731
    assert where(936) is None            # kept in the cluster before A
    assert where(968) == 0 and where(1936) == 0
    assert where(1968) == 1 and where(2936) == 1
    assert where(2968) is None           # kept in the cluster at B
    # a replacement packet 1 tick off the original's time lands in the same interval
    assert where(967) == 0 and where(1967) == 1


def test_track_without_packets_in_the_gap_splits_by_cue():
    ivt, end_t = [1000, 2000], 3000
    lay = st.aux_layout([[(1, 1000)], [(1, 2000)]], [], 1, ivt, end_t)
    assert lay == {}
    assert st.place(3, 1500, lay, ivt, end_t, 2) == 0
    assert st.place(3, 2500, lay, ivt, end_t, 2) == 1
    assert st.place(3, 3000, lay, ivt, end_t, 2) is None


HEVC = "V_MPEGH/ISO/HEVC"


def _au(*types, n=4):
    """an HEVC access unit, length-prefixed, one NAL per type"""
    return b"".join(st.length_prefixed([bytes([t << 1, 1]) + b"\x80payload"], n) for t in types)


def test_a_tool_run_with_no_limit_of_its_own_still_ends(monkeypatch):
    # a probe that hangs (a GPU tool stuck in its driver) fails its step: it does not hold the rebuild for good
    monkeypatch.setattr(st, "RUN_S", 1, raising=False)
    t = time.monotonic()
    with pytest.raises(st.ToolError, match="still running after 1 s"):
        st.run(["sleep", "30"])
    assert time.monotonic() - t < 15


def test_retime_maps_by_display_rank():
    # decode order I P B B -> display ranks 0 3 1 2
    assert st.retime([0, 125, 42, 83], [1000, 1083, 1042, 1125]) == [1000, 1125, 1042, 1083]


def test_retime_refuses_a_missing_frame():
    with pytest.raises(st.ToolError):
        st.retime([0, 42, 83], [1000, 1042, 1083, 1125])


def test_bla_patches_every_cra_slice_and_nothing_else():
    data = _au(35, 39, 21, 21)                  # AUD, SEI, two CRA slices
    patches = st.bla_patches(data, 4)
    assert len(patches) == 2
    for off, nb in patches:
        assert (data[off] >> 1) & 0x3F == 21
        assert (nb >> 1) & 0x3F == 16           # BLA_W_LP
        assert nb & 0x81 == data[off] & 0x81    # forbidden bit and layer-id bit kept


def test_junction_at_b_drops_rasl_after_a_cra():
    after = [(1000, _au(21)), (917, _au(8)), (958, _au(8)), (1083, _au(1)), (1042, _au(0))]
    dropped, kept, patch, why = st.junction_at_b(HEVC, 4, after)
    assert (dropped, kept, why) == ([917, 958], [], None)
    assert len(patch) == 1


def test_junction_at_b_keeps_radl_and_still_marks_the_cra():
    after = [(1000, _au(21)), (958, _au(7)), (1042, _au(1))]
    dropped, kept, patch, why = st.junction_at_b(HEVC, 4, after)
    assert (dropped, kept, why) == ([], [958], None)
    assert len(patch) == 1


def test_junction_at_b_marks_a_cra_without_leading_pictures():
    # proof 3: a CRA after rebuilt pictures took its picture order from them and displayed too early
    after = [(1000, _au(21)), (1083, _au(1)), (1042, _au(0))]
    dropped, kept, patch, why = st.junction_at_b(HEVC, 4, after)
    assert (dropped, kept, why) == ([], [], None)
    assert len(patch) == 1


def test_junction_at_b_refuses_a_picture_that_is_not_a_random_access_point():
    after = [(1000, _au(1)), (1042, _au(0))]
    assert st.junction_at_b(HEVC, 4, after)[3]


def test_bla_patches_clear_no_output_of_prior_pics():
    data = st.length_prefixed([bytes([21 << 1, 1]) + b"\xc0payload"], 4)
    patches = dict(st.bla_patches(data, 4))
    assert patches[4] == 16 << 1
    assert patches[6] == 0x80                   # first_slice_segment_in_pic_flag kept, the next bit cleared


def test_junction_at_b_closed_gop_is_untouched():
    after = [(1000, _au(19)), (1083, _au(1)), (1042, _au(0))]
    assert st.junction_at_b(HEVC, 4, after) == ([], [], [], None)


def test_junction_at_b_refuses_h264_open_gop():
    nal = lambda t: st.length_prefixed([bytes([0x60 | t]) + b"\x88x"], 4)  # noqa: E731
    after = [(1000, nal(1)), (958, nal(1))]
    assert st.junction_at_b("V_MPEG4/ISO/AVC", 4, after)[3]


def test_junction_at_b_refuses_h264_non_idr_even_without_leading_pictures():
    nal = lambda t: st.length_prefixed([bytes([0x60 | t]) + b"\x88x"], 4)  # noqa: E731
    assert st.junction_at_b("V_MPEG4/ISO/AVC", 4, [(1000, nal(1)), (1042, nal(1))])[3]
    assert st.junction_at_b("V_MPEG4/ISO/AVC", 4, [(1000, nal(5)), (1042, nal(1))]) == ([], [], [], None)


def _bw(parts):
    """bytes of [(value, nbits)] with the trailing stop bit and zero padding"""
    v, n = 0, 0
    for x, k in parts:
        v, n = v << k | x, n + k
    v, n = v << 1 | 1, n + 1
    pad = -n % 8
    return (v << pad).to_bytes((n + pad) // 8, "big")


H264_SPS = {"frame_mbs_only": 1, "fn_bits": 4, "poc_type": 0, "poc_bits": 6, "ref": 1}
H264_PPS = {"cabac": 0, "bottom_poc": 0, "weighted": 0, "bipred": 0, "dbk": 1, "redundant": 0}
AVC = "V_MPEG4/ISO/AVC"


def _i_slice(fn, lsb, ref=3):
    """a CAVLC I slice (type 7) of frame_num fn, POC lsb lsb, one macroblock of data"""
    body = [(1, 1), st._ue(7), (1, 1), (fn, 4), (lsb, 6), (0, 1), (1, 1), st._ue(1)]  # mb 0, I, pps 0, fn, lsb, no marking, qp, dbk off
    return bytes([ref << 5 | 1]) + _bw(body + [(0x5A, 8)])


def _p_slice(fn, lsb):
    body = [(1, 1), st._ue(5), (1, 1), (fn, 4), (lsb, 6), (0, 1), (0, 1), (0, 1), (1, 1), st._ue(1)]  # .. no override, no list modification, no marking
    return bytes([3 << 5 | 1]) + _bw(body + [(0xA5, 8)])


RECOVERY_SEI = bytes([6, 6, 1, 0xC4, 0x80])  # recovery point, recovery_frame_cnt 0


def _h264_after(i_nal, lead_ref=0, sei=True):
    lead = bytes([lead_ref << 5 | 1]) + b"\x88x"
    pic = lambda n: st.length_prefixed([n], 4)  # noqa: E731
    return [(1000, st.length_prefixed(([RECOVERY_SEI] if sei else []) + [i_nal], 4)), (917, pic(lead)), (958, pic(lead)), (1083, pic(lead)), (1042, pic(lead))]


def test_junction_at_b_joins_an_h264_open_gop_under_a_shared_sps_and_drops_the_leading_pictures():
    h = {"sps": H264_SPS, "pps": H264_PPS}
    after = _h264_after(_i_slice(5, 20))
    assert st.junction_at_b(AVC, 4, after, h) == ([917, 958], [], [], None)
    assert st.junction_at_b(AVC, 4, after)[3]  # without the original's SPS the old refusal stands


def test_junction_at_b_refuses_h264_open_gop_when_it_cannot_be_joined():
    h = {"sps": H264_SPS, "pps": H264_PPS}
    assert "reference picture" in st.junction_at_b(AVC, 4, _h264_after(_i_slice(5, 20), lead_ref=2), h)[3]
    assert "interlaced" in st.junction_at_b(AVC, 4, _h264_after(_i_slice(5, 20)), {"sps": dict(H264_SPS, frame_mbs_only=0), "pps": H264_PPS})[3]
    assert st.junction_at_b(AVC, 4, _h264_after(_p_slice(5, 20)), h)[3]  # a P picture is not a join point


def test_junction_at_b_refuses_an_h264_i_without_a_recovery_point():
    h = {"sps": H264_SPS, "pps": H264_PPS}
    assert "recovery point" in st.junction_at_b(AVC, 4, _h264_after(_i_slice(5, 20), sei=False), h)[3]


def test_h264_recovery_point_reads_the_frame_count():
    assert st.h264_recovery_point(st.length_prefixed([RECOVERY_SEI, _i_slice(5, 20)], 4), 4) == 0
    assert st.h264_recovery_point(st.length_prefixed([_i_slice(5, 20)], 4), 4) is None


def test_lead_voids_turns_the_dropped_h264_leading_pictures_into_voids_of_their_own_size():
    # an open-GOP I at B (t=100) with two leading B-frames (60, 80) and audio: the rebuilt gap shows 60 and 80,
    # so the original's copies must go or a decoder shows both (one frame too many)
    blocks = [st.block_bytes(1, 0, True, b"I" * 9), st.block_bytes(1, -40, False, b"b1"), st.block_bytes(2, -40, True, b"au"),
              st.block_bytes(1, -20, False, b"b2"), st.block_bytes(1, 40, False, b"P")]
    buf = bytearray(st.cluster_bytes(100, blocks))
    patches = st.lead_voids(bytes(buf), 5000, 1, [60, 80])
    assert len(patches) == 2 and all(v == st.VOID for _p, v in patches)
    for p_, v in patches:
        buf[p_ - 5000] = v
    assert [(tr, t) for *_, tr, t in st.block_index(bytes(buf), 5000)] == [(1, 100), (2, 60), (1, 140)]
    with pytest.raises(st.ToolError):
        st.lead_voids(bytes(st.cluster_bytes(100, blocks)), 0, 1, [60, 70])


def test_seam_voids_picks_the_first_and_last_blocks_of_a_track_by_place_even_when_ticks_and_bytes_repeat():
    same = [st.block_bytes(2, 0, True, b"u") for _ in range(6)]  # six units, one tick, one content
    blocks = [st.block_bytes(1, 0, True, b"V"), *same, st.block_bytes(1, 5, False, b"P")]
    buf = bytearray(st.cluster_bytes(100, blocks))
    patches = st.seam_voids(bytes(buf), 5000, 2, first=2, last=1)
    assert len(patches) == 3 and all(v == st.VOID for _p, v in patches)
    for p_, v in patches:
        buf[p_ - 5000] = v
    assert [tr for *_, tr, _t in st.block_index(bytes(buf), 5000)] == [1, 2, 2, 2, 1]
    assert st.seam_voids(bytes(buf), 5000, 2) == []
    with pytest.raises(st.ToolError):
        st.seam_voids(bytes(st.cluster_bytes(100, blocks)), 0, 2, first=4, last=3)


def test_end_patches_adds_a_frame_copys_voided_units_whatever_the_video_does():
    buf = st.cluster_bytes(100, [st.block_bytes(1, 0, True, b"I" * 9)])
    orig = SimpleNamespace(_read=lambda pos, n: buf[pos - 7000:pos - 7000 + n], cue_refs=[], seg=0)
    S = SimpleNamespace(copy_video=True, bpatch=[], drop_lead=[], orig=orig, nxt=(7000, 7000 + len(buf)), vtn=1, xpatch=[],
                        A=1000, B=7000, after_v=[], tvoids=[(900, st.VOID), (7030, st.VOID)])
    assert st.end_patches(S, [])[0] == [(900, st.VOID), (7030, st.VOID)]


def test_end_patches_takes_a_plan_with_no_further_video_track():
    # an MP4's plan has no xpatch (only Matroska's two-video rebuild sets it): its live rebuild must still reach the end patches
    orig = SimpleNamespace(_read=lambda pos, n: b"", cue_refs=[], seg=0)
    S = SimpleNamespace(copy_video=False, bpatch=[], drop_lead=[], orig=orig, nxt=(7000, 7000), vtn=1, A=1000, B=7000, after_v=[])
    assert st.end_patches(S, [])[0] == []


def test_end_patches_voids_the_h264_leading_pictures_only_when_the_video_is_encoded():
    buf = st.cluster_bytes(100, [st.block_bytes(1, 0, True, b"I" * 9), st.block_bytes(1, -20, False, b"b")])
    orig = SimpleNamespace(_read=lambda pos, n: buf[pos - 7000:pos - 7000 + n], cue_refs=[], seg=0)
    S = SimpleNamespace(copy_video=False, bpatch=[], drop_lead=[80], orig=orig, nxt=(7000, 7000 + len(buf)), vtn=1,
                        xpatch=[], A=1000, B=7000, after_v=[(100, b"I" * 9)])
    patches, _c, _r = st.end_patches(S, [])
    assert [v for _p, v in patches] == [st.VOID]
    S.copy_video = True
    assert st.end_patches(S, [])[0] == []


def test_h264_open_i_reads_frame_num_and_poc():
    d = st.length_prefixed([_i_slice(9, 33)], 4)
    assert st.h264_open_i(d, 4, {"sps": H264_SPS, "pps": H264_PPS}) == {"frame_num": 9, "poc_lsb": 33}


@pytest.mark.parametrize("n,f,lsb", [(5, 5, 20), (21, 5, 3), (16, 0, 41), (7, 7, 58)])
def test_h264_open_plan_has_no_frame_num_gap_and_orders_pictures_before_the_i(n, f, lsb):
    plan = st.h264_open_plan(n, 4, 0, 6, {"frame_num": f, "poc_lsb": lsb})
    assert len(plan) == n and [p[0] for p in plan] == [j % 16 for j in range(n)]
    assert (plan[-1][0] + 1) % 16 == f
    poc = 0
    for _fn, lo in plan[1:]:
        step = (lo - poc) % 64
        assert 0 < step < 32
        poc = poc + step
    last = poc
    assert 0 < (lsb - last % 64) % 64 < 32  # the I's derived count is above our last one


def test_h264_open_plan_refuses_a_count_that_does_not_end_at_the_frame_num():
    assert st.h264_open_plan(6, 4, 0, 6, {"frame_num": 5, "poc_lsb": 20}) is None
    assert st.h264_open_plan(1, 4, 0, 6, {"frame_num": 1, "poc_lsb": 40}) is None
    assert st.h264_open_n({"frame_num": 5}, 4, 12) == 21


@pytest.mark.parametrize("cabac", [0, 1])
def test_h264_restamp_rewrites_pps_id_frame_num_and_poc_and_keeps_the_data(cabac):
    new = {"fn_bits": 8, "poc_bits": 10, "poc_type": 0}
    pps = dict(H264_PPS, cabac=cabac)
    nal = _p_slice(3, 6)
    if cabac:  # cabac_init_idc after the flags; the data follows on a byte boundary behind ones
        bits = [(1, 1), st._ue(5), (1, 1), (3, 4), (6, 6), (0, 3), st._ue(0), (1, 1), st._ue(1)]
        n = sum(k for _v, k in bits)
        pad = -n % 8
        v = 0
        for x, k in bits:
            v = v << k | x
        nal = bytes([3 << 5 | 1]) + ((v << pad | (1 << pad) - 1).to_bytes((n + pad) // 8, "big")) + b"\xa5\x5a"
    out = st.h264_restamp(nal, H264_SPS, pps, new, 20, 7, 300)
    rb = st._unesc(out[1:])
    r = st.Bits(rb)
    assert (r.ue(), r.ue(), r.ue(), r.u(8), r.u(10)) == (0, 5, 20, 7, 300)
    assert out[0] == nal[0]
    if cabac:
        assert (r.u(3), r.ue(), r.se(), r.ue()) == (0, 0, 0, 1)
        assert r.i <= len(rb) * 8 - 16
        assert rb[-2:] == b"\xa5\x5a" and set(bin(rb[-3])[2:]) <= {"0", "1"}
        pad = -r.i % 8
        assert r.u(pad) == (1 << pad) - 1  # alignment ones, then the data untouched
    else:
        assert (r.u(3), r.se(), r.ue(), r.u(8)) == (0, 0, 1, 0xA5)  # flags 3 bits, qp delta, dbk idc, data


@pytest.mark.parametrize("nal,why", [
    (bytes([0x01]) + _p_slice(3, 6)[1:], "not a reference"),                      # nal_ref_idc 0
    (bytes([3 << 5 | 1]) + _bw([(1, 1), st._ue(6), (1, 1), (3, 4), (6, 6), (1, 1), (0, 4), (1, 1), st._ue(1)]), "not a reference"),  # B slice
])
def test_h264_restamp_refuses_pictures_the_frame_num_run_cannot_count(nal, why):
    with pytest.raises(st.ToolError, match=why):
        st.h264_restamp(nal, H264_SPS, H264_PPS, {"fn_bits": 8, "poc_bits": 10, "poc_type": 0}, 20, 1, 2)


def test_h264_restamp_refuses_memory_management_marking():
    bits = [(1, 1), st._ue(5), (1, 1), (3, 4), (6, 6), (0, 1), (0, 1), (1, 1), st._ue(1), st._ue(0), (1, 1), st._ue(1)]
    # adaptive marking: mmco 1 (difference ue 0), then end (0)
    bits = [(1, 1), st._ue(5), (1, 1), (3, 4), (6, 6), (0, 2), (1, 1), st._ue(1), st._ue(0), st._ue(0), (1, 1), st._ue(1)]
    nal = bytes([3 << 5 | 1]) + _bw(bits + [(0xA5, 8)])
    with pytest.raises(st.ToolError, match="not a reference"):
        st.h264_restamp(nal, H264_SPS, H264_PPS, {"fn_bits": 8, "poc_bits": 10, "poc_type": 0}, 20, 1, 2)


def test_og_share_why_names_what_the_original_sps_cannot_carry():
    o = {"profile": 100, "frame_mbs_only": 1, "fn_bits": 4, "poc_type": 0, "poc_bits": 6, "ref": 4, "wmb": 79, "hmu": 44, "crop": None}
    ours = dict(o, ref=3)
    assert st.og_share_why(o, ours, {"cabac": 1}, 1) is None
    assert "profile has no CABAC" in st.og_share_why(dict(o, profile=66), ours, {"cabac": 1}, 0)
    assert "8x8" in st.og_share_why(dict(o, profile=77), ours, {"cabac": 0}, 1)
    assert "reference frames" in st.og_share_why(dict(o, ref=2), ours, {"cabac": 0}, 0)
    assert "size" in st.og_share_why(o, dict(ours, hmu=67), {"cabac": 0}, 0)
    assert "order count type" in st.og_share_why(dict(o, poc_type=1), ours, {"cabac": 0}, 0)


def test_h264_ctx_finds_the_sps_and_pps_the_i_picture_names():
    sps = bytes([0x67, 66, 0, 30]) + _bw([st._ue(0), st._ue(0), st._ue(0), st._ue(2), st._ue(1), (0, 1), st._ue(79), st._ue(44), (1, 1), (0, 1), (0, 1), (0, 1)])
    pps = bytes([0x68]) + _bw([st._ue(0), st._ue(0), (0, 1), (0, 1), st._ue(0), st._ue(0), st._ue(0), (0, 1), (0, 2), st._ue(0), st._ue(0), st._ue(0), (0, 1), (0, 1), (0, 1)])
    d = st.length_prefixed([RECOVERY_SEI, _i_slice(5, 20)], 4)
    c = st.h264_ctx([sps, pps], d, 4)
    assert c["sps"]["fn_bits"] == 4 and c["sps"]["poc_type"] == 0 and c["pps"]["cabac"] == 0
    assert st.h264_ctx([], d, 4) is None


def test_frame_shift_finds_the_video_offset():
    rnd = random.Random(7)
    frames = [bytes(rnd.randrange(256) for _ in range(64)) for _ in range(40)]
    step = 1001 / 24000
    o = [(100 + i * step, frames[i + 10]) for i in range(20)]
    r = [(88 + i * step, frames[i]) for i in range(40)]       # frame i+10 sits at 88 + (i+10)*step
    off, margin = st.frame_shift(o, r, guess=-11.4, search=0.6)
    assert off == pytest.approx(-12 + 10 * step, abs=1e-6)
    assert margin > 1


def test_video_cmd_forces_keyframes_by_frame_number():
    v = dict(enc="hevc_qsv", w=1920, h=1080, fps="24000/1001", pix_fmt="yuv420p", hdr={"master": None, "cll": None})
    cmd = st.video_cmd(v, "in.mkv", 10.0, 5.0, 1e6, 2e6, 2e6, [0, 24, 48], "out.mkv", frames=72)
    assert cmd[cmd.index("-force_key_frames") + 1] == "expr:eq(n,0)+eq(n,24)+eq(n,48)"
    assert cmd[cmd.index("-frames:v") + 1] == "72"


def test_same_outside_allows_only_the_patched_bytes(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_bytes(bytes(range(200)))
    x = bytearray(range(200))
    x[50:60] = b"\0" * 10       # inside the gap
    x[150] = 7                  # outside: the patch
    b.write_bytes(bytes(x))
    assert st.same_outside(str(a), str(b), 50, 60, skip=[150])
    assert not st.same_outside(str(a), str(b), 50, 60)


def _cue(t, track, pos, rel=None, rel_len=2):
    tp = st.element(st.CUETRACK, st.uint(track)) + st.element(st.CUECLUSTERPOS, st.uint(pos, 4))
    if rel is not None:
        tp += st.element(st.CUERELPOS, st.uint(rel, rel_len))
    return st.element(st.CUEPOINT, st.element(st.CUETIME, st.uint(t)) + st.element(st.CUETRACKPOS, tp))


def test_cue_refs_know_where_their_values_sit():
    buf = _cue(4000, 3, 0x0102, rel=0x10) + _cue(2000, 1, 7)
    refs = st.cue_refs(buf, base=500)
    r = refs[0]
    assert (r["t"], r["track"], r["pos"], r["rel"], r["pos_len"], r["rel_len"]) == (4000, 3, 0x0102, 0x10, 4, 2)
    assert buf[r["pos_at"] - 500:r["pos_at"] - 500 + 4] == (0x0102).to_bytes(4, "big")
    assert buf[r["rel_at"] - 500:r["rel_at"] - 500 + 2] == (0x10).to_bytes(2, "big")
    assert refs[1]["rel"] is None and refs[1]["rel_at"] is None
    assert st.parse_cues(buf) == [(2000, 1, 7), (4000, 3, 0x0102)]


def test_cue_patches_point_cues_at_the_rebuilt_blocks():
    seg, A = 100, 1000
    c1 = st.pack_interval(2000, [st.block_bytes(2, 0, True, b"aud"), st.block_bytes(1, 0, True, b"key1"),
                                 st.block_bytes(3, 500, True, b"sub", 900)], 80)
    c2 = st.pack_interval(4000, [st.block_bytes(1, 0, True, b"key2")], 40)
    gap = c1 + c2
    B = A + len(gap)
    idx = st.block_index(gap, A)
    assert [(tr, t) for *_, tr, t in idx] == [(2, 2000), (1, 2000), (3, 2500), (1, 4000)]
    cues = (_cue(2000, 1, A - seg, rel=0) + _cue(2500, 3, A - seg + 50, rel=0) + _cue(3000, 3, A - seg + 60, rel=0)
            + _cue(4000, 1, A + len(c1) - seg, rel=0) + _cue(6000, 1, B - seg, rel=9))
    base = B + 10
    data = bytearray(base) + bytearray(cues)
    refs = st.cue_refs(bytes(data[base:]), base)
    patches, rep = st.cue_patches(refs, seg, A, B, idx)
    for at, b in patches:
        data[at] = b
    got = {(r["t"], r["track"]): (r["pos"] + seg, r["rel"]) for r in st.cue_refs(bytes(data[base:]), base)}
    cl1, cl2 = idx[0][0], idx[3][0]
    rel_of = {(tr, t): ep - dp for _cp, dp, ep, tr, t in idx}
    assert got[(2000, 1)] == (cl1, rel_of[(1, 2000)])          # video keyframe: same cluster, new offset
    assert got[(2500, 3)] == (cl1, rel_of[(3, 2500)])          # subtitle cue moved off a cluster that is gone
    assert got[(3000, 3)] == (cl1, rel_of[(2, 2000)])          # no such subtitle: first block of the cluster before
    assert got[(4000, 1)] == (cl2, rel_of[(1, 4000)])
    assert got[(6000, 1)] == (B, 9)                            # outside the gap: untouched
    assert rep["in_gap"] == 4 and rep["unmatched"] == 1 and rep["with_rel"] == 4


def test_cue_offset_too_big_for_its_field_points_at_the_first_block():
    seg, A = 100, 1000
    big = b"x" * 300  # pushes the subtitle block past what a 1-byte offset field can hold
    c1 = st.pack_interval(2000, [st.block_bytes(1, 0, True, big), st.block_bytes(3, 500, True, b"sub", 900)], 400)
    B = A + len(c1)
    idx = st.block_index(c1, A)
    rel_of = {(tr, t): ep - dp for _cp, dp, ep, tr, t in idx}
    assert rel_of[(3, 2500)] > 255
    cues = _cue(2500, 3, A - seg, rel=0, rel_len=1)  # the file stored this offset in one byte
    base = B + 10
    data = bytearray(base) + bytearray(cues)
    refs = st.cue_refs(bytes(data[base:]), base)
    assert refs[0]["rel_len"] == 1
    patches, rep = st.cue_patches(refs, seg, A, B, idx)
    for at, b in patches:
        data[at] = b
    r = st.cue_refs(bytes(data[base:]), base)[0]
    assert (r["pos"] + seg, r["rel"]) == (idx[0][0], rel_of[(1, 2000)])
    assert rep["rel_to_first"] == 1


def test_cue_for_every_frame_keeps_its_own_block_and_time():
    seg, A = 100, 1000
    c1 = st.pack_interval(2000, [st.block_bytes(2, 0, True, b"aud"), st.block_bytes(1, 0, False, b"b0"),
                                 st.block_bytes(1, 40, False, b"b1")], 80)
    B = A + len(c1)
    idx = st.block_index(c1, A)
    rel_of = {(tr, t): ep - dp for _cp, dp, ep, tr, t in idx}
    cues = _cue(2000, 1, A - seg, rel=0) + _cue(2040, 1, A - seg, rel=0)
    base = B + 10
    data = bytearray(base) + bytearray(cues)
    refs = st.cue_refs(bytes(data[base:]), base)
    patches, rep = st.cue_patches(refs, seg, A, B, idx, video=1)
    for at, b in patches:
        data[at] = b
    got = {r["t"]: r["rel"] for r in st.cue_refs(bytes(data[base:]), base)}
    assert got == {2000: rel_of[(1, 2000)], 2040: rel_of[(1, 2040)]} and rep["to_lead_key"] == 0


def test_cue_value_that_does_not_fit_is_refused():
    with pytest.raises(st.Refuse):
        st._fixed(0, 1, 5, 256)
    assert st._fixed(10, 2, 5, 5) == []
    assert st._fixed(10, 2, 5, 0x0102) == [(10, 1), (11, 2)]


def test_crc_patch_matches_zlib(tmp_path):
    import zlib
    p = tmp_path / "f"
    p.write_bytes(b"\0" * 6 + b"payload-after-crc")
    assert st.crc_patch(str(p), (2, 6, 23)) == list(zip(range(2, 6), zlib.crc32(b"payload-after-crc").to_bytes(4, "little")))


DD24 = 1e9 * 1001 / 24000  # ns per frame at 23.976


@pytest.mark.parametrize("floor,ph", [(False, 0.0), (True, 3e5)])
def test_grid_fit_finds_the_frame_grid_and_rebuilds_its_ticks(floor, ph):
    ts = [int((ph + k * DD24) / 1e6 + (0 if floor else 0.5)) for k in range(400)]
    fit = st.grid_fit(ts[:100] + ts[300:], DD24, 1e6)   # the middle is the lost gap
    assert fit
    assert st.grid_ticks(fit, 1e6, ts[0], ts[-1] + 1) == ts


def test_gap_ticks_leave_out_a_frame_the_original_dropped_before_the_gap():
    # 60 s of intact frames before A with one frame missing 33.5 s before it (the original dropped
    # it): the gap starts at frame 1440 and ends at 1700; the stored frames after B start there
    ts = [int(k * DD24 / 1e6 + 0.5) for k in range(1800)]  # rounded like grid_ticks
    drop = 1440 - 804
    before = ts[:1440]
    del before[drop]
    fit = st.grid_fit(before + ts[1700:1760], DD24, 1e6)
    assert fit
    got = st.gap_ticks(fit, 1e6, before, ts[1700:1760], ts[1440], ts[1700])
    assert got == ts[1440:1700]
    assert ts[drop] not in got  # it timed the rebuilt keyframe 33.5 s early


def test_gap_ticks_keep_the_leading_pictures_of_the_keyframe_at_a():
    # open GOP: the two frames before the cue at A are stored after it (in the gap)
    ts = [int(k * DD24 / 1e6 + 0.5) for k in range(400)]
    before = ts[:98]
    fit = st.grid_fit(before + ts[300:], DD24, 1e6)
    assert st.gap_ticks(fit, 1e6, before, ts[300:], ts[100], ts[300]) == ts[98:300]


def test_a_block_outside_its_cluster_is_refused_not_retried():
    # a wrong time is the plan's, whichever encoder runs: Refuse, which the live stitch does not retry
    with pytest.raises(st.Refuse):
        st.block_bytes(1, -33533, True, b"key")


def test_frame_grid_fits_a_period_a_nanosecond_off_across_a_long_gap():
    # 12-19 (2186): times drift ~1 ns a frame off 24000/1001; a minute before a 42-min gap and 10 s after
    # it fit no exact 23.976 grid, but one fitted on both sides gives every frame of the gap within a tick
    # (2199 on the real file: 955 of 60312 a tick off, the same count)
    real = DD24 - 1.3
    ts = [round(k * real / 1e6) for k in range(62000)]
    seen = ts[:1440] + ts[61700:61940]
    assert st.grid_fit(seen, DD24, 1e6) is None
    fit = st.frame_grid(seen, [DD24], 1e6)
    got = st.grid_ticks(fit, 1e6, ts[1440], ts[61700])
    assert len(got) == 60260 and max(abs(a - b) for a, b in zip(got, ts[1440:61700])) <= 1


def test_frame_grid_fits_a_capture_whose_period_is_off_the_header_by_a_frame_across_the_gap():
    # 12-21 (3221): 90 kHz stamps of 3754 ticks (41.7111 ms) under a 24000/1001 header (41.7083 ms) put the
    # after side 4 frames off the header's grid after a 40-min gap; no exact header grid fits, the period of
    # the side before the gap does
    real = 1e9 * 3754 / 90000
    ts = [round(k * real / 1e6) for k in range(60000)]
    seen = ts[:1440] + ts[57600:57840]
    assert st.grid_fit(seen, DD24, 1e6) is None
    fit = st.frame_grid(seen, [DD24], 1e6)
    got = st.grid_ticks(fit, 1e6, ts[1440], ts[57600])
    assert got == ts[1440:57600]


def test_frame_grid_refuses_a_half_period_shift_across_the_gap():
    # a frame the original dropped or doubled inside the gap shifts the far side's phase: no grid fits both
    ts = [round(k * DD24 / 1e6) for k in range(1440)]
    ts += [round((k + 0.5) * DD24 / 1e6) for k in range(57600, 57840)]
    assert st.frame_grid(ts, [DD24], 1e6) is None


def test_frame_grid_refuses_a_rate_change_across_the_gap():
    ts = [round(k * DD24 / 1e6) for k in range(1440)]
    ts += [round(1e3 * 1440 * 41.7083 / 1e3 + k * 40) for k in range(240)]  # 25 fps after the gap
    assert st.frame_grid(ts, [DD24], 1e6) is None


def test_gap_frames_put_a_cue_a_tick_off_the_grid_on_its_frame():
    # 12-19 (2229): cues of a Blu-ray remux 1 ms off the grid fitted on both sides of the gap
    ts = [int(k * DD24 / 1e6 + 0.5) for k in range(400)]
    before, after = ts[:98], ts[300:]
    fit = st.grid_fit(before + after, DD24, 1e6)
    ivt = [ts[100], ts[148] + 1, ts[196] - 1, ts[244]]
    got = st.gap_frames(fit, 1e6, before, after, ivt, ts[300])
    want = list(ts[98:300])
    want[148 - 98], want[196 - 98] = ts[148] + 1, ts[196] - 1
    assert got == want
    # B's cue a tick late: the grid frame it takes is B's own, not a gap frame
    assert st.gap_frames(fit, 1e6, before, ts[301:], [ts[100]], ts[300] + 1) == ts[98:300]
    with pytest.raises(st.OrigRefuse):
        st.gap_frames(fit, 1e6, before, after, [ts[100], ts[148] + 2], ts[300])


def _joined(n, steps):
    """ms frame times of a 23.976 fps stream whose clock steps by steps[k] ms at frame k (a WEB-DL's segment joins)"""
    off, out = 0.0, []
    for k in range(n):
        off += steps.get(k, 0.0)
        out.append(round(k * DD24 / 1e6 + off))
    return out


def test_anchor_frames_land_every_cue_across_sub_millisecond_joins():
    # 12-22 (3316): the clock of 25 of 678 H.264 and 2 of 400 HEVC files steps 0.3-0.9 ms at irregular frames, so no
    # one grid fits a long gap; each cue keeps its own time and the frames between are spaced evenly
    ts = _joined(400, {148: 0.6, 196: 0.85, 230: 0.3, 300: 0.45})
    before, after, ivt = ts[:98], ts[300:], [ts[100], ts[148], ts[196], ts[244]]
    assert st.frame_grid(before + after, [DD24], 1e6) is None
    got = st.anchor_frames(DD24, 1e6, before, after, ivt, ts[300])
    assert len(got) == 202 and set(ivt) <= set(got) and got == sorted(set(got))
    assert max(abs(g - t) for g, t in zip(got, ts[98:300])) <= 2
    # the leading pictures of B's keyframe are stored after the gap: not made again
    lead = st.anchor_frames(DD24, 1e6, before, [ts[298], ts[299]] + after, ivt, ts[300])
    assert len(lead) == 200 and not {ts[298], ts[299]} & set(lead)
    assert max(abs(g - t) for g, t in zip(lead, ts[98:298])) <= 2


def test_anchor_frames_refuse_a_step_off_the_frame_period():
    ivt = lambda ts: [ts[100], ts[148], ts[196], ts[244]]  # noqa: E731
    ts = _joined(400, {196: 20.85})  # half a frame: the frames between two cues are not on one period
    with pytest.raises(st.OrigRefuse, match="off the frame period"):
        st.anchor_frames(DD24, 1e6, ts[:98], ts[300:], ivt(ts), ts[300])
    ts = _joined(400, {196: 4.0})  # an eighth of a period or less is a join
    assert len(st.anchor_frames(DD24, 1e6, ts[:98], ts[300:], ivt(ts), ts[300])) == 202


def test_anchor_frames_refuse_frames_after_the_gap_off_the_period_before_it():
    ts = _joined(300, {})
    after = [ts[-1] + 40 * k for k in range(1, 60)]  # 25 fps after the gap
    with pytest.raises(st.OrigRefuse, match="after the gap"):
        st.anchor_frames(DD24, 1e6, ts[:98], after, [ts[100], ts[148]], after[0])


def test_rate_of_reads_no_rate_as_zero():
    assert st.rate_of("24000/1001") == Fraction(24000, 1001)
    assert st.rate_of("0/0") == st.rate_of(None) == st.rate_of("") == st.rate_of("n/a") == 0


@pytest.mark.real_lost_gate
def test_lost_blocker_runs_the_plans_dead_range_model_on_the_punch(tmp_path, monkeypatch):
    p = str(tmp_path / "a.mkv")
    make_mkv(p, n_clusters=6, dur=12000.0)
    vcues = st.MkvLayout(p).vcues()
    A, B = vcues[1][1], vcues[4][1]
    seen = []
    monkeypatch.setattr(st, "ffprobe_json", lambda path, *a: {"streams": [{"r_frame_rate": "0/0"}]})

    def model(orig, otr, vt, ovs, vc, ca, a, ivt, end_t, after, after_v, gap_s, rep):
        seen.append((a, ivt, end_t, gap_s, ovs, [t for t, _d in after_v]))
    monkeypatch.setattr(st, "lost_model", model)
    assert st.lost_blocker(p, A, B) is None
    assert seen == [(A, [2000, 4000, 6000], 8000, 6.0, {"r_frame_rate": "0/0"}, [8000])]
    monkeypatch.setattr(st, "lost_model", lambda *a: (_ for _ in ()).throw(st.OrigRefuse("steps off")))
    assert st.lost_blocker(p, A, B) == "steps off"
    monkeypatch.setattr(st, "lost_model", lambda *a: 1 / 0)
    assert st.lost_blocker(p, A, B).startswith("dead-range model: ZeroDivisionError")
    assert st.lost_blocker(p, A, A + 1) == "no video cue pair around the gap"
    assert st.lost_blocker(str(tmp_path / "none.mkv"), A, B).startswith("layout: ")


@pytest.mark.real_lost_gate
def test_lost_blocker_keeps_a_file_whose_punched_stub_could_not_be_opened(tmp_path, monkeypatch):
    p = str(tmp_path / "a.mkv")
    make_mkv(p, n_clusters=6, dur=12000.0)
    vcues = st.MkvLayout(p).vcues()
    A, B = vcues[1][1], vcues[4][1]
    monkeypatch.setattr(st, "ffprobe_json", lambda path, *a: {"streams": [{"r_frame_rate": "0/0"}]})
    monkeypatch.setattr(st, "lost_model", lambda *a: None)
    assert st.lost_blocker(p, A, B) is None  # the SeekHead points at the Cues: the stub opens without the middle
    with open(p, "r+b") as f:  # the same file with no SeekHead entry for its Cues (the entry now names Tags)
        f.seek(f.read().index(st.enc_id(st.CUES)))
        f.write(st.enc_id(0x1254C367))
    assert st.MkvLayout(p).vcues() == vcues  # whole, a walk over the clusters finds them
    assert st.lost_blocker(p, A, B) == "layout once punched: ValueError"
    with open(p, "r+b") as f:  # and so the stub reads: the walk meets the hole
        f.seek(A)
        f.write(bytes(B - A))
    with pytest.raises(ValueError):
        st.MkvLayout(p)


@pytest.mark.real_lost_gate
def test_lost_blocker_keeps_a_file_whose_audio_or_video_blocks_are_stored_encoded(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "ffprobe_json", lambda path, *a: {"streams": [{"r_frame_rate": "0/0"}]})
    monkeypatch.setattr(st, "lost_model", lambda *a: None)
    # ContentEncodings: header stripping (ContentCompAlgo 3) of the AC-3 sync word, as an old muxer wrote by default
    enc = st.element(st.CONTENTENCS, st.element(st.CONTENTENC, st.element(0x5034, st.element(0x4254, st.uint(3))
                                                                             + st.element(0x4255, b"\x0b\x77"))))

    def blocker(*extra):  # extra: what follows the video, audio and subtitle TrackEntry's own fields
        kinds = ((1, 1, "V_MPEGH/ISO/HEVC"), (2, 2, "A_AC3"), (3, 17, "S_HDMV/PGS"))
        p = str(tmp_path / "a.mkv")
        make_mkv(p, n_clusters=6, dur=12000.0, tracks_body=b"".join(
            st.element(st.TRACKENTRY, _track(*k)[2:] + x) for k, x in zip(kinds, extra)))
        m = st.MkvLayout(p)
        return st.lost_blocker(p, m.vcues()[1][1], m.vcues()[4][1]), [bool(t.get("enc")) for t in m.tracks.values()]

    why = "a video or audio track stored with a content encoding (header stripping, compression)"
    assert blocker(b"", enc, b"") == (why, [False, True, False])
    assert blocker(enc, b"", b"") == (why, [True, False, False])
    # a subtitle packet goes back as it was stored (kept_subs); an empty ContentEncodings encodes nothing
    assert blocker(b"", st.element(st.CONTENTENCS, b""), enc) == (None, [False, False, True])


def test_frame_grid_still_refuses_a_rate_change():
    ts = [round(k * DD24 / 1e6) for k in range(1440)]
    ts += [ts[-1] + round(k * 1e9 / 25 / 1e6) for k in range(1, 240)]
    assert st.frame_grid(ts, [DD24], 1e6) is None


def test_grid_fit_refuses_a_rate_change():
    ts = [round(k * DD24 / 1e6) for k in range(100)]
    ts += [ts[-1] + round(k * 1e9 / 30 / 1e6) for k in range(1, 100)]
    assert st.grid_fit(ts, DD24, 1e6) is None


def test_lost_layout_takes_each_track_from_where_the_stored_packets_stop():
    before = [(1, 0, 1), (2, 0, 1), (2, 32, 1), (3, 10, 1)]
    after = [(1, 1000), (2, 990), (3, 1500)]
    lay = st.lost_layout(before, after, 1, [100, 500], 1000, {2: 32}, {2})
    assert lay[2] == (64, 990, [64, 490])     # audio: after the last stored frame; ahead of B like mkvmerge stores it
    assert lay[3] == (100, 1500, [100, 500])  # subtitles: from the first cue, up to the next stored event
    assert 1 not in lay
    assert st.place(2, 970, lay, [100, 500], 1000, 1) == 1
    assert st.place(2, 995, lay, [100, 500], 1000, 1) is None   # B's cluster already holds it


def test_lost_layout_starts_audio_after_the_last_frame_of_a_laced_block():
    # 12-13: an AC-3 block of 8 laced frames stored last before A; the gap started at its second frame
    lay = st.lost_layout([(1, 0, 1), (2, 0, 8)], [(1, 1000), (2, 990)], 1, [100, 500], 1000, {2: 32}, {2})
    assert lay[2] == (256, 990, [256, 490])


def test_a_sound_track_that_ended_before_the_gap_has_nothing_to_fill():
    # track 4 has no packet near the gap on either side: lost_layout gives it no entry
    lay = st.lost_layout([(1, 0, 1), (2, 0, 1)], [(1, 1000), (2, 990)], 1, [100, 500], 1000, {2: 32}, {2, 4})
    otr = [{"number": n, "type": ty} for n, ty in ((1, 1), (2, 2), (3, 2), (4, 17))]
    assert 3 not in lay
    assert st.ended_audio(otr, lay, set()) == {3}  # the subtitle track is left to its own rule
    assert st.ended_audio(otr, lay, {3}) == set()  # a kept track is its own
    assert st.ended_audio(otr, {}, set()) == set()  # no layout at all says nothing of any track
    # the empty range plan() gives it: place() takes nothing, where the default took the whole gap
    empty = {3: (100, 100, [100, 100])}
    assert st.place(3, 300, empty, [100, 500], 1000, 1) is None
    assert st.place(3, 300, {}, [100, 500], 1000, 1) == 0


def test_place_cuts_short_audio_frames_strictly_or_by_bytes():
    lay = {2: (100, 200, [100, 150])}
    # no edge: the 2-tick tolerance takes 98-99 (stored before A) and leaves out 198-199 (the gap's own)
    assert st.place(2, 98, lay, [100, 150], 300, 2) == 0
    assert st.place(2, 199, lay, [100, 150], 300, 2) is None
    assert st.place(2, 98, lay, [100, 150], 300, 2, b"x", {2: None}) is None
    assert st.place(2, 199, lay, [100, 150], 300, 2, b"x", {2: None}) == 1
    ex = {99: {st.hashlib.sha1(b"a").digest()}, 200: {st.hashlib.sha1(b"b").digest()}}
    assert st.place(2, 99, lay, [100, 150], 300, 2, b"a", {2: ex}) is None
    assert st.place(2, 200, lay, [100, 150], 300, 2, b"b", {2: ex}) is None
    assert st.place(2, 200, lay, [100, 150], 300, 2, b"c", {2: ex}) == 1  # a gap frame on B's first tick


def test_seam_edges_cut_truehd_by_the_frames_stored_next_to_the_gap(monkeypatch):
    # TrueHD on 1 ms ticks: 1200 frames a second, so ticks repeat (5, 5) and skip
    ticks = [0, 1, 2, 3, 3, 4, 5, 6, 7, 8, 8, 9, 10, 11, 12, 13, 13, 14]
    data = [bytes([i]) * 4 for i in range(len(ticks))]
    # stored before A: frames 0-4 (the last on tick 3, which the next frame shares); at B: frames 12-
    orig = SimpleNamespace(scale=1000000, tracks={2: {"dd": 833333}},
                           clusters=lambda a, b: iter([(0, 0, 0, [(2, ticks[i], 0, data[i], None) for i in range(5)])]))
    nxt = (0, 0, 0, [(1, 10, 1, b"v", None)] + [(2, ticks[i], 0, data[i], None) for i in range(12, 18)])
    donor = [(t / 1000 + 5, 0, d, None) for t, d in zip(ticks, data)]  # 5 s later in the replacement
    monkeypatch.setattr(st, "window_packets", lambda m, lo, hi, want=None: {7: [x for x in donor if lo <= x[0] < hi]})
    lay = {2: (4, 10, [4])}
    edge = st.seam_edges(orig, [(0, 0)], 1, nxt, lay, {2}, {2: {"strategy": "copy"}}, 2, "rm", {2: 7}, {2: 5.0},
                         lambda x: round(x * 1000), lambda t: t / 1000)
    kept = [i for i, (t, d) in enumerate(zip(ticks, data)) if st.place(2, t, lay, [4], 10, 2, d, edge) is not None]
    assert kept == list(range(5, 12))  # every frame of the gap once, the one on B's first tick included
    # without the replacement's copy of B's first frame: strict ticks
    nxt2 = (0, 0, 0, [(2, 10, 0, b"zz", None)])
    assert st.seam_edges(orig, [(0, 0)], 1, nxt2, lay, {2}, {2: {"strategy": "copy"}}, 2, "rm", {2: 7}, {2: 5.0},
                         lambda x: round(x * 1000), lambda t: t / 1000) == {2: None}
    # 32 ms frames: the tolerance is fine
    orig.tracks[2]["dd"] = 32000000
    assert st.seam_edges(orig, [(0, 0)], 1, nxt, lay, {2}, {2: {"strategy": "copy"}}, 2, "rm", {2: 7}, {2: 5.0},
                         lambda x: round(x * 1000), lambda t: t / 1000) == {}


def test_lost_copy_zeroes_only_the_gap(tmp_path):
    src, dst = tmp_path / "a", tmp_path / "b"
    data = bytes(random.Random(1).randrange(1, 256) for _ in range(5000))
    src.write_bytes(data)
    st.lost_copy(str(src), str(dst), 1000, 3000)
    out = dst.read_bytes()
    assert out[:1000] == data[:1000] and out[3000:] == data[3000:] and out[1000:3000] == bytes(2000)


def test_chunk_ranges_close_at_the_chunk_length_and_fold_a_short_tail():
    assert st.chunk_ranges([10] * 7, 30) == [(0, 3), (3, 7)]        # 10 s left over joins the chunk before
    assert st.chunk_ranges([10] * 8, 30) == [(0, 3), (3, 6), (6, 8)]  # 20 s left over stands alone
    assert st.chunk_ranges([45, 5], 30) == [(0, 2)]
    assert st.chunk_ranges([5], 30) == [(0, 1)]


def test_chunk_ranges_ramp_and_live_ramp_gate():
    assert st.chunk_ranges([2] * 40, 30, ramp=(4, 8, 16)) == [(0, 2), (2, 6), (6, 14), (14, 29), (29, 40)]
    assert st.chunk_ranges([2] * 40, 30, ramp=()) == st.chunk_ranges([2] * 40, 30)
    assert st.chunk_ranges([2] * 6, 30, ramp=(4, 8)) == [(0, 2), (2, 6)]  # no full chunk yet: the tail stands alone
    wide, hd = {"w": 3840}, {"w": 1920}
    live, offline = SimpleNamespace(at=5), SimpleNamespace()
    assert st.live_ramp(live, wide) == st.LIVE_RAMP_S
    assert st.live_ramp(live, hd) == () and st.live_ramp(offline, wide) == ()
    assert st.live_ramp(SimpleNamespace(at=5, ramp_at=7), hd) == st.LIVE_RAMP_S
    assert st.live_ramp(SimpleNamespace(ramp_at=7), hd) == ()


def test_a_4k_play_beside_a_second_rebuild_never_waits_past_the_limit():
    """job 4236's play: the viewer reached the stretch 17 s after the first piece was begun, and a piece took about 1 s
    plus 0.9 s per second it plays; the e2e test fails a play that stops for more than 5 s"""
    def longest_wait(ramp):
        ready = film = waited = longest = 0.0
        for i0, i1 in st.chunk_ranges([1.0] * 240, st.CHUNK_S, ramp):
            ready += 1.0 + 0.9 * (i1 - i0)
            late = max(0.0, ready - (17.0 + film + waited))
            film, waited, longest = film + i1 - i0, waited + late, max(longest, late)
        return longest
    assert longest_wait((4.0, 8.0, 16.0, 24.0)) > 5.0  # as it was: that play stopped for 8.1 s
    assert longest_wait(st.LIVE_RAMP_S) < 5.0


def test_chunk_ranges_ramp_from_starts_the_ramp_at_an_interval():
    assert st.chunk_ranges([2] * 40, 30, ramp=(4, 8, 16), ramp_from=0) == st.chunk_ranges([2] * 40, 30, ramp=(4, 8, 16))
    # 20 intervals: one 30 s chunk and a 10 s remainder, which joins it as in a plain call; then the ramp
    assert st.chunk_ranges([2] * 40, 30, ramp=(4, 8, 16), ramp_from=20) == [(0, 20), (20, 22), (22, 26), (26, 34), (34, 40)]
    assert st.chunk_ranges([2] * 50, 30, ramp=(4, 8), ramp_from=15) == [(0, 15), (15, 17), (17, 21), (21, 36), (36, 50)]


def test_ramp_start_is_the_interval_that_holds_the_viewers_byte():
    ivs = [{"end_pos": 100}, {"end_pos": 200}, {"end_pos": 300}]
    assert [st.ramp_start(ivs, at) for at in (None, 0, 99, 100, 250, 300)] == [0, 0, 0, 1, 2, 0]


def test_packet_ticks_are_whole_ticks():
    # E-AC3 stored at alternating 31/32 ms steps: the median of an even count is 31.5, a packet time
    # built from it would not be a tick
    assert st.packet_ticks(0, 1000000, [0, 31, 63, 94, 126, 157, 189]) == 32
    assert isinstance(st.packet_ticks(0, 1000000, [0, 31, 63, 95]), int)
    assert st.packet_ticks(32000000, 1000000, []) == 32
    assert st.packet_ticks(0, 1000000, [5]) == 1
    assert st.packet_ticks(0, 1000000, [0, 256, 512], [8, 8, 8]) == 32   # laced: a step holds 8 frames


def _one_interval(tmp_path, monkeypatch, first_bytes, copy=False, miss=1.3):
    """build_chunk on one 1 s cue interval of 24 frames with 100 kB of room. The chunk's encode
    gives `first_bytes` of picture; an encode of the interval alone gives `miss` times the rate it
    is asked for. Returns (report, the rates the interval was encoded at again)."""
    from fractions import Fraction
    from types import SimpleNamespace
    avail, rates, asked = 100_000, [], []
    monkeypatch.setattr(st, "video_cmd", lambda v, src, ss, dur, bps, *a, **k: ("enc", bps))

    def vpackets(S, path, slots):
        total = first_bytes if len(asked) == 1 else int(miss * asked[-1] / 8)
        n = len(slots)
        return [(t, i == 0, bytes(total // n)) for i, t in enumerate(slots)]
    monkeypatch.setattr(st, "vpackets", vpackets)

    def timed(cmd):
        asked.append(cmd[1])
        if len(asked) > 1:
            rates.append(cmd[1])
    S = SimpleNamespace(
        chunks=[dict(i0=0, i1=1, k0=0, k1=24, bps=800_000, maxr=900_000)], vtn=1, copy_video=copy,
        ivs=[{"t": 0, "pos": 5000, "end_pos": 5000 + avail, "end_t": 1000}], kidx=[0], N=24, fps=Fraction(24),
        target=list(range(0, 1000, 1000 // 24))[:24], aux_by=[[]], placed_v=[], v={}, repl="r", ps_est=0, fb=0, pid=None,
        tmp=lambda name: str(tmp_path / name), timed=timed, v_start=lambda k: 0.0,
        vpk={0: [(t, i == 0, bytes(first_bytes // 24)) for i, t in enumerate(range(0, 1000, 1000 // 24)[:24])]})
    pos, blob, per = st.build_chunk(S, 0)
    assert pos == 5000 and len(blob) == avail
    return per, rates


@pytest.mark.parametrize("miss,retries", [(1.3, 1), (2.0, 2)])
def test_an_interval_encoded_too_big_is_encoded_again_at_the_rate_its_overshoot_asks_for(tmp_path, monkeypatch,
                                                                                         miss, retries):
    per, rates = _one_interval(tmp_path, monkeypatch, 150_000, miss=miss)
    # 1.3: a fixed 0.8 step from the chunk's 800 kb/s needs two retries; a rate that ignored the miss never fits
    assert per[0]["retries"] == retries and len(rates) == retries
    assert all(b < a * 0.86 for a, b in zip([800_000] + rates, rates))  # every retry asks for less


def test_libx265_encodes_the_intervals_of_a_chunk_at_once_each_at_its_own_rate(tmp_path, monkeypatch):
    # one libx265 encode runs at about realtime (12-13): a viewer waiting at a chunk waits for its slowest
    # interval, not for all of them in turn
    import threading
    from fractions import Fraction
    from types import SimpleNamespace
    monkeypatch.setattr(st, "X265_JOBS", 3)
    monkeypatch.setattr(st, "video_cmd", lambda v, src, ss, dur, bps, *a, **k: ("enc", bps, ss))
    together, asked = threading.Barrier(3, timeout=10), {}

    def timed(cmd):
        together.wait()  # all three intervals are encoding at once, or this breaks
        asked[round(cmd[2] * 25)] = cmd[1]
    monkeypatch.setattr(st, "vpackets", lambda S, path, slots: [(t, i == 0, bytes(800)) for i, t in enumerate(slots)])
    rooms = [60_000, 100_000, 80_000]
    ivs, pos = [], 5000
    for i, r in enumerate(rooms):
        ivs.append({"t": i * 1000, "pos": pos, "end_pos": pos + r, "end_t": (i + 1) * 1000})
        pos += r
    S = SimpleNamespace(
        chunks=[dict(i0=0, i1=3, k0=0, k1=75, bps=400_000, maxr=450_000)], vtn=1, copy_video=False, ivs=ivs,
        kidx=[0, 25, 50], N=75, fps=Fraction(25), target=[k * 40 for k in range(75)], aux_by=[[], [], []],
        placed_v=[], v={"enc": "libx265"}, repl="r", tmp=lambda name: str(tmp_path / name), timed=timed,
        v_start=lambda k: k / 25, ps_est=0, fb=0, pid=None, secs=lambda t: t / 1000)
    p0, blob, per = st.build_chunk(S, 0)
    assert p0 == 5000 and len(blob) == sum(rooms) and [x["retries"] for x in per] == [0, 0, 0]
    tight = [st.video_room(ivs, i, [], S.kidx, S.N, 0, None, S.secs)[1] for i in range(3)]
    assert asked == {0: 0.85 * tight[0], 25: 0.85 * tight[1], 50: 0.85 * tight[2]}
    assert asked[0] < asked[50] < asked[25]  # each interval's rate follows its own room


def test_a_libx265_interval_with_a_keyframe_off_its_cue_is_an_encode_error(tmp_path, monkeypatch):
    from fractions import Fraction
    from types import SimpleNamespace
    monkeypatch.setattr(st, "X265_JOBS", 2)
    monkeypatch.setattr(st, "video_cmd", lambda *a, **k: ("enc",))
    monkeypatch.setattr(st, "vpackets", lambda S, path, slots: [(t, i in (0, 5), bytes(10)) for i, t in enumerate(slots)])
    ivs = [{"t": i * 1000, "pos": 5000 + i * 50_000, "end_pos": 55_000 + i * 50_000, "end_t": (i + 1) * 1000} for i in range(2)]
    S = SimpleNamespace(
        chunks=[dict(i0=0, i1=2, k0=0, k1=50, bps=1, maxr=1)], vtn=1, copy_video=False, ivs=ivs, kidx=[0, 25], N=50,
        fps=Fraction(25), target=[k * 40 for k in range(50)], aux_by=[[], []], placed_v=[], v={"enc": "libx265"},
        repl="r", tmp=lambda name: str(tmp_path / name), timed=lambda cmd: None, v_start=lambda k: k / 25, ps_est=0, fb=0,
        pid=None, secs=lambda t: t / 1000)
    with pytest.raises(st.ToolError, match="keyframes"):
        st.build_chunk(S, 0)



@pytest.mark.parametrize("first_bytes", [50_000, 150_000])  # the chunk's encode fails; the interval's own second one does
def test_a_failed_video_encode_leaves_no_part_of_a_file_in_the_work_dir(tmp_path, monkeypatch, first_bytes):
    from fractions import Fraction
    from types import SimpleNamespace
    monkeypatch.setattr(st, "video_cmd", lambda *a, **k: ("enc", a[8]))
    monkeypatch.setattr(st, "vpackets", lambda S, path, slots: [(t, i == 0, bytes(first_bytes // 24)) for i, t in enumerate(slots)])
    runs = []

    def timed(cmd):
        runs.append(cmd)
        open(cmd[1], "wb").write(b"part of a file")
        if first_bytes < 100_000 or len(runs) > 1:
            raise st.ToolError("the encoder gave up")
    S = SimpleNamespace(
        chunks=[dict(i0=0, i1=1, k0=0, k1=24, bps=800_000, maxr=900_000)], vtn=1, copy_video=False,
        ivs=[{"t": 0, "pos": 5000, "end_pos": 105_000, "end_t": 1000}], kidx=[0], N=24, fps=Fraction(24),
        target=list(range(0, 1000, 1000 // 24))[:24], aux_by=[[]], placed_v=[], v={}, repl="r", ps_est=0, fb=0, pid=None,
        tmp=lambda name: str(tmp_path / name), timed=timed, v_start=lambda k: 0.0)
    with pytest.raises(st.ToolError, match="gave up"):
        st.build_chunk(S, 0)
    assert len(runs) == (1 if first_bytes < 100_000 else 2) and not list(tmp_path.iterdir())


def _tight_interval(tmp_path, monkeypatch, avail, floor_bytes):
    """build_chunk on one 1 s interval of `avail` bytes whose normal picture is always 50 kB and whose
    floor_v pictures are `floor_bytes` (one per rung). Returns (S, the v of every encode, build_chunk's result)."""
    from fractions import Fraction
    from types import SimpleNamespace
    cmds = []
    monkeypatch.setattr(st, "video_cmd", lambda v, *a, **k: ("enc", v))

    def vpackets(S, path, slots):
        pre = cmds[-1][1].get("pre_vf") or ""
        total = next((b for f, b in zip(st.FLOORS, floor_bytes) if f + "," + st.FREEZE in pre), 50_000)
        return [(t, i == 0, bytes(total // len(slots))) for i, t in enumerate(slots)]
    monkeypatch.setattr(st, "vpackets", vpackets)
    slots = list(range(0, 1000, 1000 // 24))[:24]
    S = SimpleNamespace(
        chunks=[dict(i0=0, i1=1, k0=0, k1=24, bps=800_000, maxr=900_000)], vtn=1, copy_video=False,
        ivs=[{"t": 0, "pos": 5000, "end_pos": 5000 + avail, "end_t": 1000}], kidx=[0], N=24, fps=Fraction(24),
        target=slots, aux_by=[[]], placed_v=[], v={"enc": "libx265", "x265": ["a=1"], "pre_vf": "crop=1:1"},
        repl="r", ps_est=0, fb=0, pid=None, tmp=lambda name: str(tmp_path / name), timed=cmds.append,
        v_start=lambda k: 0.0)
    return S, cmds, (lambda: st.build_chunk(S, 0))


@pytest.mark.parametrize("avail,retries", [(2_000, 1), (3_000, st.MAX_RETRY + 1)])
def test_an_interval_no_normal_picture_fits_gets_floor_v_s_picture_not_a_refusal(tmp_path, monkeypatch, avail,
                                                                                retries):
    # 12-14: interval 40 left 1678 bytes for video and the live rebuild refused mid-stream. Under ROOM_MIN the
    # last resort comes at the first miss; above it, after the lower-rate retries
    S, cmds, build = _tight_interval(tmp_path, monkeypatch, avail, (960, 480))
    pos, blob, per = build()
    assert len(blob) == avail and per[0]["retries"] == retries and per[0]["floor"] == 1
    assert cmds[-1][1]["x265"] == ["a=1", "qpmin=51", "wpp=0"]
    assert cmds[-1][1]["pre_vf"] == "crop=1:1,scale=32:-2," + st.FREEZE
    assert S.v == {"enc": "libx265", "x265": ["a=1"], "pre_vf": "crop=1:1"}  # the stretch's own v is untouched


def test_an_interval_the_blurred_stills_miss_gets_the_black_one(tmp_path, monkeypatch):
    S, cmds, build = _tight_interval(tmp_path, monkeypatch, 2_000, (5_000, 5_000, 480))
    pos, blob, per = build()
    assert len(blob) == 2_000 and per[0]["floor"] == 3 and "lutyuv=y=minval" in cmds[-1][1]["pre_vf"]


def test_an_interval_no_still_fits_keeps_the_black_still_s_keyframe_alone(tmp_path, monkeypatch):
    # census 1482: 347 bytes for 1 s of 1080p, under a whole black still (~1.5 kB) but over its keyframe
    S, cmds, build = _tight_interval(tmp_path, monkeypatch, 2_000, (24_000,) * len(st.FLOORS))
    pos, blob, per = build()
    assert len(blob) == 2_000 and per[0]["floor"] == len(st.FLOORS) + 1
    assert len(cmds) == 1 + len(st.FLOORS)  # the chunk's encode, then each floor_v picture once; no more encodes
    assert sum(1 for *_, tr, _t in st.block_index(blob, 5000) if tr == 1) == 1


def test_an_interval_not_even_a_keyframe_fits_keeps_its_audio_and_no_picture(tmp_path, monkeypatch):
    S, cmds, build = _tight_interval(tmp_path, monkeypatch, 2_000, (96_000,) * len(st.FLOORS))
    S.aux_by = [[(2, 100, bytes(500), None)]]
    pos, blob, per = build()
    assert len(blob) == 2_000 and per[0]["floor"] == len(st.FLOORS) + 2
    assert [tr for *_, tr, _t in st.block_index(blob, 5000)] == [2]


def test_an_interval_its_audio_alone_overfills_is_refused(tmp_path, monkeypatch):
    S, cmds, build = _tight_interval(tmp_path, monkeypatch, 2_000, (96_000,) * len(st.FLOORS))
    S.aux_by = [[(2, 100, bytes(2_500), None)]]
    with pytest.raises(st.Refuse, match="floor_v"):
        build()
    assert len(cmds) == 1 + len(st.FLOORS)


def test_chunk_rate_leaves_out_an_interval_only_floor_v_s_picture_fits():
    ivs = [dict(t=k * 1000, end_t=(k + 1) * 1000) for k in range(3)]
    bps, maxr = st.chunk_rate(ivs, 0, 3, [1e6, None, 2e6], lambda t: t / 1000)
    assert maxr == 0.95e6 and bps == min(0.9 * 3e6 / 3, 0.85 * maxr)
    assert st.chunk_rate(ivs, 0, 3, [None] * 3, lambda t: t / 1000)[0] > 0

def test_rate_runs_gives_a_quiet_interval_its_own_run_so_the_busy_ones_keep_their_rate():
    # 12-21 phone test: one near-black second held 30 s of busy picture to 2-7% of the original's bytes
    ivs = [dict(t=k * 1000, end_t=(k + 1) * 1000) for k in range(5)]
    def secs(t):
        return t / 1000
    runs = st.rate_runs(ivs, 0, 5, [1e6, None, 0.9e6, 0.05e6, 1e6], secs)
    assert [(a, b) for a, b, *_ in runs] == [(0, 3), (3, 4), (4, 5)]  # None is left out, not a cut
    assert runs[0][2:] == st.chunk_rate(ivs, 0, 3, [1e6, None, 0.9e6], secs)
    assert runs[2][3] == 0.95e6 and runs[1][3] == 0.95 * 0.05e6
    assert st.rate_runs(ivs, 0, 5, [1e6, 0.8e6, 0.9e6, 0.7e6, 1e6], secs) == [
        (0, 5) + st.chunk_rate(ivs, 0, 5, [1e6, 0.8e6, 0.9e6, 0.7e6, 1e6], secs)]


def test_a_single_encode_chunk_encodes_each_run_at_its_own_rate(tmp_path, monkeypatch):
    from fractions import Fraction
    from types import SimpleNamespace
    asked = []
    monkeypatch.setattr(st, "video_cmd", lambda v, src, ss, dur, bps, maxr, buf, keys, out, **k: ("enc", bps, ss, keys))
    ivs = [{"t": i * 1000, "pos": 5000 + i * 100_000, "end_pos": 105_000 + i * 100_000, "end_t": (i + 1) * 1000}
           for i in range(3)]
    target = [k * 40 for k in range(75)]
    keys = {target[k] for k in (0, 25, 50)}
    monkeypatch.setattr(st, "vpackets", lambda S, path, slots: [(t, t in keys, bytes(3900)) for t in slots])  # ~98% of a room: no fill pass
    S = SimpleNamespace(
        chunks=[dict(i0=0, i1=3, k0=0, k1=75, bps=30_000, maxr=38_000)], vtn=1, copy_video=False, ivs=ivs,
        kidx=[0, 25, 50], N=75, fps=Fraction(25), target=target, aux_by=[[], [], []], placed_v=[],
        v={"enc": "hevc_qsv"}, repl="r", tmp=lambda name: str(tmp_path / name), timed=lambda c: asked.append(c[1:]),
        v_start=lambda k: k / 25, ps_est=0, fb=0, pid=None, secs=lambda t: t / 1000, tight=[800_000, 700_000, 40_000])
    p0, blob, per = st.build_chunk(S, 0)
    assert p0 == 5000 and [x["retries"] for x in per] == [0, 0, 0]
    assert [(ss, ks) for _b, ss, ks in asked] == [(0.0, [0, 25]), (2.0, [0])]  # the busy two at once, the quiet one alone
    assert asked[0][0] == 0.85 * 0.95 * 700_000 and asked[1][0] == 0.85 * 0.95 * 40_000
    assert [x["rate"] for x in per] == [asked[0][0], asked[0][0], asked[1][0]]


def _fill_chunk(tmp_path, monkeypatch, enc, size_at, n=3, tight=None, extra=None, builds=1):
    """build_chunk of n 100 kB intervals with equal rooms (one run, unless tight splits them); size_at(encode
    number, interval) is a frame's size there. Returns (bps of each encode asked, per-interval report);
    builds: so many pieces in a row, all alike"""
    from fractions import Fraction
    from types import SimpleNamespace
    asked = []
    monkeypatch.setattr(st, "video_cmd", lambda v, src, ss, dur, bps, maxr, buf, keys, out, **k: ("enc", bps))
    ivs = [{"t": i * 1000, "pos": 5000 + i * 100_000, "end_pos": 105_000 + i * 100_000, "end_t": (i + 1) * 1000}
           for i in range(n)]
    target = [k * 40 for k in range(25 * n)]
    keys = {target[25 * k] for k in range(n)}
    monkeypatch.setattr(st, "vpackets", lambda S, path, slots: [
        (t, t in keys, bytes(size_at(len(asked), t // 1000))) for t in slots])
    S = SimpleNamespace(
        chunks=[dict(i0=0, i1=n, k0=0, k1=25 * n, bps=30_000, maxr=38_000)], vtn=1, copy_video=False, ivs=ivs,
        kidx=[25 * k for k in range(n)], N=25 * n, fps=Fraction(25), target=target, aux_by=[[] for _ in ivs],
        placed_v=[], v={"enc": enc}, repl="r", tmp=lambda name: str(tmp_path / name),
        timed=lambda c: asked.append(c[1]), v_start=lambda k: k / 25, ps_est=0, fb=0, pid=None,
        secs=lambda t: t / 1000, tight=tight or [100_000] * n, **(extra or {}))
    return asked, [st.build_chunk(S, 0)[2] for _ in range(builds)][-1]


def test_a_thin_quick_sync_run_is_encoded_again_richer_and_the_intervals_that_fit_take_it(tmp_path, monkeypatch):
    # first encode fills 10% of the room; the second (x2.5) is too big for interval 1 only, which is asked again halfway back
    asked, per = _fill_chunk(tmp_path, monkeypatch, "hevc_qsv",
                             lambda ne, k: 400 if ne == 1 else (5000 if ne == 2 and k == 1 else 3900))
    assert len(asked) == 3 and asked[1] == pytest.approx(2.5 * asked[0]) and asked[2] == pytest.approx(1.75 * asked[0])
    assert [x["fill"] for x in per] == [1, 1, 1] and [x["retries"] for x in per] == [0, 0, 0]
    assert [x["rate"] for x in per] == [int(asked[1]), int(asked[2]), int(asked[1])]


def test_side_by_side_runs_so_many_at_a_time_and_keeps_the_order():
    import threading
    lock, open_, top, pair = threading.Lock(), [0], [0], threading.Barrier(2)

    def call(k):
        with lock:
            open_[0] += 1
            top[0] = max(top[0], open_[0])
        pair.wait(10)  # breaks when the calls run one after another
        with lock:
            open_[0] -= 1
        return k
    assert st.side_by_side(*[lambda k=k: call(k) for k in range(4)], most=2) == [0, 1, 2, 3]
    assert top[0] == 2


def test_halves_cuts_a_lone_ask_at_an_interval_and_leaves_enough_asks_alone():
    assert st.halves([(3, 8, 1.5)]) == [(3, 5, 1.5), (5, 8, 1.5)]
    assert st.halves([(3, 4)]) == [(3, 4)]  # one interval cannot be cut
    assert st.halves([(0, 1), (2, 9)]) == [(0, 1), (2, 9)]


def test_a_live_piece_is_encoded_as_two_halves_and_any_other_piece_in_one_go(tmp_path, monkeypatch):
    cmds = []
    real = st.side_by_side
    monkeypatch.setattr(st, "side_by_side", lambda *fs, **k: cmds.append([f.args[:2] for f in fs]) or real(*fs, **k))
    _fill_chunk(tmp_path, monkeypatch, "hevc_qsv", lambda ne, k: 3900, n=4, extra=dict(refill_deadline=0.0))
    assert cmds[0] == [(0, 2), (2, 4)]
    cmds.clear()
    _fill_chunk(tmp_path, monkeypatch, "hevc_qsv", lambda ne, k: 3900, n=4)
    assert cmds[0] == [(0, 4)]


def test_a_busy_interval_between_two_thin_ones_keeps_its_picture_and_each_thin_one_is_filled_alone(tmp_path,
                                                                                                    monkeypatch):
    # interval 0 is a run of its own (its room is under RUN_RATIO of the others'); in the run 1..3 the thin
    # intervals 1 and 3 (40% of their rooms) get one fill encode each, the busy 2 (98%) between them none
    asked, per = _fill_chunk(tmp_path, monkeypatch, "hevc_qsv",
                             lambda ne, k: 3900 if ne >= 3 else (1600 if k in (1, 3) and ne == 2 else 3900), n=4,
                             tight=[40_000, 100_000, 100_000, 100_000])
    assert len(asked) == 4 and asked[2] == asked[3] and 2.3 * asked[1] < asked[2] <= 2.5 * asked[1]
    assert [x["fill"] for x in per] == [0, 1, 0, 1] and [x["retries"] for x in per] == [0] * 4
    assert [x["rate"] for x in per] == [int(asked[0]), int(asked[2]), int(asked[1]), int(asked[3])]


def test_a_run_already_over_the_minimum_gets_no_second_encode(tmp_path, monkeypatch):
    asked, per = _fill_chunk(tmp_path, monkeypatch, "hevc_qsv", lambda ne, k: 3900)  # 98% of the room
    assert len(asked) == 1 and [x["fill"] for x in per] == [0, 0, 0]


@pytest.mark.parametrize("enc", ["libx264", "libx265"])
def test_a_cpu_encoder_run_never_gets_a_second_encode(tmp_path, monkeypatch, enc):
    monkeypatch.setattr(st, "X265_JOBS", 1)
    asked, per = _fill_chunk(tmp_path, monkeypatch, enc, lambda ne, k: 400)
    assert len(asked) == 1 and [x["fill"] for x in per] == [0, 0, 0]


def test_a_copied_picture_that_does_not_fit_is_refused_without_an_encode(tmp_path, monkeypatch):
    with pytest.raises(st.Refuse, match="picture 100008"):
        _one_interval(tmp_path, monkeypatch, 100_008, copy=True)


def test_a_copied_picture_is_kept_only_when_every_cue_interval_has_the_room_for_it():
    ivs = [{"t": 0, "pos": 0, "end_pos": 4000, "end_t": 1000}, {"t": 1000, "pos": 4000, "end_pos": 8000, "end_t": 2000}]
    aux = [[(2, 10, b"a" * 300, None)], [(2, 1010, b"a" * 300, None)]]
    vpk = [[(0, True, b"v" * 3000)], [(1000, True, b"v" * 3000)]]
    assert st.copy_overflow(ivs, 1, vpk, aux) is None
    vpk[1] = [(1000, True, b"v" * 3700)]  # the second interval's picture alone fills its room
    i, over = st.copy_overflow(ivs, 1, vpk, aux)
    assert i == 1 and 0 < over < 100
    blob, _ = st.interval_blob(0, 1, vpk[0], aux[0], 4000)
    assert len(blob) == 4000  # what fits is packed to exactly the original's bytes


# ---------------------------------------------------------------- parameter-set ids and the cue at A

def _bits(*parts):
    """fields ((value, nbits) or a bit string) joined into rbsp bytes with the stop bit"""
    b = "".join(x if isinstance(x, str) else format(x[0], "0%db" % x[1]) for x in parts) + "1"
    return int(b + "0" * (-len(b) % 8), 2).to_bytes((len(b) + 7) // 8, "big")


def _ue(k):
    v, n = st._ue(k)
    return format(v, "0%db" % n)


def _read(nal, hdr):
    return st.Bits(st._unesc(nal[hdr:]))


AVC = "V_MPEG4/ISO/AVC"


def _avc_sps(sid):
    return bytes([0x67, 66, 0, 30]) + _bits(_ue(sid), "0" * 9)


def _avc_pps(pid, sid):
    return bytes([0x68]) + _bits(_ue(pid), _ue(sid), "1" * 20)


def _avc_slice(pid, payload, nal=0x65):
    return bytes([nal]) + _bits(_ue(0), _ue(7), _ue(pid), payload)


def test_ps_ids_reads_every_set_of_the_original():
    nals = [_avc_sps(0), _avc_sps(1), _avc_pps(0, 0), _avc_pps(1, 1)]
    assert st.ps_ids(AVC, nals) == (set(), {0, 1}, {0, 1})
    # x264's sps-id is its SPS id and its PPS id: not the first SPS id + 1 (a PPS of the original here)
    assert st.free_id({0, 1}, range(32)) == 2
    assert st.pick_ps_ids(AVC, nals) == {"sps": 2, "pps": 15}
    assert st.pick_ps_ids(AVC, [_avc_sps(0), _avc_pps(0, 0), _avc_pps(15, 0)])["pps"] == 16
    with pytest.raises(st.Refuse):
        st.free_id(set(range(32)), range(32))


def test_avc_sets_and_slices_move_to_ids_the_original_does_not_use():
    ids = {"sps": 3, "pps": 17}
    r = _read(st.set_nal_ids(AVC, _avc_sps(0), ids), 1)
    r.u(24)
    assert r.ue() == 3 and r.u(9) == 0
    r = _read(st.set_nal_ids(AVC, _avc_pps(0, 0), ids), 1)
    assert (r.ue(), r.ue(), r.u(20)) == (17, 3, (1 << 20) - 1)
    payload = "1011" * 20 + "0" * 24  # a run of zero bits that needs an emulation prevention byte once shifted
    nal = _avc_slice(0, payload)
    out = st.set_nal_ids(AVC, nal, ids)
    r = _read(out, 1)
    assert (r.ue(), r.ue(), r.ue()) == (0, 7, 17)
    old = _read(nal, 1)
    old.ue(), old.ue(), old.ue()
    assert r.i - old.i == 8  # the slice data behind the id is the same bits, one byte later
    assert [r.u(1) for _ in range(len(payload))] == [int(c) for c in payload]
    assert st.set_nal_ids(AVC, bytes([0x06, 1, 2]), ids) == bytes([0x06, 1, 2])  # SEI untouched


def test_nal_escape_round_trips():
    for raw in (b"\x01\x00\x00\x01\x00\x00\x00\x02", b"\x05\x00\x00\x03\x00\x00\x03", b"\x00\x00\x00\x00\x01"):
        assert st._unesc(st._esc(raw)) == raw
        assert b"\x00\x00\x00" not in st._esc(raw) and b"\x00\x00\x01" not in st._esc(raw)


def _hevc_sps(vid, sid, sub=False):
    f = [(vid, 4), (int(sub), 3), "1", "00", "0", "00001", "0" * 32, "0" * 4, "0" * 43, "0", "0" * 8]
    if sub:
        f += ["11", "0" * 14, "0" * 88, "0" * 8]  # one sub-layer with profile and level, 7 reserved pairs
    return bytes([33 << 1, 1]) + _bits(*f, _ue(sid), "10101")


@pytest.mark.parametrize("sub", [False, True])
def test_hevc_sets_and_slices_move_to_ids_the_original_does_not_use(sub):
    ids = {"vps": 2, "sps": 5, "pps": 20}
    vps = bytes([32 << 1, 1]) + _bits((0, 4), "11" * 10)
    pps = bytes([34 << 1, 1]) + _bits(_ue(0), _ue(0), "0101")
    sps = _hevc_sps(0, 0, sub)
    assert st.ps_ids(HEVC, [vps, sps, pps]) == ({0}, {0}, {0})
    assert st.pick_ps_ids(HEVC, [vps, sps, pps]) == {"vps": 1, "sps": 1, "pps": 15}
    assert _read(st.set_nal_ids(HEVC, vps, ids), 2).u(4) == 2
    r = _read(st.set_nal_ids(HEVC, pps, ids), 2)
    assert (r.ue(), r.ue(), r.u(4)) == (20, 5, 0b0101)
    o = st.set_nal_ids(HEVC, sps, ids)
    assert st.ps_ids(HEVC, [o]) == (set(), {5}, set()) and o[:2] == sps[:2]
    assert _read(o, 2).u(4) == 2  # the SPS names our VPS
    # IDR slice segment (type 19): first_slice flag, no_output_of_prior_pics, pps id, data
    sl = bytes([19 << 1, 1]) + _bits("1", "0", _ue(0), "110011" * 9)
    r = _read(st.set_nal_ids(HEVC, sl, ids), 2)
    assert (r.u(1), r.u(1), r.ue()) == (1, 0, 20)
    assert [r.u(1) for _ in range(54)] == [int(c) for c in "110011" * 9]
    sl = bytes([1 << 1, 1]) + _bits("1", _ue(0), "0110" * 8)  # TRAIL_R has no no_output_of_prior_pics flag
    r = _read(st.set_nal_ids(HEVC, sl, ids), 2)
    assert (r.u(1), r.ue()) == (1, 20)


def _hevc_sps_x265(h=1080, ctu_diff=3, min_cb=0, depth=0, amp=0, dpb=(4, 2, 9), tier="1", profile="00010",
                   sid=0, conf=None, sets=(), lt=(), vui="0", poc=4):
    """an SPS laid out as libx265 writes one: 1920 x h 10-bit 4:2:0, every field up to the VUI flag; sets are
    short-term sets as coded, lt (POC lsb, used) long-term pictures"""
    win = ["1", _ue(conf[0]), _ue(conf[1]), _ue(conf[2]), _ue(conf[3])] if conf else ["0"]
    ltp = ["1", _ue(len(lt))] + [b for v, u in lt for b in ((v, 8), str(u))] if lt else ["0"]
    f = [(0, 4), (0, 3), "1", "00", tier, profile, "0" * 32, "1000", "0" * 43, "0", (120, 8),
         _ue(sid), _ue(1), _ue(1920), _ue(h), *win, _ue(2), _ue(2), _ue(poc),
         "1", _ue(dpb[0]), _ue(dpb[1]), _ue(dpb[2]),
         _ue(min_cb), _ue(ctu_diff), _ue(0), _ue(3), _ue(depth), _ue(depth),
         "0", str(amp), "1", "0", _ue(len(sets)), *sets, *ltp, "1", "1", vui, "0"]
    return bytes([33 << 1, 1]) + _bits(*f)


def test_hevc_sps_fields_read_up_to_the_vui():
    f = st.hevc_sps_fields(_hevc_sps_x265())
    assert (f["profile_idc"], f["sps_id"], f["width"], f["height"], f["conf_win"]) == (2, 0, 1920, 1080, (0, 0, 0, 0))
    assert (f["bit_depth_luma"], f["log2_max_poc_lsb"], f["dpb"], f["reorder"], f["latency_plus1"]) == (10, 8, 5, 2, 9)
    assert (f["log2_min_cb"], f["log2_diff_max_min_cb"], f["log2_min_tb"], f["log2_diff_max_min_tb"]) == (3, 3, 2, 3)
    assert (f["amp"], f["sao"], f["tmvp"], f["strong_intra"], f["num_st_rps"], f["long_term"]) == (0, 1, 1, 1, 0, 0)
    assert (f["tier"], f["level_idc"]) == (1, 120)
    assert "stop" not in f


# three short-term sets as coded: (-1 used, -3 unused); (-2, +1) both used; the last predicted from the second
# with a POC step of -1, keeping -2 (now -3) and adding -1, the +1 becoming the picture itself
_SETS = (_ue(2) + _ue(0) + _ue(0) + "1" + _ue(1) + "0",
         "0" + _ue(1) + _ue(1) + _ue(1) + "1" + _ue(0) + "1",
         "1" + "1" + _ue(0) + "1" + "01" + "1")


def test_hevc_sps_fields_derive_short_term_sets_and_long_term_pictures():
    f = st.hevc_sps_fields(_hevc_sps_x265(sets=_SETS, lt=[(5, 1), (200, 0)]))
    assert "stop" not in f and f["num_st_rps"] == 3
    assert f["st_rps"] == ((((-1, 1), (-3, 0)), ()), (((-2, 1),), ((1, 1),)), (((-1, 1), (-3, 1)), ()))
    assert (f["long_term"], f["lt_sps"], f["tmvp"], f["strong_intra"]) == (1, ((5, 1), (200, 0)), 1, 1)
    of = st.hevc_sps_fields(_hevc_sps_x265())
    why = " ".join(st.sps_share_why(of, f))
    assert "num_st_rps" in why and "st_rps" in why and "long_term" in why
    # the same sets written another way (the third coded in full) decode the same slices
    alt = _SETS[:2] + ("0" + _ue(2) + _ue(0) + _ue(0) + "1" + _ue(1) + "1",)
    assert st.sps_share_why(f, st.hevc_sps_fields(_hevc_sps_x265(sets=alt, lt=[(5, 1), (200, 0)]))) == []
    other = _SETS[:2] + ("0" + _ue(1) + _ue(0) + _ue(0) + "1",)  # a third set of -1 alone
    assert "st_rps" in " ".join(st.sps_share_why(f, st.hevc_sps_fields(_hevc_sps_x265(sets=other, lt=[(5, 1), (200, 0)]))))


def test_x265_match_asks_for_the_originals_coding_tree():
    p, why = st.x265_match(st.hevc_sps_fields(_hevc_sps_x265()))
    assert why is None
    assert {"ctu=64", "min-cu-size=8", "max-tu-size=32", "tu-inter-depth=1", "tu-intra-depth=1", "amp=0", "sao=1",
            "temporal-mvp=1", "strong-intra-smoothing=1", "log2-max-poc-lsb=8", "bframes=3", "b-pyramid=1",
            "ref=3"} <= set(p)
    # a picture buffer of 3 leaves libx265 no B-frames; a latency of 1 leaves it one reordered picture
    p, _ = st.x265_match(st.hevc_sps_fields(_hevc_sps_x265(dpb=(2, 0, 0))))
    assert "bframes=0" in p and "ref=2" in p
    p, _ = st.x265_match(st.hevc_sps_fields(_hevc_sps_x265(dpb=(4, 1, 1))))
    assert "bframes=0" in p
    # a buffer of 2 (12-13: an original with 1 reference set) leaves it one reference and no B-frames
    p, why = st.x265_match(st.hevc_sps_fields(_hevc_sps_x265(dpb=(1, 0, 0))))
    assert why is None and "bframes=0" in p and "ref=1" in p
    assert st.x265_match(st.hevc_sps_fields(_hevc_sps_x265(dpb=(0, 0, 0))))[1]  # no room for libx265
    assert st.x265_match({"stop": "PCM"}) == ([], "PCM")


def test_sps_share_why_names_what_the_slices_could_not_be_decoded_with():
    of = st.hevc_sps_fields(_hevc_sps_x265())
    assert st.sps_share_why(of, st.hevc_sps_fields(_hevc_sps_x265(dpb=(3, 1, 3)))) == []  # less buffer is fine
    # NVENC's: 32-pixel coding blocks, 1088 rows with 8 cut, 3 TU levels, AMP
    nv = st.hevc_sps_fields(_hevc_sps_x265(h=1088, ctu_diff=1, min_cb=1, depth=2, amp=1, conf=(0, 0, 0, 4)))
    why = " ".join(st.sps_share_why(of, nv))
    for k in ("height", "conf_win", "log2_min_cb", "log2_diff_max_min_cb", "tu_depth_inter", "amp"):
        assert k in why
    assert "dpb" in " ".join(st.sps_share_why(of, st.hevc_sps_fields(_hevc_sps_x265(dpb=(5, 2, 9)))))
    assert "latency" in " ".join(st.sps_share_why(of, st.hevc_sps_fields(_hevc_sps_x265(dpb=(4, 2, 0)))))
    assert "profile 4" in " ".join(st.sps_share_why(of, st.hevc_sps_fields(_hevc_sps_x265(profile="00100"))))


def test_sps_share_why_counts_what_libx265_slices_hold_with_no_b_frames():
    # libx265 with ref=1 and no B-frames writes a buffer of 3; its slices hold 2, as the original's of 2 does
    of = st.hevc_sps_fields(_hevc_sps_x265(dpb=(1, 0, 0)))
    ours = st.hevc_sps_fields(_hevc_sps_x265(dpb=(2, 0, 0)))
    assert st.sps_share_why(of, ours, 1) == []
    assert "dpb 3" in " ".join(st.sps_share_why(of, ours))
    assert "dpb 3" in " ".join(st.sps_share_why(of, ours, 2))
    assert "dpb" in " ".join(st.sps_share_why(of, st.hevc_sps_fields(_hevc_sps_x265(dpb=(2, 1, 0))), 1))  # reorders


def test_a_shared_sps_drops_our_vps_and_sps_and_points_our_pps_at_the_originals():
    ids = {"vps": 1, "sps": 0, "pps": 15, "share": True}
    vps = bytes([32 << 1, 1]) + _bits((0, 4), "11" * 10)
    pps = bytes([34 << 1, 1]) + _bits(_ue(0), _ue(0), "0101")
    sl = bytes([19 << 1, 1]) + _bits("1", "0", _ue(0), "110011" * 9)
    out = list(st.split_nals(st.set_ids(HEVC, st.length_prefixed([vps, _hevc_sps_x265(), pps, sl], 4), 4, ids), 4))
    assert [(x[0] >> 1) & 0x3F for x in out] == [34, 19]
    r = _read(out[0], 2)
    assert (r.ue(), r.ue()) == (15, 0)
    r = _read(out[1], 2)
    assert (r.u(1), r.u(1), r.ue()) == (1, 0, 15)


_PPS0 = bytes([34 << 1, 1]) + _bits(_ue(0), _ue(0), "0", "0", "000", "1101")  # no output flag, no extra bits
_RPS_IDS = {"vps": 1, "sps": 0, "pps": 15, "pps2": 7, "share": True, "rps": 8}


def test_a_shared_sps_with_short_term_sets_gets_a_second_pps_and_one_bit_in_each_slice_with_a_poc():
    vps = bytes([32 << 1, 1]) + _bits((0, 4), "11" * 10)
    idr = bytes([19 << 1, 1]) + _bits("1", "0", _ue(0), "110011" * 9)
    # TRAIL_R: first slice, PPS id, slice_type P, POC lsb 37, the set coded here (one picture back, used), data
    trail = bytes([1 << 1, 1]) + _bits("1", _ue(0), _ue(1), (37, 8), "0", _ue(1), _ue(0), _ue(0), "1", "0110" * 8)
    data = st.length_prefixed([vps, _hevc_sps_x265(), _PPS0, idr, trail], 4)
    out = list(st.split_nals(st.set_ids(HEVC, data, 4, _RPS_IDS), 4))
    assert [(x[0] >> 1) & 0x3F for x in out] == [34, 34, 19, 1]
    r = _read(out[0], 2)
    assert (r.ue(), r.ue(), r.u(2), r.u(3), r.u(4)) == (15, 0, 0, 0, 0b1101)
    r = _read(out[1], 2)
    assert (r.ue(), r.ue(), r.u(2), r.u(3), r.u(4)) == (7, 0, 0, 1, 0b1101)  # one slice_reserved_flag
    r = _read(out[2], 2)
    assert (r.u(1), r.u(1), r.ue()) == (1, 0, 15)  # an IDR has no POC and no set: as before
    r = _read(out[3], 2)
    assert (r.u(1), r.ue(), r.u(1), r.ue(), r.u(8), r.u(1)) == (1, 7, 0, 1, 37, 0)
    assert r.u(1) == 0  # inter_ref_pic_set_prediction_flag
    assert (r.ue(), r.ue(), r.ue(), r.u(1)) == (1, 0, 0, 1)
    assert [r.u(1) for _ in range(32)] == [int(c) for c in "0110" * 8]
    assert len(out[3]) == len(trail) + 1 and out[3][-4:] == trail[-4:]  # the rest moved by one whole byte


def test_slices_a_shared_sps_with_sets_cannot_take_are_refused():
    trail = bytes([1 << 1, 1]) + _bits("1", _ue(0), _ue(1), (37, 8), "1", "0110" * 8)  # names an SPS set
    with pytest.raises(st.ToolError):
        st.set_nal_ids(HEVC, trail, _RPS_IDS)
    second = bytes([1 << 1, 1]) + _bits("0", _ue(0), "0110" * 8)  # not the picture's first slice
    with pytest.raises(st.ToolError):
        st.set_nal_ids(HEVC, second, _RPS_IDS)
    with pytest.raises(st.ToolError):  # a PPS with an output flag
        st.set_nal_ids(HEVC, bytes([34 << 1, 1]) + _bits(_ue(0), _ue(0), "0101"), _RPS_IDS)


def test_sps_share_why_takes_the_originals_sets_when_ours_has_none():
    with_sets = st.hevc_sps_fields(_hevc_sps_x265(sets=_SETS[:1]))
    assert st.sps_share_why(with_sets, st.hevc_sps_fields(_hevc_sps_x265())) == []
    other = st.hevc_sps_fields(_hevc_sps_x265(sets=(_ue(1) + _ue(0) + _ue(1) + "1",)))  # one set of its own
    assert "st_rps differ" in st.sps_share_why(with_sets, other)


def _share_env(monkeypatch, ours_sps):
    from fractions import Fraction
    from types import SimpleNamespace
    vps = bytes([32 << 1, 1]) + _bits((0, 4), "11" * 10)
    pps = bytes([34 << 1, 1]) + _bits(_ue(0), _ue(0), "0101")
    cmds = []
    monkeypatch.setattr(st, "MkvLayout", lambda path: SimpleNamespace(tracks={1: {"private": b"cp"}}))
    monkeypatch.setattr(st, "parse_cp", lambda codec, cp: {"nals": [vps, ours_sps, pps], "nal_len": 4})
    v = dict(enc="libx265", w=1920, h=1080, fps=Fraction(24000, 1001), pix_fmt="yuv420p10le", primaries=None,
             trc=None, space=None, range=None, hdr={"master": None, "cll": None}, x264=[], x265=[], preset="veryfast")
    pv = {"nals": [vps, _hevc_sps_x265(), pps], "nal_len": 4}
    return v, pv, cmds


def test_share_sps_keeps_the_matched_encode_when_the_probe_fits(monkeypatch):
    v, pv, cmds = _share_env(monkeypatch, _hevc_sps_x265(dpb=(4, 2, 4)))
    notes = []
    ids, shared, est = st.share_sps(v, {"codec": HEVC}, pv, {"vps": 1, "sps": 1, "pps": 15}, "repl", 10.0,
                                    lambda n: "/w/" + n, notes, run=cmds.append)
    assert shared and ids == {"vps": 1, "sps": 0, "pps": 15, "share": True} and notes == ["the original's SPS"]
    assert est < 40  # our PPS alone
    x = cmds[0][cmds[0].index("-x265-params") + 1]
    assert "ctu=64" in x and "min-cu-size=8" in x and "-frames:v" in cmds[0]
    a = st.video_cmd(v, "r", 0, 1, 1e6, 2e6, 2e6, [], "o.mkv")
    assert "ctu=64" in a[a.index("-x265-params") + 1]  # the stretch is encoded so too


def test_every_libx265_encode_names_its_thread_pool(monkeypatch):
    # libnuma is refused in the container: without pools=N libx265 encodes on one thread (12-13: 0.25x)
    from fractions import Fraction
    v = dict(enc="libx265", w=1920, h=1080, fps=Fraction(24000, 1001), pix_fmt="yuv420p10le", primaries=None,
             trc=None, space=None, range=None, hdr={"master": None, "cll": None}, x264=[], x265=["ctu=64"],
             preset="ultrafast")
    monkeypatch.setattr(st.os, "sched_getaffinity", lambda pid: set(range(88)), raising=False)
    x = st.video_cmd(v, "r", 0, 1, 1e6, 2e6, 2e6, [], "o.mkv")
    p = x[x.index("-x265-params") + 1].split(":")
    assert "pools=%d" % st.X265_POOL in p and "frame-threads=%d" % st.X265_FRAME_THREADS in p and "ctu=64" in p
    monkeypatch.setattr(st.os, "sched_getaffinity", lambda pid: {0, 1}, raising=False)
    x = st.video_cmd(v, "r", 0, 1, 1e6, 2e6, 2e6, [], "o.mkv")
    assert "pools=2" in x[x.index("-x265-params") + 1].split(":")  # never more threads than CPUs
    v["enc"] = "hevc_qsv"
    assert "-x265-params" not in st.video_cmd(v, "r", 0, 1, 1e6, 2e6, 2e6, [], "o.mkv")


def test_share_sps_keeps_an_original_with_sets_when_ours_codes_its_own(monkeypatch):
    # the original's SPS has one short-term set (12-13 live test: the GPU's encoder cannot write it, libx265 none)
    v, pv, cmds = _share_env(monkeypatch, _hevc_sps_x265(dpb=(4, 2, 4)))
    pv["nals"][1] = _hevc_sps_x265(sets=_SETS[:1])
    vps = pv["nals"][0]
    monkeypatch.setattr(st, "parse_cp", lambda codec, cp: {"nals": [vps, _hevc_sps_x265(dpb=(4, 2, 4)), _PPS0],
                                                           "nal_len": 4})
    notes = []
    ids, shared, est = st.share_sps(v, {"codec": HEVC}, pv, {"vps": 1, "sps": 1, "pps": 15}, "repl", 10.0,
                                    lambda n: "/w/" + n, notes, run=cmds.append)
    assert shared and notes == ["the original's SPS"]
    assert ids == {"vps": 1, "sps": 0, "pps": 15, "share": True, "rps": 8, "pps2": 7}
    assert est < 60  # our two PPSs


def test_share_sps_falls_back_when_our_pps_has_fields_the_slice_edit_cannot_take(monkeypatch):
    v, pv, cmds = _share_env(monkeypatch, _hevc_sps_x265(dpb=(4, 2, 4)))  # its PPS has an output flag
    pv["nals"][1] = _hevc_sps_x265(sets=_SETS[:1])
    notes = []
    pid = {"vps": 1, "sps": 1, "pps": 15}
    ids, shared, _ = st.share_sps(v, {"codec": HEVC}, pv, pid, "repl", 10.0, lambda n: "/w/" + n, notes,
                                  run=cmds.append)
    assert (ids, shared) == (pid, False) and "cannot point at the original's SPS" in notes[0]


def test_share_sps_falls_back_to_own_sets_when_the_probe_differs(monkeypatch):
    v, pv, cmds = _share_env(monkeypatch, _hevc_sps_x265(h=1088, conf=(0, 0, 0, 4)))
    notes = []
    pid = {"vps": 1, "sps": 1, "pps": 15}
    ids, shared, est = st.share_sps(v, {"codec": HEVC}, pv, pid, "repl", 10.0, lambda n: "/w/" + n, notes,
                                    run=cmds.append)
    assert (ids, shared, est, v["x265"]) == (pid, False, 250, [])
    assert notes[0].startswith("own SPS: ") and "height 1080, ours 1088" in notes[0]


def test_share_sps_falls_back_when_libx265_refuses_the_parameters(monkeypatch):
    v, pv, _cmds = _share_env(monkeypatch, _hevc_sps_x265())
    notes = []
    pid = {"vps": 1, "sps": 1, "pps": 15}

    def refuse(cmd):
        raise st.ToolError("ffmpeg failed: Invalid argument")
    ids, shared, est = st.share_sps(v, {"codec": HEVC}, pv, pid, "repl", 10.0, lambda n: "/w/" + n, notes, run=refuse)
    assert (ids, shared, v["x265"]) == (pid, False, []) and "matched encode failed" in notes[0]


# an original the GPU's encoder may have written: 32-pixel trees of 16-pixel blocks, four reference sets
_NV_SETS = _SETS + ("0" + _ue(1) + _ue(0) + _ue(0) + "1",)


def _share(v, pv, run, notes, gpu="hevc_qsv"):
    return st.share_sps(v, {"codec": HEVC}, pv, {"vps": 1, "sps": 1, "pps": 15}, "repl", 10.0,
                        lambda n: "/w/" + n, notes, run=run, gpu=gpu)


def test_a_rebuilt_set_that_already_has_ids_is_refused():
    with pytest.raises(st.ToolError):
        st.set_nal_ids(AVC, _avc_pps(1, 0), {"sps": 3, "pps": 17})


def _vpackets_S(monkeypatch, pk, cp_nals, pid, keep):
    from types import SimpleNamespace
    avcc = bytes([1, 66, 0, 30, 0xFC | 3, 0xE0 | 1]) + struct.pack(">H", len(cp_nals[0])) + cp_nals[0] + b"\x01" \
        + struct.pack(">H", len(cp_nals[1])) + cp_nals[1]
    m2 = SimpleNamespace(tracks={1: {"private": avcc}}, vtrack=1)
    monkeypatch.setattr(st, "read_stream", lambda path: (m2, pk))
    return SimpleNamespace(vt={"codec": AVC}, nal_len=4, keep_ps=keep, pid=pid)


def test_every_rebuilt_keyframe_starts_with_the_originals_sets_and_no_set_follows_a_slice(monkeypatch):
    ids = {"sps": 3, "pps": 17}
    orig = [_avc_sps(0), _avc_pps(0, 0)]
    sl_key = _avc_slice(0, "1010" * 8)
    sl_p = _avc_slice(0, "0011" * 8, nal=0x41)
    pk = [(1, 0.0, True, st.length_prefixed([sl_key], 4), None), (1, 0.04, False, st.length_prefixed([sl_p], 4), None),
          (1, 0.08, True, st.length_prefixed([sl_key], 4), None)]
    S = _vpackets_S(monkeypatch, pk, [_avc_sps(0), _avc_pps(0, 0)], ids, st.length_prefixed(orig, 4))
    for _t, key, data in st.vpackets(S, "x", [0, 40, 80]):
        nals = list(st.split_nals(data, 4))
        types = [n[0] & 0x1F for n in nals]
        if key:
            assert types == [7, 8, 7, 8, 5] and nals[:2] == orig  # the original's first, ours (new ids) next
            assert st.ps_ids(AVC, nals[2:4]) == (set(), {3}, {17})
        else:
            assert types == [1]
        r = _read(nals[-1], 1)  # a slice is the last NAL, and it names our PPS
        r.ue(), r.ue()
        assert r.ue() == 17
    # libx264 (the encoder chose the ids) with sets that differ: the original's in front, nothing rewritten
    S.pid = None
    out = st.vpackets(S, "x", [0, 40, 80])
    assert [n[0] & 0x1F for n in st.split_nals(out[0][2], 4)] == [7, 8, 7, 8, 5]
    S.keep_ps = b""  # identical sets: only ours
    out = st.vpackets(S, "x", [0, 40, 80])
    assert [n[0] & 0x1F for n in st.split_nals(out[0][2], 4)] == [7, 8, 5]


def test_lead_pictures_at_a_cue_name_the_first_rebuilt_keyframe_and_its_time():
    seg, A = 100, 1000
    # the rebuilt keyframe sits at the first leading picture's slot (1958), the cue is at the first shown picture
    c1 = st.pack_interval(1958, [st.block_bytes(2, 0, True, b"aud"), st.block_bytes(1, 0, True, b"key"),
                                 st.block_bytes(1, 42, False, b"p")], 100)
    B = A + len(c1)
    idx = st.block_index(c1, A)
    assert [(tr, t) for *_, tr, t in idx] == [(2, 1958), (1, 1958), (1, 2000)]
    cues = _cue(2000, 1, A - seg, rel=0)
    base = B + 10
    data = bytearray(base) + bytearray(cues)
    patches, rep = st.cue_patches(st.cue_refs(bytes(data[base:]), base), seg, A, B, idx, video=1)
    for at, b in patches:
        data[at] = b
    r = st.cue_refs(bytes(data[base:]), base)[0]
    key = idx[1]
    assert (r["t"], r["pos"] + seg, r["rel"]) == (1958, key[0], key[2] - key[1])
    assert rep["to_lead_key"] == 1
    # without lead pictures the cue keeps its time
    c2 = st.pack_interval(2000, [st.block_bytes(1, 0, True, b"key")], 60)
    idx = st.block_index(c2, A)
    b2 = A + len(c2) + 10
    d2 = bytearray(b2) + bytearray(_cue(2000, 1, A - seg, rel=0))
    patches, rep = st.cue_patches(st.cue_refs(bytes(d2[b2:]), b2), seg, A, A + len(c2), idx, video=1)
    for at, b in patches:
        d2[at] = b
    assert rep["to_lead_key"] == 0 and st.cue_refs(bytes(d2[b2:]), b2)[0]["t"] == 2000


# ---------------------------------------------------------------- a long gap: the other tracks in blocks

def test_an_audio_encode_may_start_on_whole_packets_and_whole_milliseconds_only():
    assert st.aux_step_ms({"codec": "A_AC3", "rate": 48000}) == 32      # one packet of 1536 samples
    assert st.aux_step_ms({"codec": "A_AAC", "rate": 48000}) == 64      # three of 1024: one is 21.33 ms
    assert st.aux_step_ms({"codec": "A_AAC", "rate": 44100}) == 10240   # 441 of them
    assert st.aux_step_ms({"codec": "A_TRUEHD", "rate": 48000}) == 15360  # no fixed packet: one that every size divides
    assert st.aux_step_ms({"codec": "A_AC3"}) == 1                      # no rate known


def test_the_short_index_of_a_long_gap_gives_the_cue_patches_of_the_whole_one():
    seg, A = 100, 1000
    # the first cluster opens with a keyframe at a leading picture's slot, before its cue at 2000
    c1 = st.pack_interval(1958, [st.block_bytes(2, 0, True, b"aud"), st.block_bytes(1, 0, True, b"key1"),
                                 st.block_bytes(2, 32, True, b"aud"), st.block_bytes(1, 42, False, b"p"),
                                 st.block_bytes(2, 64, True, b"aud"), st.block_bytes(1, 84, False, b"p"),
                                 st.block_bytes(3, 542, True, b"sub", 900)], 120)
    c2 = st.pack_interval(4000, [st.block_bytes(1, 0, True, b"key2"), st.block_bytes(2, 0, True, b"aud")], 60)
    B = A + len(c1 + c2)
    idx = st.block_index(c1 + c2, A)
    assert len(idx) == 9
    cues = (_cue(2000, 1, A - seg, rel=0) + _cue(2500, 3, A - seg + 50, rel=0) + _cue(3000, 3, A - seg + 60, rel=0)
            + _cue(4000, 1, A + len(c1) - seg, rel=0))
    refs = st.cue_refs(cues, B + 10)
    short = st.cue_index(refs, 1, idx)
    # each cluster's first block and first picture, and the blocks a cue names
    assert [(tr, t) for *_, tr, t in short] == [(2, 1958), (1, 1958), (1, 2000), (3, 2500), (1, 4000)]
    patches, rep = st.cue_patches(refs, seg, A, B, short, 1)
    assert (patches, rep) == st.cue_patches(refs, seg, A, B, idx, 1)
    assert patches and rep["in_gap"] == 4 and rep["to_lead_key"] == 1 and rep["unmatched"] == 1


def _long_gap(tmp_path, monkeypatch, codec="A_AC3", rate=48000, frame=1536, blocks=((0, 3), (3, 6))):
    """The plan of a long gap as aux_block and build_chunk take it: six cue intervals of 10 s and 40 kB from
    100 s on (1 ms ticks), a chunk each, in `blocks` of intervals. Track 2 is encoded: the stand-in for
    ffmpeg gives packets of `frame` samples from the encode's start, each at a whole millisecond, and the
    first ten of an encode that starts inside the gap are not those of one from its start (the encoder has
    not settled). Track 3 is copied from a replacement that runs 3.5 s later, a packet every 25 ms. Track
    5 is one subtitle the original kept. Returns (S, track 2's encodes as (ms after its first packet,
    seconds), the reads of the replacement as (from, to)). One S at a time: the stand-ins are the last one's."""
    from fractions import Fraction
    from types import SimpleNamespace
    ivt, end_t, off, lead, room = [100000 + 10000 * i for i in range(6)], 160000, 3.5, 10, 40_000
    encs, reads = [], []
    t2 = {"number": 2, "type": 2, "codec": codec, "rate": rate, "private": b"cfg", "lang": "und"}

    def timed(cmd):
        if cmd[0] == "aux":
            encs.append((round((cmd[1] - (ivt[0] - lead) / 1000 - off) * 1000), cmd[2]))

    def read_stream(path, kinds=(1,)):
        ms, dur = encs[-1]
        first, rem = divmod(ms * rate, frame * 1000)
        assert rem == 0, "the encode starts inside a packet of the one from the gap's start"
        pk, k = [], 0
        while k * frame / rate < dur:
            # ffmpeg writes each time as a whole millisecond from the encode's start
            pk.append((1, round(k * frame * 1000 / rate) / 1000, True,
                       b"primed" if ms and k < 10 else b"a%d" % (first + k), None))
            k += 1
        return SimpleNamespace(tracks={1: {"number": 1, "private": b"cfg"}}), pk

    def window_packets(m, t_lo, t_hi, want=None, hashed=False):
        reads.append((t_lo, t_hi))
        pk = [(off + (99999 + 25 * j) / 1000, True, b"c%d" % j, None) for j in range(-200, 2700)]
        return {7: [p for p in pk if t_lo <= p[0] < t_hi]}
    def aux_make(t, idx, ss, dur, out):
        S.timed(["aux", ss, dur])
        _m, pk = read_stream(out)
        return [(ts_, data, du) for _tr, ts_, _k, data, du in pk], False
    monkeypatch.setattr(st, "read_stream", read_stream)
    monkeypatch.setattr(st, "window_packets", window_packets)
    monkeypatch.setattr(st, "video_cmd", lambda v, src, ss, dur, bps, *a, **k: ["enc", bps])
    monkeypatch.setattr(st, "vpackets", lambda S, path, slots: [(t, i == 0, b"v%d" % t) for i, t in enumerate(slots)])
    S = SimpleNamespace(
        ivt=ivt, end_t=end_t, tol=2, tk=lambda s: round(s * 1000), secs=lambda t: t / 1000, off=off,
        lay={2: (ivt[0] - lead, end_t - lead, [t - lead for t in ivt])}, rm="repl", rmap={3: 7}, toffs={3: off},
        aux_enc=[(t2, 0)], strat={2: {"strategy": "encode", "notes": []}}, aux_made=set(), rep={}, thd_edges={},
        aux_make=aux_make, tmp=lambda name: str(tmp_path / name), timed=timed,
        kept_by=[[(5, 131000, b"sub", 2000)] if i == 3 else [] for i in range(6)], edge={},
        chunks=[dict(i0=i, i1=i + 1, k0=10 * i, k1=10 * i + 10) for i in range(6)], vtn=1, copy_video=False,
        ivs=[{"t": t, "pos": 5000 + i * room, "end_pos": 5000 + (i + 1) * room, "end_t": t + 10000}
             for i, t in enumerate(ivt)],
        kidx=[10 * i for i in range(6)], N=60, fps=Fraction(1), target=[100000 + 1000 * k for k in range(60)],
        aux_by=[[] for _ in ivt], placed_v=[], v={}, repl="r", v_start=float, ps_est=0, fb=0, pid=None,
        rate_info={"per_chunk": []}, aux_blocks=[(i0, i1, i0, i1) for i0, i1 in blocks], ahash=None,
        otracks={3: {"type": 2, "codec": "A_AC3"}},
        aux_of=[b for b, (i0, i1) in enumerate(blocks) for _ in range(i0, i1)], aux_have=[], aux_done=set())
    return S, encs, reads


def _enc_ticks(rate, frame):
    """the ticks one encode from the gap's start gives track 2's packets, as far as the gap keeps them"""
    return [t for t in (99990 + round(k * frame * 1000 / rate) for k in range(60 * rate // frame + 2)) if t < 159988]


COPY_TICKS = [99999 + 25 * j for j in range(2400)]  # track 3's, from two ticks before the gap (the tolerance)


@pytest.mark.parametrize("codec,rate,frame", [("A_AC3", 48000, 1536), ("A_AAC", 48000, 1024),
                                              ("A_AAC", 44100, 1024)])
def test_the_blocks_of_a_long_gap_join_with_no_packet_lost_and_none_twice(tmp_path, monkeypatch, codec, rate, frame):
    S, encs, reads = _long_gap(tmp_path, monkeypatch, codec, rate, frame)
    whole = st.aux_block(S, 0, 6)
    a, b = st.aux_block(S, 0, 3), st.aux_block(S, 3, 6)
    # every packet in the interval, at the tick and with the bytes that one block of the whole gap gives it:
    # none of the second encode's first packets is kept
    assert a + b == whole
    got = [x for iv in a + b for x in iv]
    assert [x[1] for x in got if x[0] == 2] == _enc_ticks(rate, frame)
    assert [x[1] for x in got if x[0] == 3] == COPY_TICKS
    assert [x for x in got if x[0] == 5] == [(5, 131000, b"sub", 2000)]
    assert max(x[1] for x in a[2]) < 129988 <= min(x[1] for x in b[0])  # where the two blocks meet
    # the replacement is read around each block only, a second more on each side
    assert [round(hi - lo, 3) for lo, hi in reads] == [62.0, 31.998, 32.002]
    # the second block's encode starts at least PRE_ROLL_S before the block, on a packet of the first one's
    step = st.aux_step_ms(S.aux_enc[0][0])
    (ms0, d0), (ms1, d1), (ms2, d2) = encs
    assert (ms0, ms1) == (0, 0) and d0 == pytest.approx(60.1) and d1 == pytest.approx(30.998)
    assert ms2 % step == 0 and 2000 <= 29998 - ms2 < 2000 + step
    assert d2 == pytest.approx(60.1 - ms2 / 1000)


@pytest.mark.parametrize("order", [((0, 3), (3, 6)), ((3, 6), (0, 3))])
def test_the_truehd_units_around_a_block_join_are_one_encode_s_up_to_the_next_major_sync(tmp_path, monkeypatch, order):
    # blocks are cut on cue intervals, not on the encoder's 16 units: the units after the join decoded against the
    # state the other encode's major sync had set
    S, _encs, _reads = _long_gap(tmp_path, monkeypatch, "A_TRUEHD")
    runs = []

    def aux_make(t, idx, ss, dur, out):  # as thd_block: the units from the major sync at or before ss, named by their encode
        ms = round((ss - S.off - 99.99) * 1000)
        j0 = ms * 6 // 5 // 16 * 16
        runs.append(j0)
        return [(st.thd_stamp(0.0, j, 1 / 1200, ms), b"....%s%d:%d" % (st.TRUEHD_MAJOR if j % 16 == 0 else b"unit", len(runs), j),
                 1 / 1200) for j in range(j0, int((ms / 1000 + dur) * 1200) + 1)], False
    S.aux_make = aux_make
    got = {b: st.aux_block(S, *b) for b in order}
    us = [x[2][8:].split(b":") for b in sorted(got) for iv in got[b] for x in iv if x[0] == 2]
    assert [int(j) for _r, j in us] == list(range(len(us))) and len(us) > 70000  # none lost, none twice
    join = sum(1 for iv in got[(0, 3)] for x in iv if x[0] == 2)  # the first unit of the later block
    assert join % 16 and runs[order.index((3, 6))]  # the blocks meet inside a group, and the later encode is one of its own
    assert {r for r, _j in us} == {b"1", b"2"} and all(len({r for r, _j in us[k:k + 16]}) == 1 for k in range(0, len(us), 16))
    assert us[join][0] == b"1"  # the group is the encode's that made it first, whichever block that was


def test_an_mp3_frame_of_a_block_takes_no_data_from_the_frames_before_it(tmp_path):
    # the first frames of a long gap's block pointed into the bytes of the encode that made the block before
    def back(*opts):  # each frame's main_data_begin: how many bytes before the frame its data starts
        out = str(tmp_path / "a.mkv")
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "aevalsrc='sin(2765*t)*lt(mod(t,0.5),0.1)':s=48000:d=3", "-vn", "-c:a", "libmp3lame", "-b:a", "128000", *opts, out],
                       check=True)
        return [int.from_bytes(x[3][4:6], "big") >> 7 for x in st.read_stream(out)[1]]
    assert any(back())
    alone = back(*st.BLOCK_OPTS["A_MPEG/L3"])
    assert len(alone) > 100 and not any(alone)


def test_a_long_gap_refuses_a_donor_whose_audio_units_are_not_the_originals(tmp_path, monkeypatch):
    S, _encs, _reads = _long_gap(tmp_path, monkeypatch)
    S.ahash = ({3: "A_AC3"}, [(5000, 3, 100000, -1, bytes(range(5)) * 20)])  # 20 units the donor's packets do not hold
    with pytest.raises(st.ToolError, match="track 3.*not the original's"):
        st.aux_block(S, 0, 3)


def test_a_sound_encode_that_ends_before_the_end_asked_for_is_an_error_not_a_silent_rest():
    # ffmpeg returns 0 when its input ends early: a cut read of the release left the rest of a 300 s block without sound
    t = {"number": 2, "type": 2, "codec": "A_AC3"}
    pk = [(i * 0.032, b"x", 0.032) for i in range(150)]  # 4.8 s of sound
    at_b = [(1, 9), (2, 9)]
    assert st.aux_whole(t, pk, 5.0, at_b) is pk and st.aux_whole(t, pk, 4.8 + st.AUX_SHORT_S, at_b) is pk
    assert st.aux_whole(t, [(x[0], x[1], None) for x in pk], 5.0, at_b)  # packets that state no length: by the last one's start
    with pytest.raises(st.ToolError, match="track 2 ends 4.8 s into the 300.0 s"):
        st.aux_whole(t, pk, 300.0, at_b)
    with pytest.raises(st.ToolError, match="ends 0.0 s"):
        st.aux_whole(t, [], 5.0, at_b)
    assert st.aux_whole(t, pk[:3], 1.0, at_b)  # plan()'s 1 s trial of a long gap's encoder
    assert st.aux_whole(dict(t, type=17), pk[:3], 300.0, [(2, 0)])  # subtitles: nothing is stored where nothing is said
    assert st.aux_whole(t, pk, 300.0, [(1, 9), (3, 9)]) is pk  # nothing of it behind the gap: the film's own sound may end inside


def test_a_track_that_cannot_be_encoded_fails_the_piece_and_only_subtitles_are_left_out(tmp_path, monkeypatch):
    def down(cmd):
        raise st.ToolError("no such encoder")
    S, _encs, _reads = _long_gap(tmp_path, monkeypatch)
    S.timed = down
    with pytest.raises(st.ToolError):  # a sound track's first block too: left out, hours of the film played silent
        st.aux_block(S, 0, 3)
    assert S.strat[2]["strategy"] == "encode" and "unmatched" not in S.rep and not S.aux_made
    S.aux_enc[0][0]["type"] = 17
    a = st.aux_block(S, 0, 3)  # text subtitles, their first block: the track is left out, as in a short gap
    assert {x[0] for iv in a for x in iv} == {3}
    assert S.strat[2]["strategy"] == "none" and [u["track"] for u in S.rep["unmatched"]] == [2]
    assert {x[0] for iv in st.aux_block(S, 3, 6) for x in iv} == {3, 5}  # and it stays out
    S, _encs, _reads = _long_gap(tmp_path, monkeypatch)
    st.aux_block(S, 0, 3)
    S.timed = down
    with pytest.raises(st.ToolError):  # after a block that has it: the track gets no hole in the middle
        st.aux_block(S, 3, 6)
    assert S.strat[2]["strategy"] == "encode" and "unmatched" not in S.rep


def test_a_truehd_track_whose_first_block_fails_is_not_left_out_for_the_whole_gap(tmp_path, monkeypatch):
    # its plan encoded it already (the probes of its bit depth) and refuses a donor it cannot encode: a first block that
    # fails (a read of the donor) is tried again like any later one, or the rest of the gap plays silent
    def down(cmd):
        raise st.ToolError("a read of the donor failed")
    S, _encs, _reads = _long_gap(tmp_path, monkeypatch, codec="A_TRUEHD")
    ok, S.timed = S.timed, down
    with pytest.raises(st.ToolError):
        st.aux_block(S, 0, 3)
    assert S.strat[2]["strategy"] == "encode" and "unmatched" not in S.rep
    S.timed = ok
    assert 2 in {x[0] for iv in st.aux_block(S, 0, 3) for x in iv}  # the piece tried again has its sound


def test_a_block_is_made_once_and_the_two_used_last_are_kept(monkeypatch):
    from types import SimpleNamespace
    made = []

    def aux_block(S, i0, i1):
        made.append((i0, i1))
        return [[("x", i)] for i in range(i0, i1)]
    monkeypatch.setattr(st, "aux_block", aux_block)
    monkeypatch.setattr(st, "balance_aux", lambda *a, **k: 0)
    monkeypatch.setattr(st, "room_bytes", lambda *a, **k: (0, st.ROOM_MIN))
    monkeypatch.setattr(st, "AUX_KEEP", 2)
    S = SimpleNamespace(aux_blocks=[(0, 2, 0, 1), (2, 4, 1, 2), (4, 6, 2, 3)], aux_of=[0, 1, 2], aux_have=[],
                        aux_by=[[] for _ in range(6)], ivs=[None] * 6, kidx=[0] * 6, N=0, ps_est=0, pid=None, fb=0)
    assert st.aux_fill(S, 0) == 0 and st.aux_fill(S, 0) == 0
    assert made == [(0, 2)] and S.aux_by[:2] == [[("x", 0)], [("x", 1)]]
    st.aux_fill(S, 1)
    st.aux_fill(S, 2)  # a third block: the one used longest ago goes
    assert S.aux_have == [1, 2] and S.aux_by[:2] == [[], []] and S.aux_by[2] == [("x", 2)]
    st.aux_fill(S, 0)  # a viewer who went back: made again
    assert made == [(0, 2), (2, 4), (4, 6), (0, 2)] and S.aux_have == [2, 0]


def _pieces(S, order):
    """the rebuilt range of _long_gap's S, its pieces built in this order"""
    got = sorted(st.build_chunk(S, c)[:2] for c in order)
    assert [pos for pos, _b in got] == [5000 + 40_000 * i for i in range(6)]
    return b"".join(blob for _pos, blob in got)


def test_a_long_gap_built_piece_by_piece_in_any_order_is_the_gap_built_from_one_block(tmp_path, monkeypatch):
    S, encs, _reads = _long_gap(tmp_path, monkeypatch, blocks=((0, 6),))
    one = _pieces(S, range(6))
    assert len(encs) == 1
    S, encs, reads = _long_gap(tmp_path, monkeypatch)
    blob = _pieces(S, [3, 4, 0, 5, 1, 2])  # a viewer in the second block first, then what lies behind them
    assert blob == one and len(blob) == 6 * 40_000
    assert len(encs) == 2 and len(reads) == 2  # each block made once, whatever the order of its pieces
    assert S.aux_have == [] and S.aux_by == [[] for _ in range(6)]  # and freed when its last piece was built
    # each chunk got its rate when it was built, from the room its block's packets leave
    assert all(ch["maxr"] > ch["bps"] > 0 for ch in S.chunks) and len(S.rate_info["per_chunk"]) == 6
    # read back as a player reads it: every track's packets once, in order, at their times
    by = {}
    for *_, tr, t in st.block_index(blob, 5000):
        by.setdefault(tr, []).append(t)
    assert by == {1: [100000 + 1000 * k for k in range(60)], 2: _enc_ticks(48000, 1536), 3: COPY_TICKS, 5: [131000]}


def test_a_one_chunk_block_with_no_room_takes_the_next_block_in_and_balances_as_one(tmp_path, monkeypatch):
    S, _encs, _reads = _long_gap(tmp_path, monkeypatch, blocks=((0, 1), (1, 6)))
    pos = 5000
    for iv, size in zip(S.ivs, [5_000] + [40_000] * 5):
        iv["pos"], iv["end_pos"] = pos, pos + size
        pos += size
    st.aux_fill(S, 0)
    assert S.aux_blocks[0] == (0, 6, 0, 6) and S.aux_of == [0] * 6 and S.aux_blocks[1][2] == S.aux_blocks[1][3]
    assert st.room_bytes(S.ivs, 0, S.aux_by[0], S.kidx, S.N, S.ps_est, S.pid)[1] >= st.ROOM_MIN


@pytest.mark.parametrize("small", [(1,), (3, 4)])  # inside a chunk; two in a row from a chunk's start on
def test_a_long_gap_moves_audio_next_door_from_an_interval_its_audio_fills(tmp_path, monkeypatch, small):
    # 12-14 (1464): a long gap's packets come a block at a time, after the plan, so aux_fill balances them, over the whole
    # block: within a chunk only, two overfull intervals from a chunk's start on were refused with every release
    S, _encs, _reads = _long_gap(tmp_path, monkeypatch, blocks=((0, 6),))
    S.chunks, S.aux_of, S.aux_blocks = [dict(i0=0, i1=3, k0=0, k1=30), dict(i0=3, i1=6, k0=30, k1=60)], [0, 0], [(0, 6, 0, 2)]
    pos, sizes = 5000, [5_000 if i in small else 40_000 for i in range(6)]
    for iv, size in zip(S.ivs, sizes):
        iv["pos"], iv["end_pos"] = pos, pos + size
        pos += size
    keys = {S.target[k] for k in S.kidx}
    monkeypatch.setattr(st, "vpackets", lambda S_, path, slots: [(t, t in keys, b"v%d" % t) for t in slots])
    raw = st.aux_block(S, 0, 6)

    def room(i, by):
        return st.room_bytes(S.ivs, i, by[i], S.kidx, S.N, S.ps_est, S.pid)[1]
    assert all(room(i, raw) < 0 for i in small)  # 10 s of two tracks' packets do not even fit in 5 kB
    (at, one, per1), (at2, two, per2) = st.build_chunk(S, 0), st.build_chunk(S, 1)
    per = per1 + per2
    assert at == 5000 and at2 == 5000 + len(one) and len(one + two) == sum(sizes) and [p["budget"] for p in per] == sizes
    assert all(room(i, S.aux_by) >= st.ROOM_WANT and per[i]["floor"] == 0 for i in small)
    by = {}
    for *_, tr, t in st.block_index(one + two, 5000):
        by.setdefault(tr, []).append(t)
    assert all(ts == sorted(set(ts)) for ts in by.values())  # each track's packets once, in order
    assert all(by[tr] == [x[1] for y in raw for x in y if x[0] == tr] for tr in (2, 3))


def test_a_short_gap_is_built_from_what_its_plan_made(tmp_path, monkeypatch):
    def no_block(S, i0, i1):
        raise AssertionError("a short gap has no blocks")
    monkeypatch.setattr(st, "aux_block", no_block)
    per, rates = _one_interval(tmp_path, monkeypatch, 50_000)
    assert per[0]["retries"] == 0 and rates == []


def test_std_fps_tells_24_from_24000_1001_in_millisecond_times():
    for f in (Fraction(24), Fraction(24000, 1001), Fraction(25)):
        ts = [round(k * 1e9 / f / 1e6) for k in range(1440)]
        assert st.std_fps(st.mean_period(ts, 1e6)) == f
    assert st.std_fps(41_000_000) is None


def test_grid_fit_takes_a_24_fps_file_whose_default_duration_says_42_ms():
    # 12-13: a 24 fps file stored with a 42 ms DefaultDuration; its ms times step 42, 42, 41
    ts = [round(k * 1e9 / 24 / 1e6) for k in range(400)]
    assert st.grid_fit(ts[:100] + ts[300:], 42_000_000, 1e6) is None
    dd = float(st.NS / st.std_fps(st.mean_period(ts[:100], 1e6)))
    fit = st.grid_fit(ts[:100] + ts[300:], dd, 1e6)
    assert fit and st.grid_ticks(fit, 1e6, ts[0], ts[-1] + 1) == ts


def test_an_interval_with_no_room_for_a_picture_is_planned_and_only_overfilling_audio_refuses():
    # census 1482: a 4K second 159 bytes short of any picture; its audio alone still fits
    ivs = [dict(t=0, end_t=1000, pos=0, end_pos=9_000)]
    secs = lambda t: t / 1000  # noqa: E731
    fits = [(2, j * 32, b"a" * 290, None) for j in range(30)]
    base, vb = st.room_bytes(ivs, 0, fits, [0], 24, 100, None)
    assert vb < 0 and base <= 9_000
    assert st.video_room(ivs, 0, fits, [0], 24, 100, None, secs) == (base, None)
    over = [(2, j * 32, b"a" * 310, None) for j in range(30)]
    with pytest.raises(st.Refuse, match="other tracks"):
        st.video_room(ivs, 0, over, [0], 24, 100, None, secs)


def test_balance_aux_moves_audio_ahead_out_of_a_full_interval():
    # three 1 s intervals; the middle one is 9 kB and its 30 audio packets take 7.5 kB of it
    ivs, pos = [], 0
    for k, size in enumerate((300_000, 9_000, 300_000)):
        ivs.append(dict(t=k * 1000, end_t=(k + 1) * 1000, pos=pos, end_pos=pos + size))
        pos += size
    aux_by = [[(2, k * 1000 + j * 32, b"a" * 240, None) for j in range(30)] for k in range(3)]
    kidx, N = [0, 24, 48], 72
    assert st.room_bytes(ivs, 1, aux_by[1], kidx, N, 100, None)[1] < st.ROOM_MIN
    assert st.video_room(ivs, 1, aux_by[1], kidx, N, 100, None, lambda t: t / 1000)[1] is None  # floor_v's only
    moved = st.balance_aux(ivs, aux_by, kidx, N, 100, None)
    assert moved and st.room_bytes(ivs, 1, aux_by[1], kidx, N, 100, None)[1] >= st.ROOM_WANT
    assert len(aux_by[0]) == 30 + moved and len(aux_by[2]) == 30
    assert max(x[1] for x in aux_by[0]) < min(x[1] for x in aux_by[1])  # the earliest went, in order
    blob, _ = st.interval_blob(ivs[0]["t"], 1, [(0, True, b"v" * 1000)], aux_by[0], 300_000)
    assert blob is not None and len(blob) == 300_000


def test_balance_aux_passes_audio_back_through_a_run_of_tight_intervals():
    # a silent fade to black: two tight seconds after a full one; the second's packets go through the first
    ivs, pos = [], 0
    for k, size in enumerate((300_000, 9_000, 9_000)):
        ivs.append(dict(t=k * 1000, end_t=(k + 1) * 1000, pos=pos, end_pos=pos + size))
        pos += size
    aux_by = [[(2, k * 1000 + j * 32, b"a" * 240, None) for j in range(30)] for k in range(3)]
    kidx, N = [0, 24, 48], 72
    assert st.balance_aux(ivs, aux_by, kidx, N, 100, None)
    assert all(st.room_bytes(ivs, i, aux_by[i], kidx, N, 100, None)[1] >= st.ROOM_WANT for i in (1, 2))
    times = [x[1] for i in range(3) for x in sorted(aux_by[i], key=lambda z: z[1])]
    assert times == sorted(times) and len(times) == 90  # nothing lost, still in time order across intervals
    assert st.balance_aux(ivs, [list(a) for a in aux_by], kidx, N, 100, None) == 0


@pytest.mark.parametrize("sizes", [(300_000, 3_500, 3_500), (300_000, 3_500, 3_500, 3_500)])
def test_balance_aux_passes_audio_through_intervals_too_small_for_the_room_it_wants(sizes):
    # black, near-silent seconds of 3.5 kB: under ROOM_WANT with no audio at all. The later ones' packets go
    # through the ones before (the undo of a packet the neighbour had passed on raised ValueError: no build)
    ivs, pos, n = [], 0, len(sizes)
    for k, size in enumerate(sizes):
        ivs.append(dict(t=k * 1000, end_t=(k + 1) * 1000, pos=pos, end_pos=pos + size))
        pos += size
    aux_by = [[(2, k * 1000 + j * 32, b"a" * 240, None) for j in range(30)] for k in range(n)]
    kidx, N = [24 * k for k in range(n)], 24 * n
    assert st.ROOM_MIN <= st.room_bytes(ivs, 1, [], kidx, N, 100, None)[1] < st.ROOM_WANT
    assert st.balance_aux(ivs, aux_by, kidx, N, 100, None)
    assert all(st.room_bytes(ivs, i, aux_by[i], kidx, N, 100, None)[1] >= st.ROOM_MIN for i in range(1, n))
    times = [x[1] for i in range(n) for x in sorted(aux_by[i], key=lambda z: z[1])]
    assert times == sorted(times) and len(times) == 30 * n  # nothing lost, still in time order across intervals


def test_balance_aux_leaves_intervals_with_room_alone():
    ivs = [dict(t=k * 1000, end_t=(k + 1) * 1000, pos=k * 100_000, end_pos=(k + 1) * 100_000) for k in range(3)]
    aux_by = [[(2, k * 1000 + j * 32, b"a" * 240, None) for j in range(30)] for k in range(3)]
    assert st.balance_aux(ivs, aux_by, [0, 24, 48], 72, 100, None) == 0


def test_track_shift_finds_a_donor_stream_that_sits_apart_from_the_first(monkeypatch):
    rnd = random.Random(7)
    sig = [rnd.randint(0, 3000) for _ in range(40_000)]  # 40 s at 1 kHz from time 0

    def env(path, start, dur, track=0, rate=1000):
        late = 200 if (path, track) == ("repl", 1) else 0  # donor stream 1: 200 ms late against its stream 0
        i = int(round(start * 1000)) - late
        return [sig[j] if 0 <= j < len(sig) else 0 for j in range(i, i + int(round(dur * 1000)))]
    monkeypatch.setattr(st, "envelope", env)
    d, c = st.track_shift("orig", 0, "repl", 1, 30.0, 0.0)
    assert abs(d - 0.2) < 0.002 and c > 0.9
    d, c = st.track_shift("orig", 0, "repl", 0, 30.0, 0.0)
    assert abs(d) < 0.002


def test_qsv_may_share_wants_64_pixel_trees_and_plain_main_profiles():
    assert st.qsv_may_share(st.hevc_sps_fields(_hevc_sps_x265()))
    assert not st.qsv_may_share(st.hevc_sps_fields(_hevc_sps_x265(ctu_diff=2)))  # 32-pixel trees
    assert not st.qsv_may_share(st.hevc_sps_fields(_hevc_sps_x265(min_cb=1)))
    assert not st.qsv_may_share(st.hevc_sps_fields(_hevc_sps_x265(profile="00100")))
    assert not st.qsv_may_share({"stop": "PCM"})


def test_qsv_args_and_the_qsv_encode_command(monkeypatch):
    assert st.qsv_args((0, 0, 0, 0)) == ["-low_power", "0", "-bf", "0"]
    assert st.qsv_args((1, 2, 3, 1)) == ["-low_power", "1", "-bf", "2", "-refs", "3", "-b_strategy", "1"]
    monkeypatch.delenv("TIERING_QSV_DEVICE", raising=False)
    v, _pv, _cmds = _share_env(monkeypatch, None)
    v.update(enc="hevc_qsv", nvenc=st.QSV_SHARE[1])
    a = st.video_cmd(v, "r", 0, 1, 1e6, 2e6, 2e6, [5], "o.mkv")
    assert a[a.index("-init_hw_device") + 1] == "qsv=qs:hw,child_device=/dev/dri/renderD128"
    assert a.index("-init_hw_device") < a.index("-i") and a[a.index("-pix_fmt") + 1] == "p010le"
    assert a[a.index("-b_strategy") + 1] == "1" and "-forced_idr" in a and "-forced-idr" not in a
    assert "-x265-params" not in a and "-no-scenecut" not in a
    v["nvenc"] = None
    a = st.video_cmd(v, "r", 0, 1, 1e6, 2e6, 2e6, [], "o.mkv")
    assert a.count("-preset") == 1 and a[a.index("-preset") + 1] == st.QSV_OWN_PRESET == "medium"  # lab 3252: veryfast scored SSIM 0.970
    assert "-preset" not in st.video_cmd(dict(v, nvenc=st.QSV_SHARE[1]), "r", 0, 1, 1e6, 2e6, 2e6, [], "o.mkv")


def test_the_qsv_switch_is_off_unless_set(monkeypatch):
    for val, want in ((None, False), ("", False), ("0", False), ("1", True)):
        monkeypatch.delenv("TIERING_QSV", raising=False)
        if val is not None:
            monkeypatch.setenv("TIERING_QSV", val)
        assert st.qsv_on() is want
    # off: a libx265 command carries nothing of QSV's
    v, _pv, _cmds = _share_env(monkeypatch, None)
    v.update(enc="libx265", nvenc=None)
    a = st.video_cmd(v, "r", 0, 1, 1e6, 2e6, 2e6, [], "o.mkv")
    assert "-init_hw_device" not in a and "-forced-idr" in a and "-forced_idr" not in a


def test_share_sps_takes_hevc_qsv_when_its_encoder_writes_the_original_sps(monkeypatch):
    v, pv, cmds = _share_env(monkeypatch, _hevc_sps_x265(dpb=(4, 2, 4)))
    monkeypatch.setattr(st, "_QSV_SHARED", {})
    notes = []
    ids, shared, _est = _share(v, pv, cmds.append, notes, gpu="hevc_qsv")
    assert shared and ids["share"] and len(cmds) == 1 and "hevc_qsv" in cmds[0]
    assert (v["enc"], v["nvenc"]) == ("hevc_qsv", st.QSV_SHARE[0])
    assert notes == ["the original's SPS (GPU 0 0 0 0)"] and list(st._QSV_SHARED.values()) == [st.QSV_SHARE[0]]


def test_share_sps_leaves_hevc_qsv_alone_on_an_original_it_cannot_write(monkeypatch):
    v, pv, cmds = _share_env(monkeypatch, _hevc_sps_x265(dpb=(4, 2, 4)))
    pv["nals"][1] = _hevc_sps_x265(min_cb=1, ctu_diff=1)
    monkeypatch.setattr(st, "_QSV_SHARED", {})
    notes = []
    _share(v, pv, cmds.append, notes, gpu="hevc_qsv")
    assert all("hevc_qsv" not in c for c in cmds) and st._QSV_SHARED == {}


def _both_gpus(monkeypatch, orig_sps):
    v, pv, cmds = _share_env(monkeypatch, orig_sps)
    pv["nals"][1] = orig_sps
    monkeypatch.setattr(st, "_QSV_SHARED", {})
    return v, pv, cmds


def test_share_sps_never_tries_a_graphics_card_and_quick_sync_only_on_an_original_it_may_write(monkeypatch):
    v, pv, cmds = _both_gpus(monkeypatch, _hevc_sps_x265(dpb=(4, 2, 4)))  # 64-pixel trees
    _ids, shared, _est = _share(v, pv, cmds.append, [], gpu=("hevc_nvenc", "hevc_qsv"))
    assert shared and len(cmds) == 1 and "hevc_qsv" in cmds[0] and "hevc_nvenc" not in cmds[0]
    assert (v["enc"], v["nvenc"]) == ("hevc_qsv", st.QSV_SHARE[0])
    v, pv, cmds = _both_gpus(monkeypatch, _hevc_sps_x265(min_cb=1, ctu_diff=1, sets=_NV_SETS))  # 32-pixel trees
    monkeypatch.setattr(st, "parse_cp", lambda codec, cp: {"nals": [pv["nals"][0], pv["nals"][1], pv["nals"][2]],
                                                           "nal_len": 4})
    _ids, shared, _est = _share(v, pv, cmds.append, [], gpu=("hevc_nvenc", "hevc_qsv"))
    assert all("nvenc" not in " ".join(map(str, c)) for c in cmds) and v["enc"] != "hevc_nvenc"


def test_no_encoder_but_quick_sync_opens_and_a_card_has_no_command(monkeypatch):
    monkeypatch.setenv("TIERING_QSV", "1")
    ran = []
    monkeypatch.setattr(st, "_GPU_OPEN", {})
    assert not st.gpu_opens("hevc_nvenc", "yuv420p", run=lambda *a, **k: ran.append(a))
    assert ran == [] and not hasattr(st, "nvenc_args") and "av1_nvenc" not in st.AV1_ENCS
    assert st.is_cpu_enc("hevc_nvenc") and st.is_cpu_enc("h264_vaapi") and not st.is_cpu_enc("hevc_qsv")
    v = dict(enc="hevc_nvenc", w=1920, h=1080, fps="24000/1001", pix_fmt="yuv420p", hdr={"master": None, "cll": None})
    monkeypatch.setenv("TIERING_CPU_ENCODE", "0")
    with pytest.raises(st.OrigRefuse, match="TIERING_CPU_ENCODE"):
        st.video_cmd(v, "in.mkv", 0, 1.0, 1e6, 2e6, 2e6, [], "out.mkv")
    monkeypatch.setenv("TIERING_CPU_ENCODE", "1")  # even then there is no command for a card
    with pytest.raises(st.ToolError):
        st.video_cmd(v, "in.mkv", 0, 1.0, 1e6, 2e6, 2e6, [], "out.mkv")


def _drm(tmp_path, **nodes):
    """render nodes by name with the PCI address each sits at"""
    for n, addr in nodes.items():
        (tmp_path / "pci" / addr).mkdir(parents=True, exist_ok=True)
        (tmp_path / "sys" / n).mkdir(parents=True, exist_ok=True)
        (tmp_path / "sys" / n / "device").symlink_to(tmp_path / "pci" / addr)
    return str(tmp_path / "sys")


def test_qsv_device_is_the_built_in_chip_by_its_pci_address_and_a_named_node_is_checked(monkeypatch, tmp_path):
    monkeypatch.delenv("TIERING_QSV_DEVICE", raising=False)
    monkeypatch.setattr(st, "DRM_SYSFS", str(tmp_path / "none"))
    dev = lambda: st.qsv_device_args()[1].split("child_device=")[1]  # noqa: E731
    assert dev() == "/dev/dri/renderD128"  # no drm entries to check (a test box)
    # a card renumbered to renderD129 and an Arc (also Intel) at another address: only 0000:00:02.0 is the chip
    monkeypatch.setattr(st, "DRM_SYSFS", _drm(tmp_path, renderD128="0000:03:00.0", renderD129="0000:00:02.0", renderD130="0000:04:00.0"))
    assert dev() == "/dev/dri/renderD129"
    monkeypatch.setenv("TIERING_QSV_DEVICE", "/dev/dri/renderD129")
    assert dev() == "/dev/dri/renderD129"
    monkeypatch.setenv("TIERING_QSV_DEVICE", "/dev/dri/renderD130")  # an Intel Arc, named by hand
    with pytest.raises(st.NoIntelChip, match="not the built-in chip"):
        st.intel_node()
    monkeypatch.delenv("TIERING_QSV_DEVICE")
    monkeypatch.setattr(st, "DRM_SYSFS", _drm(tmp_path / "b", renderD128="0000:03:00.0"))
    with pytest.raises(st.NoIntelChip, match="built-in chip"):
        st.intel_node()


def test_without_the_built_in_chip_the_gate_names_it_and_says_so_once(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("TIERING_QSV", "1")
    monkeypatch.setenv("TIERING_CPU_ENCODE", "0")
    monkeypatch.delenv("TIERING_QSV_DEVICE", raising=False)
    monkeypatch.setattr(st, "DRM_SYSFS", _drm(tmp_path, renderD128="0000:03:00.0"))
    monkeypatch.setattr(st, "_GPU_OPEN", {})
    vt = {"codec": "V_MPEGH/ISO/HEVC", "private": b""}
    monkeypatch.setattr(st, "parse_cp", lambda c, p: {"nals": [bytes([33 << 1, 1])]})
    monkeypatch.setattr(st, "hevc_sps_fields", lambda n: {"chroma_format_idc": 1, "bit_depth_luma": 10})
    with caplog.at_level("ERROR", logger="tiering.stitch"):
        why = st._mkv_gpu_blocker(vt)
        st._mkv_gpu_blocker(vt)
    assert why.startswith("no GPU encoder opens hevc") and "built-in chip (PCI 0000:00:02.0)" in why
    assert len([r for r in caplog.records if "no video rebuild is possible" in r.message]) == 1


def test_with_qsv_on_rebuild_decodes_run_on_the_gpu_but_the_error_check_stays_on_the_cpu(monkeypatch):
    monkeypatch.setenv("TIERING_QSV_DEVICE", "/dev/dri/renderD129")
    monkeypatch.delenv("TIERING_HWDEC", raising=False)
    cmds = []
    monkeypatch.setattr(st, "run", lambda c, **k: cmds.append(c) or subprocess.CompletedProcess(c, 0, b"", b""))
    v = dict(enc="hevc_qsv", pix_fmt="yuv420p10le", fps=24, w=64, h=64, x264=[], x265=[], hdr={})

    def before_input(c):
        return c[:c.index("-i")]
    monkeypatch.setenv("TIERING_QSV", "1")
    vc = st.video_cmd(v, "in.mkv", 0, 1.0, 1e6, 2e6, 2e6, [], "out.mkv")
    pre = before_input(vc)
    assert pre[pre.index("-hwaccel") + 1] == "vaapi" and pre[pre.index("-hwaccel_device") + 1] == "va"
    assert "vaapi=va:/dev/dri/renderD129" in pre
    st.active_area("in.mkv", 0, 1, 64, 64)
    st.grey_frames("in.mkv", 0, 1)
    st.ssim_at("a.mkv", "b.mkv", 1)
    st.ffmpeg_errors("in.mkv", 0, 1)
    aa, gf, ss, fe = cmds
    assert "-hwaccel" in before_input(aa) and "-hwaccel" in before_input(gf)
    assert ss.count("-hwaccel") == 2  # each input decodes on the GPU
    assert "-hwaccel" in before_input(fe)  # no software video decode in the checks either
    monkeypatch.setenv("TIERING_HWDEC", "0")
    assert "-hwaccel" not in st.video_cmd(v, "in.mkv", 0, 1.0, 1e6, 2e6, 2e6, [], "out.mkv")
    monkeypatch.delenv("TIERING_HWDEC")
    monkeypatch.setenv("TIERING_QSV", "0")
    assert "-hwaccel" not in st.video_cmd(dict(v, enc="libx265", hdr={"master": None, "cll": None}), "in.mkv", 0, 1.0, 1e6, 2e6, 2e6, [], "out.mkv")


GPU_DEV = ["-init_hw_device", "vaapi=va:/dev/dri/renderD129", "-init_hw_device", "qsv=qs@va", "-filter_hw_device", "va"]
GPU_DEC = ["-hwaccel", "vaapi", "-hwaccel_device", "va", "-hwaccel_output_format", "vaapi"]
TONE_V = dict(enc="h264_qsv", pix_fmt="yuv420p", fps="24000/1001", w=1920, h=1080, x264=[], x265=[], hdr={})


def gpu_cmd(monkeypatch, v):
    monkeypatch.setenv("TIERING_QSV", "1")
    monkeypatch.setenv("TIERING_QSV_DEVICE", "/dev/dri/renderD129")
    monkeypatch.delenv("TIERING_HWDEC", raising=False)
    return st.video_cmd(v, "in.mkv", 0, 1.0, 1e6, 2e6, 2e6, [], "out.mkv")


def test_qsv_rebuild_keeps_frames_on_the_gpu_from_decode_to_encoder(monkeypatch):
    v = dict(enc="hevc_qsv", pix_fmt="yuv420p10le", fps="24000/1001", w=3840, h=2160, x264=[], x265=[], hdr={})
    c = gpu_cmd(monkeypatch, v)
    assert c[c.index("-y") + 1:c.index("-ss")] == GPU_DEV + GPU_DEC
    assert c[c.index("-vf") + 1] == ("hwupload,fps=24000/1001,scale_vaapi=w=3840:h=2160:format=p010,"
                                      "hwmap=derive_device=qsv,format=qsv")
    assert "-pix_fmt" not in c


def test_gpu_donor_tonemap_is_the_vpp_after_the_map(monkeypatch):
    tone = st.tonemap_vf({"color_transfer": "smpte2084"}, "yuv420p")
    v = dict(TONE_V, **st.donor_vf((1920, 1080), (1920, 800, 0, 140), (3840, 2160), (3840, 1600, 0, 280), tone=tone))
    c = gpu_cmd(monkeypatch, v)
    assert c[c.index("-vf") + 1] == (
        "hwupload,crop=3840:1600:0:280,fps=24000/1001,scale_vaapi=w=1920:h=800:format=p010,"
        "hwmap=derive_device=qsv,format=qsv,vpp_qsv=format=nv12:tonemap=1,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv,"
        "hwmap=derive_device=vaapi,format=vaapi,pad_vaapi=w=1920:h=1080:x=0:y=140,hwmap=derive_device=qsv,format=qsv")  # pad after the map: grey bars before
    same = dict(TONE_V, pre_vf=tone, primaries="bt470bg", space="bt470bg", trc="unknown")  # ours, unknown: bt709
    assert gpu_cmd(monkeypatch, same)[gpu_cmd(monkeypatch, same).index("-vf") + 1] == (
        "hwupload,fps=24000/1001,scale_vaapi=w=1920:h=1080:format=p010,"
        "hwmap=derive_device=qsv,format=qsv,vpp_qsv=format=nv12:tonemap=1"
        ",setparams=color_primaries=bt470bg:color_trc=bt709:colorspace=bt470bg:range=tv")


def test_gpu_chain_takes_a_1_to_1_crop_and_pad_of_an_odd_original(monkeypatch):
    for v, vf in ((dict(TONE_V, w=1918, **st.donor_vf((1918, 1080), (1918, 1080, 0, 0), (1920, 1080), (1918, 1080, 2, 0))),
                   "hwupload,crop=1918:1080:2:0,fps=24000/1001,scale_vaapi=w=1918:h=1080:format=nv12,hwmap=derive_device=qsv,format=qsv"),
                  (dict(TONE_V, **st.donor_vf((1920, 1080), (1918, 796, 2, 142), (1920, 800), (1918, 796, 0, 2))),
                   "hwupload,crop=1918:796:0:2,fps=24000/1001,scale_vaapi=w=1918:h=796:format=nv12,"
                   "pad_vaapi=w=1920:h=1080:x=2:y=142,hwmap=derive_device=qsv,format=qsv")):
        c = gpu_cmd(monkeypatch, v)
        assert c[c.index("-vf") + 1] == vf


@pytest.mark.parametrize("trc, primaries, wrap", (
    ("smpte2084", "bt2020", "bt2020"), ("arib-std-b67", "bt2020", "bt2020"), ("bt2020-10", "bt2020", "bt2020"),
    ("smpte2084", None, "unknown"),  # ours names none: never left at bt709
    ("bt709", "bt709", None), ("smpte170m", "smpte170m", None)))
def test_gpu_pad_is_filled_under_bt709_primaries_when_the_frames_may_be_bt2020(monkeypatch, trc, primaries, wrap):
    # pad_vaapi writes zeros (dark green) into frames tagged with bt2020 primaries; matrix, transfer and range stay as they are
    hdr = trc in st.HDR_TRC
    v = dict(TONE_V, enc="hevc_qsv", pix_fmt="yuv420p10le", primaries=primaries, trc=trc, space="bt2020nc", range="tv",
             **st.donor_vf((1920, 1080), (1918, 796, 2, 142), (1920, 800), (1918, 796, 0, 2)))
    cmd = gpu_cmd(monkeypatch, v)
    pad = "pad_vaapi=w=1920:h=1080:x=2:y=142"
    if wrap:
        pad = "setparams=color_primaries=bt709,%s,setparams=color_primaries=%s" % (pad, wrap)
    vf = cmd[cmd.index("-vf") + 1]
    assert "format=p010,%s,hwmap=" % pad in vf or (not hdr and vf.endswith("," + pad)), vf


PQ_TAGS = {"color_primaries": "bt2020", "color_transfer": "smpte2084", "color_space": "bt2020nc", "color_range": "tv"}


@pytest.mark.parametrize("theirs, more, fill, gpu", (
    ({}, {}, "", True),
    ({"color_space": "unknown"}, {}, "setparams=colorspace=bt2020nc,", True),
    ({"color_space": None, "color_range": None}, {}, "setparams=colorspace=bt2020nc:range=tv,", True),
    ({"color_range": "pc"}, {}, "", False),  # really another range: swscale converts it
    ({"color_range": "pc", "color_space": "unknown"}, {}, "setparams=colorspace=bt2020nc,", False),
    ({"color_space": "bt709"}, {}, "", False),
    ({"color_range": "pc"}, {"side_data_list": [{"dv_profile": 5}]}, "setparams=colorspace=bt2020nc:range=tv,", True),
))
def test_a_donor_of_other_colour_tags_ends_up_with_ours(monkeypatch, theirs, more, fill, gpu):
    v = dict(TONE_V, enc="hevc_qsv", pix_fmt="yuv420p10le", space="bt2020nc", range="tv",
             donor=st.donor_tags({**PQ_TAGS, **more}, {**PQ_TAGS, **theirs}))
    c = gpu_cmd(monkeypatch, v)
    assert ("-hwaccel_output_format" in c) is gpu and ("-pix_fmt" in c) is not gpu
    assert c[c.index("-vf") + 1] == (
        "hwupload," + fill + "fps=24000/1001,scale_vaapi=w=1920:h=1080:format=p010,hwmap=derive_device=qsv,format=qsv" if gpu
        else fill + "fps=24000/1001,scale=1920:1080:flags=lanczos")


def test_donor_tags_leave_an_untagged_original_and_a_tone_map_alone():
    d = {"space": "bt2020nc", "range": None}
    assert st.tag_gap(dict(TONE_V, space="unknown", donor=d)) == ("", False) == st.tag_gap(TONE_V)
    assert st.tag_gap(dict(TONE_V, space="bt709", range="tv", donor=d, pre_vf=st.tonemap_vf(PQ_TAGS, "yuv420p"))) == ("", False)
    for rsz in ((1920, 1080), (3840, 2160)):  # a larger donor is tone mapped after the scaling, in post_vf
        x = st.donor_vf((1920, 1080), (1920, 1080, 0, 0), rsz, rsz + (0, 0), tone=st.tonemap_vf(PQ_TAGS, "yuv420p"))
        assert st.tag_gap(dict(TONE_V, space="bt709", range="tv", donor=dict(d, range="tv"), **x)) == ("", False), x


def test_the_two_names_of_bt601_are_one_matrix():
    v = dict(TONE_V, space="smpte170m", range="tv")
    assert st.tag_gap(dict(v, donor={"space": "bt470bg", "range": "tv"})) == ("", False)
    assert st.tag_gap(dict(v, donor={"space": "bt709", "range": "tv"})) == ("", True)


def test_gpu_floors_use_gpu_filters_and_the_freeze_graph(monkeypatch):
    for rung, f in enumerate(("scale_vaapi=w=32:h=-2", st.GPU_FLOOR_SMALL, "drawbox_vaapi=x=0:y=0:w=iw:h=ih:color=black:t=fill")):
        c = gpu_cmd(monkeypatch, st.floor_v(TONE_V, rung))
        vf = c[c.index("-vf") + 1]
        assert vf.startswith("hwupload,%s,%s,fps=" % (f, st.FREEZE)), vf
        assert "scale=" not in vf.replace("scale_vaapi=", "") and "lutyuv" not in vf


def test_gpu_form_refuses_a_filter_it_has_no_form_for(monkeypatch):
    with pytest.raises(st.Refuse, match="no GPU form for filter eq"):
        gpu_cmd(monkeypatch, dict(TONE_V, pre_vf="eq=brightness=0.1"))


def test_cpu_encoder_or_hwdec_off_keeps_the_cpu_filter_command(monkeypatch):
    monkeypatch.setenv("TIERING_CPU_ENCODE", "1")
    c = gpu_cmd(monkeypatch, dict(TONE_V, enc="libx265", hdr={"master": None, "cll": None}))
    assert "-hwaccel_output_format" not in c and c[c.index("-vf") + 1] == st.video_filter(TONE_V) and "-pix_fmt" in c
    monkeypatch.setenv("TIERING_HWDEC", "0")
    c = st.video_cmd(TONE_V, "in.mkv", 0, 1.0, 1e6, 2e6, 2e6, [], "out.mkv")
    assert "-hwaccel_output_format" not in c and c[c.index("-vf") + 1] == st.video_filter(TONE_V) and "-pix_fmt" in c
    assert c[c.index("-init_hw_device") + 1] == "qsv=qs:hw,child_device=/dev/dri/renderD129"


def test_with_cpu_encodes_off_a_cpu_encoder_is_refused(monkeypatch):
    monkeypatch.setenv("TIERING_CPU_ENCODE", "0")
    cmd = lambda enc: st.video_cmd(dict(enc=enc, pix_fmt="yuv420p", fps=24, w=64, h=64, x264=[], x265=[], hdr={}),  # noqa: E731
                                   "in.mkv", 0, 1.0, 1e6, 2e6, 2e6, [], "out.mkv")
    for enc in ("libx265", "libx264", "libsvtav1", "libaom-av1", "hevc_nvenc", "h264_nvenc", "av1_nvenc", "hevc_vaapi"):
        with pytest.raises(st.OrigRefuse, match="TIERING_CPU_ENCODE"):  # a graphics card's encoder counts as no GPU encoder
            cmd(enc)
    assert "hevc_qsv" in cmd("hevc_qsv")
    # av1_fit skips the software encoders with the reason instead of running them
    v = dict(av1={}, w=64, h=64, pix_fmt="yuv420p", fps=24)
    why = st.av1_fit(v, b"", st.AV1_CPU, lambda n: n)
    assert "TIERING_CPU_ENCODE" in why and "libsvtav1" in why


def test_a_dolby_vision_profile_5_donor_is_refused(monkeypatch):
    monkeypatch.setattr(st, "_FILTERS", {"zscale", "tonemap"})
    rv = {"color_transfer": "smpte2084", "width": 1920, "height": 1080,
          "side_data_list": [{"side_data_type": "DOVI configuration record", "dv_profile": 5, "dv_bl_signal_compatibility_id": 0}]}
    with pytest.raises(st.Refuse, match="profile 5"):
        st.donor_fit("o.mkv", "r.mkv", 100.0, 0.0, (1920, 1080), {"color_transfer": "bt709"}, rv, {})
    rv["side_data_list"][0].update(dv_profile=8, dv_bl_signal_compatibility_id=1)  # an HDR10 base layer: tone mapped
    rep = {}
    assert "pre_vf" in st.donor_fit("o.mkv", "r.mkv", 100.0, 0.0, (1920, 1080), {"color_transfer": "bt709"}, rv, rep)


# ---------------------------------------------------------------- the offload gate with CPU video encodes off
def _avcc(profile, depth_minus8=0):
    s = bytes([0x67, profile, 0, 40]) + _bits(_ue(0), _ue(1), _ue(depth_minus8), _ue(depth_minus8), "0", "0", "1" * 24)
    p = bytes([0x68, 0xEE])
    return bytes([1, profile, 0, 40, 0xFF, 0xE1]) + struct.pack(">H", len(s)) + s + b"\x01" + struct.pack(">H", len(p)) + p


def _gate_mkv(tmp_path, profile, depth_minus8=0):
    p = str(tmp_path / "g.mkv")
    make_mkv(p, tracks_body=_track(1, 1, "V_MPEG4/ISO/AVC", w=640, h=360, cp=_avcc(profile, depth_minus8))
             + _track(2, 2, "A_EAC3", ch=6))
    return p


def _gpu_ffmpeg(monkeypatch, ok_for):
    """ffmpeg opens Quick Sync only for the pix_fmts in ok_for (as QSV names them); returns the commands it was asked"""
    cmds = []
    monkeypatch.setattr(st, "_GPU_OPEN", {})
    monkeypatch.setattr(st, "qsv_on", lambda: True)

    def run(cmd, **kw):
        cmds.append(cmd)
        return SimpleNamespace(returncode=0 if cmd[cmd.index("-vf") + 1].split(",")[0][len("format="):] in ok_for else 1)
    monkeypatch.setattr(st.subprocess, "run", run)
    return cmds


def test_gate_with_cpu_encodes_off_refuses_avi_and_asks_the_mp4_gate_for_the_gpu_path(monkeypatch):
    from tiering.offload import avistitch, mp4stitch
    monkeypatch.setenv("TIERING_CPU_ENCODE", "0")
    monkeypatch.setattr(mp4stitch, "is_mp4", lambda p: False)
    monkeypatch.setattr(avistitch, "is_avi", lambda p: True)
    monkeypatch.setattr(avistitch, "blockers", lambda p: None)
    assert "MPEG-4 ASP has no GPU encoder" in st.rebuild_blockers("a.avi")
    monkeypatch.setattr(avistitch, "is_avi", lambda p: False)
    monkeypatch.setattr(mp4stitch, "is_mp4", lambda p: True)
    asked = []
    monkeypatch.setattr(mp4stitch, "blockers", lambda p, gpu=False: asked.append(gpu))
    assert st.rebuild_blockers("a.mp4") is None and asked == [True]
    monkeypatch.setenv("TIERING_CPU_ENCODE", "1")
    assert st.rebuild_blockers("a.mp4") is None and asked == [True, False]
    monkeypatch.setattr(mp4stitch, "is_mp4", lambda p: False)
    monkeypatch.setattr(avistitch, "is_avi", lambda p: True)
    assert st.rebuild_blockers("a.avi") is None


def test_gate_with_cpu_encodes_off_asks_the_gpu_to_open_the_files_picture_format(tmp_path, monkeypatch):
    monkeypatch.setenv("TIERING_CPU_ENCODE", "0")
    cmds = _gpu_ffmpeg(monkeypatch, {"nv12"})
    assert st.rebuild_blockers(_gate_mkv(tmp_path, 100)) is None  # 8-bit 4:2:0
    assert "h264_qsv" in cmds[0] and not any("nvenc" in " ".join(c) for c in cmds)
    why = st.rebuild_blockers(_gate_mkv(tmp_path, 110, 2))  # Hi10P
    assert why == "no GPU encoder opens h264 yuv420p10le (%s)" % st.CPU_OFF
    n = len(cmds)
    st.rebuild_blockers(_gate_mkv(tmp_path, 110, 2))
    assert len(cmds) == n  # remembered


def test_gate_with_cpu_encodes_on_never_opens_an_encoder(tmp_path, monkeypatch):
    cmds = _gpu_ffmpeg(monkeypatch, set())
    assert st.rebuild_blockers(_gate_mkv(tmp_path, 110, 2)) is None and cmds == []


def test_gpu_open_test_uploads_the_format_for_qsv(monkeypatch):
    cmds = []
    monkeypatch.setattr(st, "_GPU_OPEN", {})
    monkeypatch.setattr(st, "intel_node", lambda: "/dev/dri/renderD128")
    assert st.gpu_opens("h264_qsv", "yuv420p10le", run=lambda c, **k: cmds.append(c) or SimpleNamespace(returncode=1)) is False
    assert "format=p010le,hwupload,hwmap=derive_device=qsv,format=qsv" in cmds[0] and "-pix_fmt" not in cmds[0]


def test_join_why_takes_a_non_idr_i_only_where_a_plan_may_end_at_one(monkeypatch):
    i = st.length_prefixed([RECOVERY_SEI, _i_slice(5, 20)], 4)
    m = SimpleNamespace(end=9, tracks={1: {"number": 1, "type": 1, "codec": AVC, "private": b""}},
                        clusters=lambda lo, hi, strict: iter([(lo, hi, 0, [(1, 0, True, i, 0)])]))
    monkeypatch.setattr(st, "parse_cp", lambda codec, private: {"nal_len": 4, "nals": []})
    monkeypatch.setattr(st, "h264_ctx", lambda nals, d0, nal_len: {"sps": H264_SPS, "pps": H264_PPS})
    assert "not an IDR" in st.join_why(m, 0) and st.join_why(m, 0, og=True) is None
    i = st.length_prefixed([_i_slice(5, 20)], 4)  # no recovery point: no plan can end here
    assert "recovery point" in st.join_why(m, 0, og=True)


@pytest.mark.parametrize("nal_type,joinable", [(5, True), (1, False)])
def test_join_why_reads_the_first_picture_of_the_cue_cluster(tmp_path, nal_type, joinable):
    p = str(tmp_path / "j.mkv")
    vdata = st.length_prefixed([bytes([0x60 | nal_type]) + b"\x88x"], 4)
    _seg0, rel = make_mkv(p, vdata=vdata, tracks_body=_track(1, 1, "V_MPEG4/ISO/AVC", w=640, h=360, cp=_avcc(100))
                          + _track(2, 2, "A_EAC3", ch=6))
    m = st.MkvLayout(p)
    try:
        assert (st.join_why(m, m.vcues()[1][1]) is None) is joinable
    finally:
        m.f.close()


@pytest.mark.parametrize("rv,bad", [
    ({"codec_name": "mpeg4", "pix_fmt": "yuv420p"}, True), ({"codec_name": "vc1", "pix_fmt": "yuv420p"}, True),
    ({"codec_name": "wmv3"}, True), ({"codec_name": "h264", "pix_fmt": "yuv420p10le"}, True),
    ({"codec_name": "h264", "pix_fmt": "yuv422p"}, True), ({"codec_name": "hevc", "pix_fmt": "yuv444p"}, True),
    ({"codec_name": "hevc", "pix_fmt": "yuv420p12le"}, True),
    ({"codec_name": "h264", "pix_fmt": "yuv420p"}, False), ({"codec_name": "hevc", "pix_fmt": "yuv420p10le"}, False),
    ({"codec_name": "av1", "pix_fmt": "yuv420p10le"}, False), ({"codec_name": "mpeg2video", "pix_fmt": "yuv420p"}, False),
    ({}, False)])
def test_a_donor_the_gpu_cannot_decode_is_refused_with_cpu_off(monkeypatch, rv, bad):
    monkeypatch.delenv("TIERING_CPU_ENCODE", raising=False)
    assert bool(st.donor_gpu_blocker(rv)) is bad
    if bad:
        with pytest.raises(st.Refuse, match="Quick Sync"):
            st.donor_fit("o.mkv", "r.mkv", 100.0, 0.0, (1920, 1080), {}, rv, {})
    monkeypatch.setenv("TIERING_CPU_ENCODE", "1")
    assert st.donor_gpu_blocker(rv) is None


# ---------------------------------------------------------------- Dolby Vision and HDR10+ in a rebuilt stretch

def _dv_track(num, codec, profile, compat, box=b"dvvC", colour=b""):
    rec = bytes([1, 0, profile << 1, 0x10 | 1, compat << 4]) + bytes(19)  # DOVIDecoderConfigurationRecord, 24 bytes
    mapping = st.element(st.BLOCKADDMAP, st.element(st.BLOCKADDTYPE, st.uint(int.from_bytes(box, "big")))
                         + st.element(st.BLOCKADDEXTRA, rec))
    return st.element(st.TRACKENTRY, st.element(st.TRACKNUMBER, st.uint(num)) + st.element(st.TRACKTYPE, st.uint(1))
                      + st.element(st.CODECID, codec.encode()) + mapping
                      + st.element(st.VIDEO, st.element(st.PIXW, st.uint(640)) + st.element(st.PIXH, st.uint(360)) + colour))


def test_the_dolby_vision_record_of_an_mkv_video_track_is_read(tmp_path):
    p = str(tmp_path / "dv.mkv")
    make_mkv(p, tracks_body=_dv_track(1, "V_MPEGH/ISO/HEVC", 8, 1, b"dvcC") + _track(2, 2, "A_EAC3", ch=6))
    m = st.MkvLayout(p)
    try:
        assert m.tracks[1]["dv"] == (8, 1) and m.tracks[2]["dv"] is None
    finally:
        m.f.close()


@pytest.mark.parametrize("codec,profile,compat,why", [
    ("V_MPEGH/ISO/HEVC", 5, 0, None),   # its RPUs are copied picture by picture from the donor
    ("V_MPEGH/ISO/HEVC", 8, 1, None),   # HDR10 base: a screen without Dolby Vision shows it
    ("V_MPEGH/ISO/HEVC", 8, 4, None),
    ("V_MPEGH/ISO/HEVC", 7, 6, None),
    ("V_AV1", 10, 1, None),             # its RPU OBUs are copied picture by picture from the donor
])
def test_rebuild_blockers_refuses_dolby_vision_a_rebuilt_stretch_cannot_carry(tmp_path, monkeypatch, codec, profile, compat, why):
    p = str(tmp_path / "dv.mkv")
    make_mkv(p, tracks_body=_dv_track(1, codec, profile, compat) + _track(2, 2, "A_OPUS", ch=2))
    monkeypatch.setattr(st, "_mkv_gpu_blocker", lambda vt: None)
    monkeypatch.setattr(st, "av1_blockers", lambda m, vt: None)
    got = st.rebuild_blockers(p)
    assert (got is None) if why is None else got.startswith(why)


def test_profile_8_with_compatibility_id_0_goes_with_a_pq_bt2020_base(tmp_path, monkeypatch):
    colour = st.element(0x55B0, st.element(0x55BA, st.uint(16)) + st.element(0x55BB, st.uint(9)))
    monkeypatch.setattr(st, "_mkv_gpu_blocker", lambda vt: None)
    for profile, extra, why in ((8, colour, None), (8, b"", "Dolby Vision profile 8 only"), (5, colour, None)):
        p = str(tmp_path / ("dv%d%d.mkv" % (profile, len(extra))))
        make_mkv(p, tracks_body=_dv_track(1, "V_MPEGH/ISO/HEVC", profile, 0, colour=extra) + _track(2, 2, "A_OPUS", ch=2))
        got = st.rebuild_blockers(p)
        assert (got is None) if why is None else got.startswith(why)


def test_the_vui_colour_description_is_read():
    # vui_present, aspect_ratio (Extended_SAR), overscan, video_signal_type (format, range, colour description 9 / 16 / 9)
    bits = "1" "1" + format(255, "08b") + "0" * 32 + "1" "1" "1" "0000" "1" + format(9, "08b") + format(16, "08b") + format(9, "08b")
    assert st._vui_colour(st.Bits(int(bits + "0" * (-len(bits) % 8), 2).to_bytes((len(bits) + 7) // 8, "big"))) == (9, 16)
    assert st._vui_colour(st.Bits(b"\x00")) is None
    assert st.base_colour({"colour": (1, 1)}) == (1, 1)


def test_the_other_carriers_still_refuse_profile_5():
    assert st.dv_blocker("V_MPEGH/ISO/HEVC", (5, 0)).startswith("Dolby Vision profile 5 only")  # mp4stitch's call
    assert st.dv_blocker("V_MPEGH/ISO/HEVC", (5, 0), carry=True) is None
    assert st.dv_blocker("V_AV1", (5, 0), carry=True).startswith("Dolby Vision profile 5 only")
    assert st.dv_blocker("V_AV1", (10, 1)).startswith("Dolby Vision in AV1")  # mp4stitch's call: no carrying there
    assert st.dv_blocker("V_AV1", (10, 1), carry=True) is None


def _p5(profile=5, compat=0):
    return {"side_data_list": [{"dv_profile": profile, "dv_bl_signal_compatibility_id": compat}]}


@pytest.mark.parametrize("rv,why", [
    (dict(_p5(), width=3840, height=2160, pix_fmt="yuv420p10le"), None),
    (dict(_p5(8, 1), width=3840, height=2160, pix_fmt="yuv420p10le"), "without profile 5 RPUs"),
    (dict(_p5(8, 0), width=3840, height=2160, pix_fmt="yuv420p10le"), "without profile 5 RPUs"),
    ({"width": 3840, "height": 2160, "pix_fmt": "yuv420p10le", "color_transfer": "smpte2084"}, "without profile 5 RPUs"),
    (dict(_p5(), width=1920, height=1080, pix_fmt="yuv420p10le"), "not our size"),
    (dict(_p5(), width=3840, height=2160, pix_fmt="yuv420p"), "not our size"),
])
def test_a_profile_5_original_takes_a_profile_5_donor_of_its_size_only(rv, why):
    ovs = dict(_p5(), pix_fmt="yuv420p10le")
    if why:
        with pytest.raises(st.Refuse, match=why):
            st.donor_fit("o.mkv", "r.mkv", 100.0, 0.0, (3840, 2160), ovs, rv, {})
    else:
        assert st.donor_fit("o.mkv", "r.mkv", 100.0, 0.0, (3840, 2160), ovs, rv, {}) == {}


def test_a_profile_5_donor_for_an_hdr10_original_is_still_refused():
    rv = dict(_p5(), width=3840, height=2160, pix_fmt="yuv420p10le")
    with pytest.raises(st.Refuse, match="Dolby Vision profile 5 only"):
        st.donor_fit("o.mkv", "r.mkv", 100.0, 0.0, (3840, 2160), {"color_transfer": "smpte2084", "pix_fmt": "yuv420p10le"}, rv, {})


RPU = bytes([62 << 1, 1]) + b"\x19rpu-bytes\x00\x01"       # NAL 62, as dovi_tool writes it
HDRP = bytes([39 << 1, 1, 4, 11]) + st.HDR10P + b"dyn"     # prefix SEI, T.35 payload of HDR10+
SLICE = bytes([1 << 1, 1]) + b"slice"


def test_hdr10plus_sei_is_told_from_other_sei():
    other = bytes([39 << 1, 1, 5, 11]) + st.HDR10P + b"dyn"   # user_data_unregistered
    mdcv = bytes([39 << 1, 1, 137, 24]) + bytes(24)
    assert st._is_hdr10plus_sei(HDRP) and not st._is_hdr10plus_sei(other) and not st._is_hdr10plus_sei(mdcv)


def test_own_meta_takes_the_last_rpu_and_sei_before_the_gap(tmp_path):
    au = lambda *n: st.length_prefixed(list(n), 4)  # noqa: E731
    p = str(tmp_path / "m.mkv")
    seg0, rel = make_mkv(p, tracks_body=_dv_track(1, "V_MPEGH/ISO/HEVC", 8, 1) + _track(2, 2, "A_EAC3", ch=6),
                         vdata=au(HDRP, SLICE, RPU))
    m = st.MkvLayout(p)
    try:
        assert st.own_meta(m, m.vcues(), 1, seg0 + rel[2], 4) == [HDRP, RPU]
        assert st.own_meta(m, m.vcues(), 1, seg0 + rel[0], 4) == [HDRP, RPU]   # nothing before the first cluster: the file's first
    finally:
        m.f.close()


def test_own_note_is_the_encoders_text_note_of_the_last_key_frame_before_the_gap(tmp_path):
    au = lambda *n: st.length_prefixed(list(n), 4)  # noqa: E731
    text = bytes(range(16)) + b"x265 (build 199)"
    note = bytes([39 << 1, 1, 5, len(text)]) + text + b"\x80"
    mdcv = bytes([39 << 1, 1, 137, 24]) + bytes([1] * 24) + b"\x80"
    for name, nals, want in (("a.mkv", (mdcv, note, SLICE), au(note)), ("b.mkv", (mdcv, SLICE), b"")):
        p = str(tmp_path / name)
        seg0, rel = make_mkv(p, tracks_body=_dv_track(1, "V_MPEGH/ISO/HEVC", 8, 1) + _track(2, 2, "A_EAC3", ch=6), vdata=au(*nals))
        m = st.MkvLayout(p)
        try:
            assert st.own_note(m, m.vcues(), 1, seg0 + rel[2], 4) == want
            assert st.own_note(m, m.vcues(), 1, 0, 4) == b""  # nothing before the gap to read
        finally:
            m.f.close()


def test_every_rebuilt_picture_gets_the_rpu_last_and_the_sei_before_its_slices():
    au = st.length_prefixed([bytes([32 << 1, 1]) + b"vps", SLICE, bytes([1 << 1, 1]) + b"more"], 4)
    out = st.add_meta(au, 4, [HDRP, RPU])
    assert list(st.split_nals(out, 4)) == [bytes([32 << 1, 1]) + b"vps", HDRP, SLICE, bytes([1 << 1, 1]) + b"more", RPU]
    assert st.add_meta(au, 4, [RPU]) == au + st.length_prefixed([RPU], 4)   # a file with no HDR10+: only the RPU
    assert st.add_meta(st.length_prefixed([SLICE], 4), 4, [HDRP]) == st.length_prefixed([HDRP, SLICE], 4)


def test_vpackets_carries_the_metadata_into_every_access_unit_and_not_into_the_sets(monkeypatch):
    from types import SimpleNamespace
    hvcc = bytes(21) + bytes([3, 0])  # no parameter sets: nal length 4
    pk = [(1, 0.0, True, st.length_prefixed([SLICE], 4), None), (1, 0.04, False, st.length_prefixed([SLICE], 4), None)]
    m2 = SimpleNamespace(tracks={1: {"private": hvcc}}, vtrack=1)
    monkeypatch.setattr(st, "read_stream", lambda path: (m2, pk))
    S = SimpleNamespace(vt={"codec": "V_MPEGH/ISO/HEVC"}, nal_len=4, keep_ps=b"", pid=None, meta=[HDRP, RPU])
    out = st.vpackets(S, "x", [0, 40])
    assert [list(st.split_nals(d, 4)) for _t, _k, d in out] == [[HDRP, SLICE, RPU]] * 2
    S.meta = []
    assert [list(st.split_nals(d, 4)) for _t, _k, d in st.vpackets(S, "x", [0, 40])] == [[SLICE]] * 2


def test_donor_rpus_are_matched_by_display_time_with_the_donors_offset(tmp_path):
    au = lambda *n: st.length_prefixed(list(n), 4)  # noqa: E731
    p = str(tmp_path / "d.mkv")
    make_mkv(p, tracks_body=_dv_track(1, "V_MPEGH/ISO/HEVC", 5, 0) + _track(2, 2, "A_EAC3", ch=6), vdata=au(SLICE, RPU))
    m = st.MkvLayout(p)
    try:
        # the donor's pictures sit at 0, 2, 4, 6 s; ours at donor time minus 0.5 s
        got = st.donor_rpus(m, {1500: 2.0, 3500: 4.0})
        assert got == {1500: RPU, 3500: RPU}
        with pytest.raises(st.Refuse, match="no Dolby Vision RPU for 1 of 2"):
            st.donor_rpus(m, {1: 2.0, 2: 3.0})   # no picture at 3 s
    finally:
        m.f.close()
    q = str(tmp_path / "n.mkv")
    make_mkv(q, tracks_body=_dv_track(1, "V_MPEGH/ISO/HEVC", 5, 0) + _track(2, 2, "A_EAC3", ch=6), vdata=au(SLICE))
    m = st.MkvLayout(q)
    try:
        with pytest.raises(st.Refuse, match="no Dolby Vision RPU for 1 of 1"):
            st.donor_rpus(m, {1: 2.0})
    finally:
        m.f.close()
    with pytest.raises(st.Refuse, match="cannot be read"):
        st.donor_rpus(None, {1: 2.0})


def test_donor_rpus_of_a_matroska_donor_are_in_ffmpegs_seek_space(tmp_path, monkeypatch):
    p = str(tmp_path / "d.mkv")
    make_mkv(p, tracks_body=_dv_track(1, "V_MPEGH/ISO/HEVC", 5, 0) + _track(2, 2, "A_EAC3", ch=6),
             vdata=st.length_prefixed([SLICE, RPU], 4))
    monkeypatch.setattr(st, "ffprobe_json", lambda path, *a: {"format": {"start_time": "100.0"}})  # a -copyts window
    m = st.MkvLayout(p)
    try:
        # ffmpeg -ss counts from start_time: the donor's pictures at 2 s and 4 s are at -98 s and -96 s there
        assert st.donor_rpus(m, {1500: -98.0, 3500: -96.0}) == {1500: RPU, 3500: RPU}
    finally:
        m.f.close()


def test_vpackets_puts_each_pictures_own_rpu_last_in_its_access_unit(monkeypatch):
    from types import SimpleNamespace
    hvcc = bytes(21) + bytes([3, 0])
    r = lambda i: bytes([62 << 1, 1]) + b"rpu%d" % i  # noqa: E731
    # our encode's decode order is I P B (pts 0, 80, 40 ms); the target slots are 0, 40, 80 in display order
    pk = [(1, 0.0, True, st.length_prefixed([SLICE], 4), None), (1, 0.08, False, st.length_prefixed([SLICE], 4), None),
          (1, 0.04, False, st.length_prefixed([SLICE], 4), None)]
    m2 = SimpleNamespace(tracks={1: {"private": hvcc}}, vtrack=1)
    monkeypatch.setattr(st, "read_stream", lambda path: (m2, pk))
    S = SimpleNamespace(vt={"codec": "V_MPEGH/ISO/HEVC"}, nal_len=4, keep_ps=b"", pid=None, meta=[],
                        rpus={0: [r(0)], 40: [r(1)], 80: [r(2)]})
    out = st.vpackets(S, "x", [0, 40, 80])
    assert [(t, list(st.split_nals(d, 4))) for t, _k, d in out] == [(0, [SLICE, r(0)]), (80, [SLICE, r(2)]), (40, [SLICE, r(1)])]


def test_the_missing_notes_go_when_the_metadata_is_carried():
    hdr = dict(master=None, cll=None, dv=True, hdr10plus=True)
    lost = " ".join(st.loses_text(1, {}, None, None, hdr))
    assert "Dolby Vision RPU missing" in lost and "HDR10+ dynamic metadata missing" in lost
    assert not any("missing" in x for x in st.loses_text(1, {}, None, None, dict(hdr, dv=False, hdr10plus=False)))


def test_the_metadata_a_frame_carries_is_taken_off_the_room_for_its_picture():
    ivs = [dict(pos=0, end_pos=100000, t=0, end_t=1000)]
    plain = st.room_bytes(ivs, 0, [], [0], 24, 100, None)[1]
    assert st.room_bytes(ivs, 0, [], [0], 24, 100, None, 300)[1] == plain - 24 * 300


def test_a_qsv_encode_keeps_room_for_one_picture():
    # lab 2362: -bufsize 20155 gave hevc_qsv a 2.5 KB output buffer, and a key frame bigger than it came out empty
    v = dict(enc="hevc_qsv", pix_fmt="yuv420p10le", fps=24, w=1920, h=1080, hdr={})
    c = st.video_cmd(v, "in.mkv", 0, 31.0, 17132, 20155, 20155, [], "out.mkv")
    assert c[c.index("-bufsize") + 1] == str(1920 * 1080) and c[c.index("-b:v") + 1] == "17132"
    c = st.video_cmd(dict(v, fit=(1280, 720)), "in.mkv", 0, 31.0, 17132, 20155, 20155, [], "out.mkv")
    assert c[c.index("-bufsize") + 1] == str(1280 * 720)
    c = st.video_cmd(v, "in.mkv", 0, 1.0, 8e6, 16e6, 16e6, [], "out.mkv")  # a normal rate keeps its own buffer
    assert c[c.index("-bufsize") + 1] == "16000000"
    c = st.video_cmd(dict(v, enc="libx265", hdr={"master": None, "cll": None}), "in.mkv", 0, 31.0, 17132, 20155, 20155, [], "out.mkv")
    assert c[c.index("-bufsize") + 1] == "20155"


def test_a_qsv_encode_never_asks_for_a_rate_under_its_floor():
    # q17 replay: h264_qsv failed with "device failed (-17)" at -maxrate 1430 (a 3 s floor picture at 4000/3 b/s)
    v = dict(enc="h264_qsv", pix_fmt="yuv420p", fps=24, w=1920, h=1080, hdr={})
    c = st.video_cmd(v, "in.mkv", 0, 3.0, 1300, 1430, 650, [], "out.mkv")
    assert c[c.index("-b:v") + 1] == c[c.index("-maxrate") + 1] == str(st.QSV_MIN_BPS)
    c = st.video_cmd(v, "in.mkv", 0, 3.0, 21414, 23556, 10707, [], "out.mkv")  # a rate above it is left alone
    assert c[c.index("-b:v") + 1] == "21414" and c[c.index("-maxrate") + 1] == "23556"
    c = st.video_cmd(dict(v, enc="libx265", hdr={"master": None, "cll": None}), "in.mkv", 0, 3.0, 1300, 1430, 650, [], "out.mkv")
    assert c[c.index("-b:v") + 1] == "1300" and c[c.index("-maxrate") + 1] == "1430"


# ---------------------------------------------------------------- parameter sets carried in band

_VPS, _SPS, _PPS = bytes([32 << 1, 1, 1]), bytes([33 << 1, 1, 2]), bytes([34 << 1, 1, 3])
_IDR = bytes([19 << 1, 1]) + b"idr"
_EMPTY_HVCC = bytes(21) + bytes([0xFC | 3, 0])  # the 23 bytes Netflix writes: no arrays


def test_cp_with_sets_reads_back_through_parse_cp():
    hv = st.cp_with_sets("V_MPEGH/ISO/HEVC", _EMPTY_HVCC, [_VPS, _SPS, _PPS])
    assert st.parse_cp("V_MPEGH/ISO/HEVC", hv) == {"nal_len": 4, "nals": [_VPS, _SPS, _PPS]}
    s, p = bytes([0x67, 100, 0, 40]), bytes([0x68, 0xEE])
    av = st.cp_with_sets("V_MPEG4/ISO/AVC", bytes([1, 100, 0, 40, 0xFC | 3, 0xE0, 0]), [s, p])
    assert st.parse_cp("V_MPEG4/ISO/AVC", av) == {"nal_len": 4, "nals": [s, p]}


def test_an_mkv_with_parameter_sets_only_in_band_gets_them_from_its_first_keyframe(tmp_path):
    au = st.length_prefixed([_VPS, _SPS, _PPS, _IDR], 4)
    p = str(tmp_path / "nf.mkv")
    make_mkv(p, tracks_body=_track(1, 1, "V_MPEGH/ISO/HEVC", w=1920, h=800, dd=41708333, cp=_EMPTY_HVCC)
             + _track(2, 2, "A_EAC3", ch=6), vdata=au)
    m = st.MkvLayout(p)
    try:
        vt = m.tracks[1]
        assert st.parse_cp(vt["codec"], vt["private"])["nals"] == [_VPS, _SPS, _PPS] and vt["ps_inband"]
        assert m.first_key(m.vcues()[2][1]) == au  # the keyframe before the third cluster
        # the keyframe before the stretch has other sets: the rebuild takes those; the one that ends it must agree
        sps2 = bytes([33 << 1, 1, 9])
        key2 = st.length_prefixed([_VPS, sps2, _PPS, _IDR], 4)
        m.first_key = lambda before=None, track=None: key2
        assert st.parse_cp(vt["codec"], st.stretch_ps(m, vt, 1, key2)["private"])["nals"] == [_VPS, sps2, _PPS]
        with pytest.raises(st.OrigRefuse, match="parameter sets change"):
            st.stretch_ps(m, vt, 1, au)
        # the same sets in another order, or only some of them again, change nothing: no refusal
        for sets in ([_PPS, sps2, _VPS], [_PPS], []):
            got = st.stretch_ps(m, vt, 1, st.length_prefixed(sets + [_IDR], 4))
            assert st.parse_cp(vt["codec"], got["private"])["nals"] == [_VPS, sps2, _PPS]
        with pytest.raises(st.OrigRefuse, match="parameter sets change"):  # one of them with other bytes still does
            st.stretch_ps(m, vt, 1, st.length_prefixed([_SPS, _IDR], 4))
    finally:
        m.f.close()


def test_an_mkv_whose_codec_private_has_its_sets_is_left_alone(tmp_path):
    cp = st.cp_with_sets("V_MPEGH/ISO/HEVC", _EMPTY_HVCC, [_VPS, _SPS, _PPS])
    p = str(tmp_path / "ok.mkv")
    make_mkv(p, tracks_body=_track(1, 1, "V_MPEGH/ISO/HEVC", w=1920, h=800, cp=cp), vdata=st.length_prefixed([_IDR], 4))
    m = st.MkvLayout(p)
    try:
        assert m.tracks[1]["private"] == cp and "ps_inband" not in m.tracks[1]
    finally:
        m.f.close()


# ---------------------------------------------------------------- per-picture metadata from a donor (profile 8, HDR10+)
_RPU = lambda i: bytes([62 << 1, 1, 0x19, i])  # noqa: E731
_HP = lambda i: bytes([39 << 1, 1, 4, 0x20, 0xB5, 0x00, 0x3C, 0x00, 0x01, i])  # noqa: E731


def _donor(rpu=True, hp=True, skip=None, n=12):
    """a donor MkvLayout stand-in: n pictures 0.04 s apart, each with a slice, its own RPU and HDR10+ SEI"""
    blocks = []
    for i in range(n):
        nals = [bytes([1 << 1, 1, i])]
        nals += [_HP(i)] if hp and i != skip else []
        nals += [_RPU(i)] if rpu and i != skip else []
        blocks.append((1, i * 0.04, True, st.length_prefixed(nals, 4), 0))
    cp = bytes(21) + b"\x03\x00" + b"\x00"
    return SimpleNamespace(tracks={1: {"codec": "V_MPEGH/ISO/HEVC", "private": cp}}, vtrack=1, scale=st.NS, end=999,
                           vcues=lambda: [(0, 0)], clusters=lambda a, b, strict=False: [(0, 0, 0, blocks)])


def _dv(profile, compat=1):
    return {"side_data_list": [{"dv_profile": profile, "dv_bl_signal_compatibility_id": compat}],
            "width": 3840, "height": 2160, "pix_fmt": "yuv420p10le"}


def _stretch(vt_dv=(8, 1), **v):
    return (dict(codec="V_MPEGH/ISO/HEVC", dv=vt_dv, w=3840, h=2160), dict(pix_fmt="yuv420p10le", **v),
            {k: k * 0.04 for k in range(1, 10)})


def test_a_profile_8_stretch_takes_the_donors_rpu_of_each_picture():
    vt, v, want = _stretch()
    last = _RPU(99)
    meta, per = st.donor_meta(vt, v, _dv(8), _donor(hp=False), want, [last])
    assert meta == [] and per == {k: [_RPU(k)] for k in want}


@pytest.mark.parametrize("rv,v,donor", [
    (_dv(5, 0), {}, {}),                                        # a profile 5 donor's RPU maps IPT, not our HDR10 base
    ({**_dv(8), "width": 1920, "height": 1080}, {}, {}),         # another size
    (_dv(8), {"pre_vf": "scale=1,tonemap"}, {}),                 # a filter on the donor's picture
    (_dv(8), {}, {"skip": 4}),                                   # one picture without an RPU
    ({**_dv(8), "side_data_list": []}, {}, {}),                  # not Dolby Vision at all
])
def test_a_profile_8_stretch_repeats_the_originals_rpu_when_the_donor_cannot_give_each(rv, v, donor):
    vt, v0, want = _stretch()
    meta, per = st.donor_meta(vt, {**v0, **v}, rv, _donor(hp=False, **donor), want, [_RPU(99)])
    assert meta == [_RPU(99)] and per is None


def test_an_hdr10plus_stretch_takes_the_donors_sei_of_each_picture_and_falls_back_without_one():
    vt, v, want = _stretch(vt_dv=None)
    meta, per = st.donor_meta(vt, v, _dv(8), _donor(rpu=False), want, [_HP(99)])
    assert meta == [] and per == {k: [_HP(k)] for k in want}
    meta, per = st.donor_meta(vt, v, _dv(8), _donor(rpu=False, skip=4), want, [_HP(99)])
    assert meta == [_HP(99)] and per is None
    meta, per = st.donor_meta(vt, v, {**_dv(8), "width": 1920}, _donor(rpu=False), want, [_HP(99)])
    assert meta == [_HP(99)] and per is None


def test_each_picture_gets_its_sei_before_the_slice_and_its_rpu_last():
    au = st.length_prefixed([bytes([1 << 1, 1, 7])], 4)
    out = st.add_meta(au, 4, [_HP(3), _RPU(3)])
    assert list(st.split_nals(out, 4)) == [_HP(3), bytes([1 << 1, 1, 7]), _RPU(3)]


# ---- A/53 closed captions carried from the donor's pictures
CCD = bytes([0xB5, 0x00, 0x31]) + b"GA94" + bytes([3, 0xC2, 0xFF, 0xFC, 0x80, 0x80, 0xFF, 0x00, 0x00, 0x03, 0x01])  # has 00 00 03: needs escaping


def test_a53_nal_round_trips_and_is_found_in_both_codecs():
    for hevc in (False, True):
        nal = st.a53_nal(CCD, hevc)
        assert st.sei_msgs(nal, hevc) == [(4, CCD)] and st.is_a53(st.sei_msgs(nal, hevc)[0])
        assert b"\0\0\0" not in nal and b"\0\0\1" not in nal and b"\0\0\2" not in nal
    assert st.a53_nal(CCD, False)[0] == 6 and st.a53_nal(CCD, True)[:2] == bytes([39 << 1, 1])
    assert not st.is_a53((4, bytes([0xB5, 0, 0x3C, 0, 1])))   # HDR10+ is another T.35 message


def test_add_meta_puts_h264_captions_before_the_first_slice_and_replaces_ours():
    sps, slc = bytes([0x67, 1, 2]), bytes([0x65, 9])
    own = st.a53_nal(b"\xb5\x00\x31GA94\x03old", False)
    au = st.length_prefixed([bytes([0x09, 0x10]), sps, own, slc], 4)
    new = st.a53_nal(CCD, False)
    out = st.add_meta(au, 4, [new], False, True)
    assert list(st.split_nals(out, 4)) == [bytes([0x09, 0x10]), sps, new, slc]
    assert list(st.split_nals(st.add_meta(au, 4, [new], False), 4)) == [bytes([0x09, 0x10]), sps, own, new, slc]
    hv = st.length_prefixed([bytes([32 << 1, 1]) + b"v", SLICE], 4)
    assert list(st.split_nals(st.add_meta(hv, 4, [st.a53_nal(CCD, True)], True, True), 4))[1:] == [st.a53_nal(CCD, True), SLICE]



def test_add_meta_drops_our_captions_from_an_sei_nal_that_also_holds_other_messages():
    # h264_qsv writes the decoder's captions into the same SEI NAL as its timing messages: they must go there too,
    # or a rebuilt picture carries every caption twice (doubled characters)
    timing, rp = (1, b"\x00\x00\x01\x02"), (6, b"\x84")
    for hevc, head in ((False, b"\x06"), (True, b"\x4e\x01")):
        mixed = st.sei_nal([timing, (4, b"\xb5\x00\x31GA94\x03\x59\x00ours"), rp], head)
        slc = bytes([1 << 1, 1, 7]) if hevc else bytes([0x65, 9])  # TRAIL_R / IDR slice
        new = st.a53_nal(CCD, hevc)
        out = list(st.split_nals(st.add_meta(st.length_prefixed([mixed, slc], 4), 4, [new], hevc, True), 4))
        assert out == [st.sei_nal([timing, rp], head), new, slc]
        assert st.sei_msgs(out[0], hevc) == [timing, rp]
        assert sum(st.is_a53(m) for x in out for m in st.sei_msgs(x, hevc)) == 1
    assert st.drop_a53(st.a53_nal(CCD, False), False) is None
    assert st.drop_a53(bytes([0x65, 9]), False) == bytes([0x65, 9])

def test_donor_cc_takes_the_captions_of_the_picture_at_each_time_and_none_where_it_has_none(tmp_path):
    au = lambda *n: st.length_prefixed(list(n), 4)  # noqa: E731
    p = str(tmp_path / "c.mkv")
    make_mkv(p, tracks_body=_dv_track(1, "V_MPEGH/ISO/HEVC", 5, 0) + _track(2, 2, "A_EAC3", ch=6),
             vdata=au(st.a53_nal(CCD, True), SLICE))
    m = st.MkvLayout(p)
    try:
        got = st.donor_cc(m, {1500: 2.0, 3500: 4.0}, False)   # an H.264 target from a HEVC donor
        assert got == {1500: [st.a53_nal(CCD, False)], 3500: [st.a53_nal(CCD, False)]}
        assert st.donor_cc(m, {1: 2.0, 2: 3.0}, False).keys() == {1}   # no picture at 3 s
    finally:
        m.f.close()
    assert st.donor_cc(None, {1: 2.0}, False) == {}


def test_a_further_video_tracks_packets_keep_their_stored_order_and_keyframe_flags():
    # decode order I P B: the B (time 40) is stored after the P (time 80); other tracks' packets go by time
    xv = [(2, 0, b"I", None, True, 0), (2, 80, b"P", None, False, 40), (2, 40, b"B", None, False, 80)]
    aux = xv + [(3, 60, b"a", None)]
    blob, blocks = st.interval_blob(0, 1, [(0, True, b"v0"), (80, False, b"v1")], aux, 4000)
    assert blob is not None and len(blob) == 4000
    assert [(x[3], x[4]) for x in st.block_index(blob, 0)] == [(2, 0), (1, 0), (2, 80), (3, 60), (2, 40), (1, 80)]
    assert st.room_bytes([dict(t=0, end_pos=4000, pos=0)], 0, aux, [0], 3, 0, None)[0] == len(
        st.cluster_bytes(0, [st.ax_block(0, z) for z in sorted(aux, key=st.ax_order)]))


def test_donor_rpus_read_the_named_donor_track(tmp_path):
    au = lambda *n: st.length_prefixed(list(n), 4)  # noqa: E731
    p = str(tmp_path / "d.mkv")
    make_mkv(p, tracks_body=_dv_track(1, "V_MPEGH/ISO/HEVC", 8, 1) + _dv_track(2, "V_MPEGH/ISO/HEVC", 8, 1), vdata=au(SLICE, RPU))
    m = st.MkvLayout(p)
    try:
        assert st.donor_rpus(m, {1: 2.0}, track=1) == {1: RPU}
        with pytest.raises(st.Refuse, match="no Dolby Vision RPU for 1 of 1"):   # track 2 holds b"a" blocks here
            st.donor_rpus(m, {1: 2.0}, track=2)
    finally:
        m.f.close()


def test_an_own_sps_qsv_stretch_reorders_no_deeper_than_the_original(monkeypatch):
    # gate 2576: hevc_qsv's own mini-GOP (reorder 3) under an original's reorder 2 made Plex show a frame twice
    v, pv, cmds = _share_env(monkeypatch, None)
    pv["nals"][1] = _hevc_sps_x265(h=1088, conf=(0, 0, 0, 4))  # an original nothing shares: own SPS
    v["enc"] = "hevc_qsv"
    monkeypatch.setattr(st, "_QSV_OWN_FIT", {})
    monkeypatch.setattr(st, "_QSV_LEVEL_OK", {})
    by_bf = {None: _hevc_sps_x265(dpb=(5, 3, 0)), "7": _hevc_sps_x265(dpb=(5, 3, 0)), "3": _hevc_sps_x265(dpb=(4, 2, 0)), "2": _hevc_sps_x265(dpb=(3, 1, 0)), "0": _hevc_sps_x265(dpb=(2, 0, 0))}
    last = []

    def run(cmd):
        cmds.append(cmd)
        last[:] = [cmd[cmd.index("-bf") + 1] if "-bf" in cmd else None]
    vps, pps = pv["nals"][0], pv["nals"][2]
    monkeypatch.setattr(st, "parse_cp", lambda codec, cp: {"nals": [vps, by_bf[last[0]], pps], "nal_len": 4})
    notes = []
    for orig, want in (((4, 2, 0), 3), ((6, 4, 0), 7), ((2, 0, 0), 0)):
        pv["nals"][1] = _hevc_sps_x265(h=1088, conf=(0, 0, 0, 4), dpb=orig)
        st.share_sps(v, {"codec": HEVC}, pv, {"vps": 1, "sps": 1, "pps": 15}, "repl", 10.0, lambda n: "/w/" + n,
                     notes, run=run, gpu=None)
        assert v.get("bf") == want and notes[-1].startswith("own SPS: ")
        a = st.video_cmd(v, "r", 0, 1, 1e6, 2e6, 2e6, [], "o.mkv")
        assert a[a.index("-preset") + 1] == st.QSV_OWN_PRESET
        assert a[a.index("-bf") + 1] == str(want)
        assert a[a.index("-level") + 1] == "40" and a[a.index("-tier") + 1] == "high"  # the original's 4.0
    n = len(cmds)
    st.share_sps(v, {"codec": HEVC}, pv, {"vps": 1, "sps": 1, "pps": 15}, "repl", 10.0, lambda n: "/w/" + n,
                 notes, run=run, gpu=None)
    assert len(cmds) == n and v["bf"] == 0  # the fit is kept per original shape: no second probe


def test_static_sei_holds_the_mastering_display_and_light_level_messages():
    hdr = dict(master="G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)", cll="1000,400")
    nal = st.static_sei(hdr)
    assert nal[:2] == b"\x4e\x01"
    assert st.sei_msgs(nal, True) == [
        (137, b"".join(x.to_bytes(2, "big") for x in (
            13250, 34500, 7500, 3000, 34000, 16000, 15635, 16450)) + (10000000).to_bytes(4, "big") + (1).to_bytes(4, "big")),
        (144, (1000).to_bytes(2, "big") + (400).to_bytes(2, "big"))]
    assert st.sei_msgs(st.static_sei(dict(master=None, cll="1,2")), True) == [(144, b"\0\1\0\2")]


def test_static_sei_escapes_zero_runs_and_is_none_without_metadata():
    nal = st.static_sei(dict(master=None, cll="0,3"))  # 00 00 00 03 needs an emulation prevention byte
    assert b"\0\0\3\0\3" in nal and st.sei_msgs(nal, True) == [(144, b"\0\0\0\3")]
    assert st.static_sei(dict(master=None, cll=None)) is None


def test_the_static_note_goes_when_the_rebuilt_pictures_carry_it():
    hdr = dict(master="G(1,2)B(3,4)R(5,6)WP(7,8)L(9,1)", cll="1,2", dv=False, hdr10plus=False)
    assert any("static" in x for x in st.loses_text(1, {}, None, {"enc": "hevc_qsv"}, hdr))
    assert not any("static" in x for x in st.loses_text(1, {}, None, {"enc": "hevc_qsv"}, dict(hdr, master=None, cll=None)))


def test_add_meta_replaces_the_encoders_mastering_display_with_the_originals():
    ours = st.static_sei(dict(master="G(1,2)B(3,4)R(5,6)WP(7,8)L(9,1)", cll="1,2"))
    enc_md = st.sei_nal([(137, bytes(24)), (5, b"x" * 16)], b"\x4e\x01")  # the encoder's, with another message
    enc_cll = st.sei_nal([(144, b"\x00\x09\x00\x09")], b"\x4e\x01")
    sl = b"\x26\x01\xaf"  # an IDR slice
    au = st.length_prefixed([enc_md, enc_cll, sl], 4)
    got = list(st.split_nals(st.add_meta(au, 4, [ours]), 4))
    assert got == [st.sei_nal([(5, b"x" * 16)], b"\x4e\x01"), ours, sl]


def test_add_meta_leaves_no_light_level_of_the_donors_when_the_original_has_only_a_mastering_display():
    ours = st.static_sei(dict(master="G(1,2)B(3,4)R(5,6)WP(7,8)L(9,1)", cll=None))
    enc = st.sei_nal([(137, bytes(24)), (144, b"\x00\x09\x00\x09")], b"\x4e\x01")
    sl = b"\x26\x01\xaf"
    assert list(st.split_nals(st.add_meta(st.length_prefixed([enc, sl], 4), 4, [ours]), 4)) == [ours, sl]


def test_a_profile_8_original_takes_an_hdr10_or_profile_7_donor_but_never_an_sdr_hlg_or_profile_5_one():
    ovs = dict(_dv(8), color_transfer="smpte2084", color_primaries="bt2020")
    ok = {"color_transfer": "smpte2084", "color_primaries": "bt2020", "width": 3840, "height": 2160, "pix_fmt": "yuv420p10le"}
    for rv in (ok, {**ok, **_dv(7, 6)}, {**ok, **_dv(8)}):  # HDR10 only, a disc remux, another profile 8
        assert st.donor_fit("o.mkv", "r.mkv", 100.0, 0.0, (3840, 2160), ovs, rv, {}) == {}
    for rv, why in (({**ok, "color_transfer": "bt709"}, "not HDR"), ({**ok, "color_transfer": "arib-std-b67"}, "another kind of HDR"),
                    ({**ok, **_dv(5, 0)}, "profile 5 only"), ({**ok, **_dv(8, 4), "color_transfer": "arib-std-b67"}, "another kind of HDR")):
        with pytest.raises(st.Refuse, match=why):
            st.donor_fit("o.mkv", "r.mkv", 100.0, 0.0, (3840, 2160), ovs, rv, {})


def test_a_profile_8_stretch_keeps_its_own_rpu_for_a_profile_7_or_hdr10_donor_and_each_picture_has_one():
    vt, v, want = _stretch()
    for rv in (_dv(7, 6), {**_dv(8), "side_data_list": []}):
        meta, per = st.donor_meta(vt, v, rv, _donor(hp=False), want, [_RPU(99)])
        assert meta == [_RPU(99)] and per is None  # the donor's profile 7 RPU maps an EL this picture has not
    au = st.length_prefixed([bytes([1 << 1, 1, 7])], 4)
    assert sum(st._is_rpu(x) for x in st.split_nals(st.add_meta(au, 4, meta), 4)) == 1


def test_donor_rpus_follow_display_time_when_the_donor_stores_pictures_in_decode_order():
    vt, v, want = _stretch()
    d = _donor(hp=False, n=0)
    order = [0, 3, 1, 2, 6, 4, 5, 9, 7, 8, 10]  # B pictures: block order is decode order, times are display times
    blocks = [(1, i * 0.04, True, st.length_prefixed([bytes([1 << 1, 1, i]), _RPU(i)], 4), 0) for i in order]
    d.clusters = lambda a, b, strict=False: [(0, 0, 0, blocks)]
    meta, per = st.donor_meta(vt, v, _dv(8), d, want, [_RPU(99)])
    assert per == {k: [_RPU(k)] for k in want}


@pytest.mark.parametrize("lat_plus1, want", [(5, 3), (1, 0)])
def test_qsv_own_fit_takes_b_pictures_when_their_wait_fits_the_originals_latency(monkeypatch, lat_plus1, want):
    # hevc_qsv's SPS says latency unbounded (0); -bf 3 waits 3 pictures: fits an x265 limit of 6, not one of 0
    of = {"reorder": 2 if lat_plus1 > 1 else 0, "dpb": 5, "latency_plus1": lat_plus1}
    wrote = {7: {"reorder": 3, "dpb": 5, "latency_plus1": 0}, 3: {"reorder": 2, "dpb": 4, "latency_plus1": 0}, 2: {"reorder": 1, "dpb": 3, "latency_plus1": 0},
             0: {"reorder": 0, "dpb": 2, "latency_plus1": 0}}
    monkeypatch.setattr(st, "probe_sps", lambda v, *a: (dict(wrote[v["bf"]]), None))
    monkeypatch.setattr(st, "_QSV_OWN_FIT", {})
    v = {"w": 1920, "h": 1080, "pix_fmt": "yuv420p"}
    st.qsv_own_fit(v, of, {}, "r", 0, "t", None)
    assert v["bf"] == want


def test_qsv_level_fit_pins_the_originals_level_only_when_the_encoder_writes_it(monkeypatch):
    # lab F6 3690: hevc_qsv chose main or high tier by each piece's maxrate, two SPSs in one stretch
    wrote, probes = {}, []
    monkeypatch.setattr(st, "probe_sps", lambda v, *a: (probes.append(v.get("qsv_level")) or dict(wrote), None))
    monkeypatch.setattr(st, "_QSV_LEVEL_OK", {})
    v = {"w": 3840, "h": 2160, "pix_fmt": "p010le"}

    def fit(li):
        return st.qsv_level_fit(v, {"level_idc": li}, {}, "r", 0, "t", None)
    wrote.update(failed=True, stop="busy")  # a failed probe: no pin, and not kept
    assert fit(153).startswith("level as the encoder sets it") and "qsv_level" not in v and st._QSV_LEVEL_OK == {}
    wrote.clear()
    wrote.update(level_idc=153, tier=1)
    assert fit(153) == "level 5.1, high tier" and v["qsv_level"] == 51 and probes == [51, 51]
    assert fit(153) == "level 5.1, high tier" and len(probes) == 2  # kept per shape: no second probe
    wrote.update(level_idc=150)  # the encoder wrote another level: left to the encoder
    assert fit(156).startswith("level as the encoder sets it") and "qsv_level" not in v
    assert fit(0).startswith("level as the encoder sets it") and len(probes) == 3  # no level to pin: no probe
    wrote.update(level_idc=93, tier=0)  # below level 4 there is no tier to ask for
    assert fit(93) == "level 3.1" and v["qsv_level"] == 31


def test_reorder_why_takes_a_known_wait_for_an_unbounded_latency():
    of = {"reorder": 2, "dpb": 5, "latency_plus1": 5}  # x265: may wait 6 pictures
    nf = {"reorder": 2, "dpb": 5, "latency_plus1": 0}  # hevc_qsv: no bound written
    assert st.reorder_why(of, nf) == ["our latency None is over the original's 6"]
    assert st.reorder_why(of, nf, lat=3) == []
    assert st.reorder_why(of, nf, lat=7) == ["our latency 7 is over the original's 6"]


def _spy_audio(monkeypatch):
    seen = []

    def fake(cmd, **kw):
        seen.append((cmd, kw, bool(getattr(st._audio_tl, "depth", 0))))
        return subprocess.CompletedProcess(cmd, 0, b"\x00\x00" * 4, b"")
    monkeypatch.setattr(st.subprocess, "run", fake)
    monkeypatch.setattr(st.shutil, "which", lambda n: "/usr/bin/ionice")
    return seen


def test_audio_ffmpeg_is_one_thread_audio_only_idle_io_and_alone(monkeypatch):
    seen = _spy_audio(monkeypatch)
    st.audio_run(["ffmpeg", "-i", "a.mkv", "-t", "20", "-map", "0:a:1", "-vn", "-f", "s16le", "-"], timeout=900)
    cmd, kw, held = seen[0]
    assert cmd[:3] == ["ionice", "-c", "3"] and held  # nothing else of ours runs an audio ffmpeg meanwhile
    i, m = cmd.index("-i"), cmd.index("-map")
    assert cmd[i - 4:i] == ["-threads", "1", "-filter_threads", "1"] and cmd[m - 2:m] == ["-threads", "1"]
    assert "-vn" in cmd and cmd[m + 1] == "0:a:1"
    assert kw["timeout"] == 900 and callable(kw["preexec_fn"])


def test_a_measuring_read_is_one_thread_niced_best_effort_io_and_unlocked_but_capped(monkeypatch):
    seen = _spy_audio(monkeypatch)
    st.envelope("a.mkv", 5, 20, 1)
    cmd, kw, held = seen[0]
    assert cmd[:5] == ["ionice", "-c", "2", "-n", "7"] and not held
    assert "-threads" in cmd and "-filter_threads" in cmd and "-vn" in cmd
    assert kw["timeout"] == st.AUDIO_TIMEOUT_S[0] + st.AUDIO_TIMEOUT_S[1] * 20
    calls = []
    monkeypatch.setattr(st.os, "nice", lambda n: calls.append(("nice", n)))
    monkeypatch.setattr(st.resource, "setrlimit", lambda r, v: calls.append(r))
    monkeypatch.setattr(st.os, "sched_setaffinity", lambda p, c: calls.append("cpu"), raising=False)
    kw["preexec_fn"]()
    assert calls == [("nice", 19), st.resource.RLIMIT_AS]  # no core pin


def test_the_aac_measuring_decode_is_unlocked_with_best_effort_io(monkeypatch, tmp_path):
    seen = _spy_audio(monkeypatch)
    monkeypatch.setattr(st, "aac_mkv", lambda *a: None)
    st.aac_pcm(None, [(0.0, b"x")], str(tmp_path))
    cmd, kw, held = seen[0]
    assert cmd[:5] == ["ionice", "-c", "2", "-n", "7"] and not held and kw["timeout"] == st.AUDIO_TIMEOUT_S[0] + 30


def test_audio_child_is_niced_and_memory_capped(monkeypatch):
    calls = []
    monkeypatch.setattr(st.os, "nice", lambda n: calls.append(("nice", n)))
    monkeypatch.setattr(st.resource, "setrlimit", lambda r, v: calls.append((r, v)))
    monkeypatch.setattr(st.os, "sched_getaffinity", lambda p: {0, 3, 5}, raising=False)
    monkeypatch.setattr(st.os, "sched_setaffinity", lambda p, c: calls.append(("cpu", c)), raising=False)
    st._audio_limits()
    assert calls == [("nice", 19), ("cpu", {5}), (st.resource.RLIMIT_AS, (st.AUDIO_MEM_B, st.AUDIO_MEM_B))]


def test_audio_run_refuses_a_command_that_could_decode_video(monkeypatch):
    seen = _spy_audio(monkeypatch)
    with pytest.raises(AssertionError):
        st.audio_run(["ffmpeg", "-i", "a.mkv", "-c:v", "libx265", "-map", "0:v:0"])
    assert not seen


def _refill(rooms, lands, passes=3, fits=lambda i, pk: True):
    """refill over len(rooms) intervals whose first encode took `lands` bytes; an encode at rate r lands at r / 100 bytes
    (the packets are one blob of that size); returns (intervals filled, rates asked, vpk, rate)"""
    vpk = {i: [(0, 1, b"x" * n)] for i, n in enumerate(lands)}
    rate, asked = {i: 100 for i in range(len(rooms))}, []

    def run(a, b, bps, maxr):
        asked.append((a, b, bps))
        return {i: [(0, 1, b"x" * int(bps * lands[i] / 100.0))] for i in range(a, b)}
    got = st.refill(0, len(rooms), 100.0, 110.0, rooms, vpk, rate, run, fits, passes)
    return got, asked, vpk, rate


def _size(vpk, i):
    return sum(len(d) for _t, _k, d in vpk[i])


def test_refill_goes_on_until_the_interval_is_full_enough():
    # lands at 20% of its room: x2.5 gives 50%, then x1.94 (0.97 / 0.5) reaches 97%
    got, asked, vpk, _rate = _refill([1000], [200], passes=st.FILL_PASSES)
    assert got == {0} and len(asked) == 2
    assert [x[2] for x in asked] == [pytest.approx(250), pytest.approx(485)]
    assert _size(vpk, 0) >= st.FILL_MIN * 1000
    # one round is not enough for it
    _got1, asked1, vpk1, _ = _refill([1000], [200], passes=1)
    assert len(asked1) == 1 and _size(vpk1, 0) == 500


def test_refill_asks_an_overflowed_interval_halfway_back():
    # lands at 40%, room fits up to 900 bytes: 0.97 / 0.4 = x2.425 overflows, so the next ask is halfway between scale 1
    # and 2.425 (x1.7125, fits), the one after halfway between 1.7125 and the overflowed 2.425
    got, asked, vpk, _rate = _refill([1000], [400], fits=lambda i, pk: sum(len(d) for _t, _k, d in pk) <= 900)
    assert asked[0][2] == pytest.approx(242.5)
    assert asked[1][2] == pytest.approx(171.25)
    assert asked[2][2] == pytest.approx((171.25 + 242.5) / 2)
    assert got == {0} and _size(vpk, 0) <= 900


def test_refill_does_not_ask_again_an_interval_whose_richer_encode_did_not_grow():
    asked_for = []

    vpk = {0: [(0, 1, b"x" * 200)]}
    rate = {0: 100}

    def run(a, b, bps, maxr):
        asked_for.append(bps)
        return {i: [(0, 1, b"x" * 200)] for i in range(a, b)}  # the same bytes however rich the ask
    got = st.refill(0, 1, 100.0, 110.0, [1000], vpk, rate, run, lambda i, pk: True)
    assert got == set() and len(asked_for) == 1


def test_refill_leaves_a_full_enough_interval_alone():
    got, asked, _vpk, _rate = _refill([1000], [950])
    assert got == set() and asked == []


def test_refill_shares_one_encode_between_asks_within_20_percent():
    # fills 0.50 / 0.55 / 0.20: asks of x1.94 and x1.76 share one encode at the lower scale, the x2.5 one asks alone
    got, asked, _vpk, _rate = _refill([1000] * 3, [500, 550, 200])
    first = [x for x in asked if x[0] == 0][0]
    assert first[:2] == (0, 2) and first[2] == pytest.approx(100 * 0.97 / 0.55)  # the lower of x1.94 and x1.76
    assert any(x[:2] == (2, 3) and x[2] == pytest.approx(250) for x in asked)
    assert got == {0, 1, 2}


def test_refill_makes_no_more_asking_rounds_than_passes():
    # an interval that never grows enough (an overflow every time) is asked once per round, passes rounds at most
    for n in (1, 2, 5):
        _got, asked, _vpk, _rate = _refill([1000], [100], passes=n, fits=lambda i, pk: False)
        assert len(asked) <= n


# ---- one set of parameter sets for a whole stretch, whichever encode wrote a key frame (own_sets, drop_hrd, own_nals)

def _hevc_vui(rate, hrd=True):
    """a VUI with timing and (hrd) an NAL HRD of one CPB at bit rate `rate`"""
    h = "100" + "00010001" + "10101" * 3 + "1" + _ue(0) + _ue(0) + _ue(rate) + _ue(2 * rate) + "1"
    return "1" + "0000" + "000" + "0" + "1" + "10" * 32 + "0" + ("1" + h if hrd else "0") + "0"


def _avc_hrd_sps(rate, prof=66, hrd=True):
    h = "1" + _ue(0) + "00010001" + _ue(rate) + _ue(rate) + "1" + "10" * 10 + "00" if hrd else "00"
    b = _ue(0) + _ue(0) + _ue(0) + _ue(0) + _ue(1) + "0" + _ue(1) + _ue(1) + "11" + "0" + "1" + "0" * 5 + h + "0" + "0"
    return bytes([0x67, prof, 0, 30]) + _bits(b)


_VPS = bytes([32 << 1, 1]) + _bits((0, 4), "11" * 10)
_PPS = bytes([34 << 1, 1]) + _bits(_ue(0), _ue(0), "0101")
_IDR = bytes([19 << 1, 1]) + _bits("1", "0", _ue(0), "110011" * 9)
_TRAIL = bytes([1 << 1, 1]) + _bits("1", _ue(0), "0110" * 8)
_USER = st.sei_nal([(5, b"x264 - core 164")], bytes([39 << 1, 1]))
_BP, _PT = st.sei_nal([(0, b"bp")], bytes([39 << 1, 1])), st.sei_nal([(1, b"pt")], bytes([39 << 1, 1]))


def _run_encodes(monkeypatch, codec, encodes, S):
    """vpackets of each encode (sets, [access units]) in turn: the lists of NALs of its packets"""
    from types import SimpleNamespace
    base = bytes(21) + bytes([3, 0]) if codec == HEVC else bytes([1, 100, 0, 40, 0xFF])
    out = []
    for sets, aus in encodes:
        pk = [(1, 0.04 * i, i == 0, st.length_prefixed(au, 4), None) for i, au in enumerate(aus)]
        m2 = SimpleNamespace(tracks={1: {"private": st.cp_with_sets(codec, base, sets)}}, vtrack=1)
        monkeypatch.setattr(st, "read_stream", lambda path, m2=m2, pk=pk: (m2, pk))
        out.append([list(st.split_nals(d, 4)) for _t, _k, d in st.vpackets(S, "x", [40 * i for i in range(len(aus))])])
    return out


def _hevc_enc(rate, **kw):
    sps = _hevc_sps_x265(vui=_hevc_vui(rate), **kw)
    return [_VPS, sps, _PPS], [[_VPS, sps, _PPS, _BP, _PT, _USER, _IDR], [_PT, _TRAIL]]


def _hevc_S(**kw):
    from types import SimpleNamespace
    return SimpleNamespace(vt={"codec": HEVC}, nal_len=4, keep_ps=b"", pid={"vps": 1, "sps": 1, "pps": 15}, meta=[], **kw)


@pytest.mark.parametrize("hevc", [True, False])
def test_two_encodes_that_differ_only_in_their_hrd_give_the_same_sets_and_no_hrd_sei(monkeypatch, hevc):
    from types import SimpleNamespace
    if hevc:
        codec, S, enc = HEVC, _hevc_S(), [_hevc_enc(7_000_000), _hevc_enc(4_000_000)]
        n_sets, types = 3, lambda x: (x[0] >> 1) & 0x3F
    else:
        codec, n_sets, types = AVC, 2, lambda x: x[0] & 0x1F
        S = SimpleNamespace(vt={"codec": AVC}, nal_len=4, keep_ps=b"", pid={"sps": 1, "pps": 15}, meta=[])
        enc = []
        for rate in (7_000_000, 4_000_000):
            sets = [_avc_hrd_sps(rate), _avc_pps(0, 0)]
            bp, pt, user = (bytes([0x06, p, 2, 0, 0x80]) for p in (0, 1, 5))
            enc.append((sets, [sets + [bp, pt, user, _avc_slice(0, "1" * 9)], [pt, _avc_slice(0, "1" * 9, 0x41)]]))
    key, other = _run_encodes(monkeypatch, codec, enc, S)
    k0, k1 = key
    assert [x for x in k0[:n_sets]] == [x for x in other[0][:n_sets]]  # the same bytes at both encodes' key frames
    assert [types(x) for x in k0[:n_sets]] == ([32, 33, 34] if hevc else [7, 8])
    for au in k0[n_sets:] + other[0][n_sets:] + k1 + other[1]:  # nothing else is a set, or a buffering period / timing SEI
        assert types(au) not in ((32, 33, 34) if hevc else (7, 8))
        assert not [t for t, _p in st.sei_msgs(au, hevc) if t in (0, 1)]
    assert sum(1 for au in k0[n_sets:] if st.sei_msgs(au, hevc)) == 1  # the other SEI (payload 5) stays
    assert S.own_ps[0][1] is S.pid and len(S.own_ps) == 1  # the second encode took the first's sets
    assert all(st.drop_hrd(codec, x) == x for x in k0[:n_sets])  # normalised: dropping again changes nothing


def test_hevc_hrd_comes_out_of_the_vui_and_the_rest_of_it_stays():
    for kw in ({}, {"conf": (0, 0, 0, 8)}):
        got = st.drop_hrd(HEVC, _hevc_sps_x265(vui=_hevc_vui(123456), **kw))  # (the test's SPS has no emulation prevention bytes)
        assert st._unesc(got) == st._unesc(_hevc_sps_x265(vui=_hevc_vui(1, hrd=False), **kw))
    assert st.drop_hrd(AVC, _avc_hrd_sps(999)) == _avc_hrd_sps(1, hrd=False)
    for plain in (_hevc_sps_x265(), _hevc_sps_x265(vui=_hevc_vui(1, hrd=False)), _VPS, _PPS):  # nothing to drop: as it is
        assert st.drop_hrd(HEVC, plain) is plain
    for plain in (_avc_hrd_sps(1, hrd=False), _avc_pps(0, 0)):
        assert st.drop_hrd(AVC, plain) is plain


@pytest.mark.parametrize("hevc", [True, False])
def test_sets_that_differ_in_what_decoding_uses_never_share_an_id(monkeypatch, hevc):
    from types import SimpleNamespace
    if hevc:
        codec, S = HEVC, _hevc_S()
        enc = [([_VPS, _hevc_sps_x265(vui=_hevc_vui(r), poc=p), _PPS], None) for r, p in ((7, 4), (3, 4), (3, 6))]
        enc = [(sets, [sets + [_IDR]]) for sets, _ in enc]
    else:
        codec = AVC
        S = SimpleNamespace(vt={"codec": AVC}, nal_len=4, keep_ps=b"", pid={"sps": 1, "pps": 15}, meta=[])
        enc = [([_avc_hrd_sps(r, prof), _avc_pps(0, 0)], None) for r, prof in ((7, 66), (3, 66), (3, 77))]
        enc = [(sets, [sets + [_avc_slice(0, "1" * 9)]]) for sets, _ in enc]
    keys = [k[0] for k in _run_encodes(monkeypatch, codec, enc, S)]
    n = 3 if hevc else 2
    seen = {}
    for k in keys:  # every (kind, id) names one byte string in the whole stretch
        for x in k[:n]:
            seen.setdefault((st.nal_type(codec, x), tuple(sorted(set().union(*st.ps_ids(codec, [x]))))), set()).add(x)
    assert all(len(v) == 1 for v in seen.values())
    assert keys[0][:n] == keys[1][:n] and keys[2][:n] != keys[0][:n]  # a rate alone is no new set; a POC width or profile is
    assert len(S.own_ps) == 2 and S.own_ps[1][1] != S.pid


def test_a_stretch_with_no_parameter_set_id_left_takes_the_first_ids(monkeypatch, capsys):
    S = _hevc_S()
    S.keep_ps = st.length_prefixed([bytes([34 << 1, 1]) + _bits(_ue(i), _ue(0), "0101") for i in st.PPS_REWRITE_IDS], 4)
    sets = [_VPS, _hevc_sps_x265(vui=_hevc_vui(3), poc=6), _PPS]
    _run_encodes(monkeypatch, HEVC, [_hevc_enc(7), (sets, [sets + [_IDR]])], S)  # no ToolError: a rebuild must not fail
    assert len(S.own_ps) == 2 and S.own_ps[1][1] is S.pid  # the first's ids, not ids of its own
    assert "no parameter set id is left" in capsys.readouterr().err


def test_sets_with_no_hrd_pass_through_byte_for_byte(monkeypatch):
    S = _hevc_S()
    sps = _hevc_sps_x265(vui=_hevc_vui(1, hrd=False))
    sets = [_VPS, sps, _PPS]
    k0 = _run_encodes(monkeypatch, HEVC, [(sets, [sets + [_USER, _IDR]])], S)[0][0]
    want = list(st.split_nals(st.set_ids(HEVC, st.length_prefixed(sets, 4), 4, S.pid), 4))
    assert k0[:3] == want and k0[3] == _USER
    assert list(st.split_nals(st.set_ids(HEVC, st.length_prefixed([_IDR], 4), 4, S.pid), 4)) == k0[4:]
    assert S.own_ps[0][0] == sets  # nothing to normalise: the sets as the encoder wrote them


def test_an_in_band_set_that_differs_from_codec_private_beyond_the_hrd_refuses(monkeypatch):
    cp = [_VPS, _hevc_sps_x265(vui=_hevc_vui(7), poc=4), _PPS]
    inband = [_VPS, _hevc_sps_x265(vui=_hevc_vui(3), poc=6), _PPS]  # decoding would have used this one
    with pytest.raises(st.ToolError, match="in-band SPS differs"):
        _run_encodes(monkeypatch, HEVC, [(cp, [inband + [_IDR]])], _hevc_S())
    _run_encodes(monkeypatch, HEVC, [(cp, [[_VPS, _hevc_sps_x265(vui=_hevc_vui(3), poc=4), _PPS, _IDR]])], _hevc_S())  # HRD only: fine


def test_extra_video_takes_plain_chunks_not_the_live_ramp():
    # it encodes the whole stretch before the first piece exists: ramp pieces would only add encodes
    import inspect
    src = inspect.getsource(st.extra_video)
    assert "ramp" not in src.replace("# no ramp:", "") and "CHUNK_S)" in src


# ---- live refill: only the lead over the viewer is spent on rounds past deploy 71's one pass

def _live_refill(lands, walls, deadline, last=1.0, rooms=None):
    """refill with an injected clock; each encode advances it by the next of `walls`; returns the (a, b, bps) asked"""
    clock, asked = [0.0], []
    vpk = {i: [(0, 1, b"x" * n)] for i, n in enumerate(lands)}
    rate = {i: 100 for i in range(len(lands))}

    def run(a, b, bps, maxr):
        asked.append((a, b, round(bps, 2)))
        clock[0] += walls[len(asked) - 1] if len(asked) <= len(walls) else walls[-1]
        return {i: [(0, 1, b"x" * int(bps * lands[i] / 100.0))] for i in range(a, b)}
    st.refill(0, len(lands), 100.0, 110.0, rooms or [1000] * len(lands), vpk, rate, run, lambda i, pk: True,
              deadline=deadline, last=last, now=lambda: clock[0])
    return asked


def test_live_refill_past_deadline_runs_deploy_71s_one_pass_and_no_more():
    asked = _live_refill([900, 600], [3.0], deadline=-1.0)
    assert asked == [(1, 2, round(100 * min(1.8, 0.92 / 0.6), 2))]  # 0.9 is over LIVE0_MIN: not asked


def test_the_fill_round_a_viewer_waits_for_runs_its_two_halves_at_once():
    both, asked = threading.Barrier(2, timeout=10), []

    def run(a, b, bps, maxr):
        both.wait()  # breaks when one half waits for the other
        asked.append((a, b))
        return {i: [(0, 1, b"x" * 900)] for i in range(a, b)}
    vpk = {i: [(0, 1, b"x" * 500)] for i in range(4)}
    assert st.refill(0, 4, 100.0, 110.0, [1000] * 4, vpk, dict.fromkeys(range(4), 100), run, lambda i, pk: True, deadline=-1.0,
                     now=lambda: 0.0) == {0, 1, 2, 3}
    assert sorted(asked) == [(0, 2), (2, 4)] and all(len(p[0][2]) == 900 for p in vpk.values())


def test_live_refill_stops_at_the_first_group_past_the_deadline_and_runs_nothing_later():
    # round 0: groups 0, 2, 4 (3 s each on this clock, 9 s as two at a time: 6 s for one alone); round 1 asks five groups:
    # the first runs (9 + 6 <= 15) and takes 5 s, the second does not
    asked = _live_refill([700, 900, 700, 900, 700], [3.0, 3.0, 3.0, 5.0], deadline=15.0)
    assert len(asked) == 4 and asked[3][:2] == (0, 1)  # not the third group, not a round 2


def test_live_refill_scales_the_estimate_by_the_next_groups_intervals():
    # round 0: interval 0 alone takes 1 s; round 1: it takes 2 s again, then [1, 3) would take 2 * 2 s: 3 + 4 > 6
    asked = _live_refill([700, 900, 900], [1.0, 2.0], deadline=6.0)
    assert [x[:2] for x in asked] == [(0, 1), (0, 1)]


def test_refill_never_shares_an_encode_below_a_members_scale():
    # A: asked 2.16 (fill .45), lands .9; B: asked 1.62, lands .75; round 1 asks A 2.32 and B 2.09, within 20%
    # but B's 2.09 is below A's 2.16: they must not share an encode at 2.09
    land, asked = {0: 900, 1: 750}, []
    vpk = {0: [(0, 1, b"x" * 450)], 1: [(0, 1, b"x" * 600)]}

    def run(a, b, bps, maxr):
        asked.append((a, b))
        return {i: [(0, 1, b"x" * land[i])] for i in range(a, b)}
    st.refill(0, 2, 100.0, 110.0, [1000, 1000], vpk, {}, run, lambda i, pk: True, passes=2)
    assert asked[:2] == [(0, 1), (1, 2)] and (0, 2) not in asked


def test_live_refill_estimates_with_the_previous_groups_wall_not_the_base_encode():
    # base encode 1 s, round 0 encodes 1 s each, the first group of round 1 takes 6 s: the second would end at 8 + 1 <= 10
    # by the base's wall, but not by the last group's 6 s
    asked = _live_refill([700, 900, 700], [1.0, 1.0, 6.0], deadline=10.0)
    assert len(asked) == 3


def test_a_live_piece_starts_at_the_rate_the_piece_before_ended_at(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "LIVE_SIDE", 1)  # the encodes are counted one by one
    # piece 1 fills half its room, then 90% at 1.8 times the rate; piece 2 starts there and needs one encode
    late = {"refill_deadline": -1e9}  # past: round 0 only
    asked, per = _fill_chunk(tmp_path, monkeypatch, "hevc_qsv", lambda ne, k: 2000 if ne == 1 else 3600, extra=late, builds=2)
    assert asked == pytest.approx([asked[0], 1.8 * asked[0], 1.8 * asked[0]])
    assert [(x["retries"], x["rate"]) for x in per] == [(0, int(asked[2]))] * 3


def test_a_carried_rate_that_overflows_an_interval_is_lowered_for_the_next_piece(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "LIVE_SIDE", 1)  # the encodes are counted one by one
    # piece 2 (encode 3) is a quarter over its room at interval 1: that one is encoded alone again (4), piece 3 starts lower
    late = {"refill_deadline": -1e9}
    asked, per = _fill_chunk(tmp_path, monkeypatch, "hevc_qsv", lambda ne, k: 2000 if ne == 1 else (
        5000 if (ne, k) == (3, 1) else 3600), extra=late, builds=3)
    assert len(asked) == 5 and asked[3] < 0.85 * asked[2] and asked[4] == pytest.approx(1.8 * 0.92 / 1.25 * asked[0], rel=0.02)
    assert [x["retries"] for x in per] == [0, 0, 0]


@pytest.mark.parametrize("small,carried", [((1,), True), ((0, 1, 2), False)])
def test_intervals_with_no_room_for_a_picture_do_not_set_the_carried_rate(tmp_path, monkeypatch, small, carried):
    # one of them must not pull the rate down for the others; all of them say nothing about the next piece
    real = st.room_bytes
    monkeypatch.setattr(st, "room_bytes", lambda ivs, i, *a: (0, st.ROOM_MIN - 500) if i in small else real(ivs, i, *a))
    starts, fill = [], st.refill
    monkeypatch.setattr(st, "refill", lambda a, b, bps, *r, **k: (starts.append(bps), fill(a, b, bps, *r, **k))[1])
    _fill_chunk(tmp_path, monkeypatch, "hevc_qsv", lambda ne, k: 100 if k in small else 2000,
                extra={"refill_deadline": -1e9}, builds=2)
    assert len(starts) == 2 and (starts[1] > 1.5 * starts[0]) == carried and (starts[1] == starts[0]) != carried


def test_only_a_live_piece_starts_at_a_carried_rate(tmp_path, monkeypatch):
    first = _fill_chunk(tmp_path, monkeypatch, "hevc_qsv", lambda ne, k: 3900)[0]
    assert _fill_chunk(tmp_path, monkeypatch, "hevc_qsv", lambda ne, k: 3900, extra={"carry": 1.8}, builds=2)[0] == first * 2


def test_build_chunk_hands_refill_the_deadline_and_the_base_encode_wall(tmp_path, monkeypatch):
    seen = []
    ticks = iter(range(10, 1000, 4))
    monkeypatch.setattr(st.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(st, "refill", lambda *a, **k: seen.append(k) or set())
    _fill_chunk(tmp_path, monkeypatch, "hevc_qsv", lambda ne, k: 3900, extra={"refill_deadline": 123.0})
    assert seen == [{"deadline": 123.0, "last": 4}]
    seen.clear()
    _fill_chunk(tmp_path, monkeypatch, "hevc_qsv", lambda ne, k: 3900)
    assert seen[0]["deadline"] is None


def test_chunk_play_s_is_the_chunks_picture_seconds_and_zero_without_frame_counts():
    S = SimpleNamespace(chunks=[dict(i0=0, i1=2, k0=100, k1=820)], fps=Fraction(24))
    assert st.chunk_play_s(S, 0) == 30.0
    assert st.chunk_play_s(SimpleNamespace(chunks=[(0, 10)], fps=24), 0) == 0.0
    assert st.chunk_play_s(SimpleNamespace(chunks=[dict(i0=0, i1=2)]), 0) == 0.0


EIO = (b"[vist#0:0/hevc @ 0x1] [dec:hevc @ 0x2] Decoder thread finished with error code: -5 (Input/output error)\n"
       b"[vist#0:0/hevc @ 0x1] [dec:hevc @ 0x2] Terminating thread with return code -5 (Input/output error)\n"
       b"Conversion failed!\n")
CROP = (b"[Parsed_cropdetect_0 @ 0x1] x1:0 x2:1915 y1:0 y2:1079 w:1916 h:1080 x:0 y:0 pts:0 t:0.000000 limit:0.094000 "
        b"crop=1904:1072:6:4\n")


def _fake_ffmpeg(monkeypatch, rc, out, err):
    monkeypatch.setattr(st.subprocess, "run", lambda c, **k: subprocess.CompletedProcess(c, rc, out, err))


def test_active_area_uses_the_crop_lines_read_before_the_decoder_failed_past_the_window(monkeypatch):
    _fake_ffmpeg(monkeypatch, 183, b"", CROP * 10 + EIO)
    assert st.active_area("in.mkv", 0, 20, 1916, 1080) == (1904, 1072, 6, 4)
    _fake_ffmpeg(monkeypatch, 183, b"", EIO)
    with pytest.raises(st.ToolError, match="ffmpeg failed"):
        st.active_area("in.mkv", 0, 20, 1916, 1080)
    _fake_ffmpeg(monkeypatch, 0, b"", CROP)
    assert st.active_area("in.mkv", 0, 20, 1916, 1080) == (1904, 1072, 6, 4)
    _fake_ffmpeg(monkeypatch, 0, b"", b"")
    assert st.active_area("in.mkv", 0, 20, 1916, 1080) is None  # nothing read: more frames may still show an area


def test_grey_frames_keeps_the_whole_frames_in_the_window_when_the_decoder_fails_past_it(monkeypatch):
    n = st.GREY_W * st.GREY_H
    info = b"".join(b"[Parsed_showinfo_0 @ 0x1] n:%d pts:%d pts_time:%d.5\n" % (i, i, i) for i in range(3))
    _fake_ffmpeg(monkeypatch, 183, b"a" * n + b"b" * n + b"c" * (n - 1), info + EIO)  # the last frame is cut short
    assert st.grey_frames("in.mkv", 0, 5) == [(0.5, b"a" * n), (1.5, b"b" * n)]
    _fake_ffmpeg(monkeypatch, 183, b"", EIO)
    with pytest.raises(st.ToolError, match="ffmpeg failed"):
        st.grey_frames("in.mkv", 0, 5)
    _fake_ffmpeg(monkeypatch, 183, b"a" * n, info + EIO)  # a frame, but outside the window
    with pytest.raises(st.ToolError):
        st.grey_frames("in.mkv", 3, 5)
    _fake_ffmpeg(monkeypatch, 0, b"a" * n, info[:info.index(b"\n") + 1])
    assert st.grey_frames("in.mkv", 0, 5) == [(0.5, b"a" * n)]
    _fake_ffmpeg(monkeypatch, 0, b"", b"")
    assert st.grey_frames("in.mkv", 0, 5) == []


def _pcm_ffmpeg(monkeypatch, seen=None):
    def run(c, **k):
        if seen is not None:
            seen.append(c)
        return subprocess.CompletedProcess(c, 0, struct.pack("<4h", 1, -2, 3, -4), b"")
    monkeypatch.setattr(st.subprocess, "run", run)


def _in_thread(fn, wait=5.0):
    out = []
    t = threading.Thread(target=lambda: out.append(fn()), daemon=True)
    t.start()
    t.join(wait)
    return t, out


def _hold_all_slots(monkeypatch, n):
    monkeypatch.setattr(st, "_audio_sem", threading.BoundedSemaphore(n))
    for _ in range(n):
        st._audio_sem.acquire()


def test_envelope_reads_do_not_wait_for_an_audio_slot(monkeypatch):
    seen = []
    _pcm_ffmpeg(monkeypatch, seen)
    _hold_all_slots(monkeypatch, 1)  # other stitches' long encodes hold every slot
    t, out = _in_thread(lambda: st.envelope("f.mkv", 0.0, 1.0))
    assert not t.is_alive() and out == [[1, 2, 3, 4]]


def test_read_bounded_call_runs_while_every_slot_is_held(monkeypatch):
    _hold_all_slots(monkeypatch, 2)
    t, out = _in_thread(lambda: st._bounded(["true"], "true", 10, True, read=True).returncode)
    assert not t.is_alive() and out == [0]


def test_audio_run_still_waits_for_an_audio_slot(monkeypatch):
    _pcm_ffmpeg(monkeypatch)
    cmd = ["ffmpeg", "-i", "f.mkv", "-map", "0:a:0", "-vn", "-f", "s16le", "-"]
    _hold_all_slots(monkeypatch, 1)
    t, _ = _in_thread(lambda: st.audio_run(cmd), wait=0.3)
    assert t.is_alive()
    st._audio_sem.release()
    t.join(5)
    assert not t.is_alive()


def test_two_slots_let_two_threads_in_at_once(monkeypatch):
    monkeypatch.setattr(st, "_audio_sem", threading.BoundedSemaphore(2))
    both = threading.Barrier(2, timeout=10)
    ok = []

    def work():
        with st.audio_slot():
            both.wait()  # only passes when both hold a slot together
            ok.append(1)
    ts = [threading.Thread(target=work, daemon=True) for _ in range(2)]
    [t.start() for t in ts]
    [t.join(15) for t in ts]
    assert ok == [1, 1]


def test_one_slot_second_thread_waits_and_counts_its_wait(monkeypatch):
    monkeypatch.setattr(st, "_audio_sem", threading.BoundedSemaphore(1))
    inside, leave, res = threading.Event(), threading.Event(), []

    def first():
        with st.audio_slot():
            inside.set()
            leave.wait(10)

    def second():
        w0 = st.audio_wait_s()
        with st.audio_slot():
            res.append(st.audio_wait_s() - w0)
    a = threading.Thread(target=first, daemon=True)
    a.start()
    assert inside.wait(10)
    b = threading.Thread(target=second, daemon=True)
    b.start()
    b.join(0.4)
    assert b.is_alive() and not res
    leave.set()
    a.join(10)
    b.join(10)
    assert len(res) == 1 and res[0] >= 0.2


def test_nested_audio_slot_on_one_thread_does_not_deadlock(monkeypatch):
    monkeypatch.setattr(st, "_audio_sem", threading.BoundedSemaphore(1))

    def nest():
        with st.audio_slot():
            with st.audio_slot():
                pass
        return st._audio_sem.acquire(blocking=False)  # released exactly once
    t, out = _in_thread(nest, wait=10)
    assert not t.is_alive() and out == [True]


def _sig_envelope(lag):
    rng = random.Random(3)
    sig = [abs(rng.gauss(0, 1)) * (1 + (i // 70) % 4) for i in range(400000)]

    def env(path, start, dur, track=0, rate=1000):
        k = int(round((start - (lag if path == "r" else 0)) * rate))
        return sig[k:k + int(dur * rate)]
    return env


def test_align_reads_both_files_side_by_side_with_the_same_answer(monkeypatch):
    base, bar = _sig_envelope(1.25), threading.Barrier(2, timeout=5)

    def env(*a, **k):
        bar.wait()  # returns only while the other file's read is in flight too: one after the other raises BrokenBarrierError
        return base(*a, **k)
    monkeypatch.setattr(st, "envelope", env)
    reads = []
    off, conf = st.align("o", "r", 100.0, 20.0, reads=reads)
    assert abs(off - 1.25) < 0.002 and conf > 0.9
    assert sorted(r[0] for r in reads) == ["donor", "orig"] and all(len(r) == 4 for r in reads)
    bar.reset()
    assert st.align("o", "r", 100.0, 20.0) == (off, conf)  # without a collector


def test_align_passes_on_a_failed_read_of_either_file(monkeypatch):
    for bad in ("o", "r"):
        def env(path, start, dur, bad=bad, **k):
            if path == bad:
                raise st.ToolError("read failed")
            return [1.0] * int(dur * 1000)
        monkeypatch.setattr(st, "envelope", env)
        with pytest.raises(st.ToolError, match="read failed"):
            st.align("o", "r", 100.0, 20.0)


def test_find_offset_reports_its_reads_and_the_path_that_decided(monkeypatch):
    monkeypatch.setattr(st, "envelope", _sig_envelope(1.25))
    rep = {}
    off = st.find_offset("o", "r", 130.0, 250.0, 20.0, rep)
    a = rep["align"]
    assert abs(off - 1.25) < 0.002 and a["path"] == "quick" and a["window_s"] == st.QUICK_ALIGN_S
    assert len(a["reads"]) == 4 and {r[0] for r in a["reads"]} == {"orig", "donor"}


def test_a_cue_pair_with_no_time_between_is_refused(tmp_path, monkeypatch):
    p = tmp_path / "o.mkv"
    p.write_bytes(b"\x1a\x45\xdf\xa3" + bytes(28))
    vt = {"number": 1, "type": 1, "codec": "V_MPEG4/ISO/AVC", "w": 1920}
    cues = [(1000, 100), (1000, 900)]  # two video cues at one time, in different clusters
    monkeypatch.setattr(st, "open_layout", lambda path: SimpleNamespace(scale=1_000_000, tracks={1: vt}, vcues=lambda: cues))
    with pytest.raises(st.OrigRefuse):
        st.plan(SimpleNamespace(orig=str(p), at=100, to=900), {}, str(tmp_path))


@pytest.mark.parametrize("ours, early, turn, out", [
    ("OrigRefuse", "Refuse", True, "Refuse"),  # the donor is at fault too: another one may do, so the rebuild goes on
    ("Refuse", "ToolError", True, "ToolError"),  # one failed read of the donor behind both: tried again, not struck
    ("OrigRefuse", None, True, "OrigRefuse"),
    ("OrigRefuse", "Refuse", False, "OrigRefuse"),  # no donor can help: found before the early step's own turn
])
def test_a_plan_fails_as_if_its_steps_ran_in_turn(monkeypatch, tmp_path, ours, early, turn, out):
    done = []

    def step(n):
        time.sleep(0.05)
        done.append(n)
        if early:
            raise getattr(st, early)("early")

    def _plan(a, rep, work, beside, due):
        f = beside(step, 1)
        if turn:
            due.append(f)
        raise getattr(st, ours)("ours")
    monkeypatch.setattr(st, "_plan", _plan)
    (tmp_path / "o.mkv").write_bytes(b"\x1a\x45\xdf\xa3" + bytes(28))
    with pytest.raises((st.Refuse, st.ToolError)) as e:
        st.plan(SimpleNamespace(orig=str(tmp_path / "o.mkv")), {}, str(tmp_path))
    assert type(e.value) is getattr(st, out) and done == [1]


def test_find_offset_places_the_originals_windows_by_pre_and_post(monkeypatch):
    seen = []

    def fake(po, pr, ws, wlen, search=15.0, off0=0.0, reads=None, fine=False):
        seen.append((po, round(ws, 3), round(wlen, 3), search))
        return 1.0, 0.9
    monkeypatch.setattr(st, "align", fake)
    st.find_offset("o", "r", 600.0, 700.0, 20.0, {})
    assert seen == [("o", 600.0 - 2 - st.QUICK_ALIGN_S, st.QUICK_ALIGN_S, 15.0), ("o", 700.5, 20.0, 2.0)]  # today's margins
    seen.clear()
    st.find_offset("o", "r", 600.0, 700.0, 20.0, {}, pre=3.5, post=1.2)
    assert seen == [("o", 600.0 - 3.5 - st.QUICK_ALIGN_S, st.QUICK_ALIGN_S, 15.0), ("o", 701.2, 20.0, 2.0)]
    seen.clear()
    monkeypatch.setattr(st, "align", lambda *a, **k: seen.append(a[2:4]) or (1.0, 0.1))
    with pytest.raises(st.Refuse):  # unclear short match: the full window ends pre before A
        st.find_offset("o", "r", 600.0, 700.0, 20.0, {}, pre=3.5, post=1.2)
    assert seen[-1] == (600.0 - 3.5 - 90, 90.0)


def test_track_shift_and_level_reads_keep_their_margins(monkeypatch):
    monkeypatch.setattr(st, "side_by_side", lambda *fs, most=None: [f() for f in fs])  # the order is asked below
    env = []
    monkeypatch.setattr(st, "envelope", lambda p, ws, d, *a: env.append((round(ws, 3), round(d, 3))) or [1.0] * 10)
    monkeypatch.setattr(st, "best_lag", lambda *a: (0, 1.0))
    st.track_shift("o", 0, "r", 0, 100.0, 0.0)
    st.track_shift("o", 0, "r", 0, 100.0, 0.0, pre=4.0)
    assert env[0][0] + env[0][1] == 98.0 and env[2][0] + env[2][1] == 96.0
    cmds = []
    monkeypatch.setattr(st, "_power", lambda cmd: cmds.append((float(cmd[cmd.index("-ss") + 1]), float(cmd[cmd.index("-t") + 1]))) or (1.0, 1))
    st.donor_gain_db("o", 0, "r", 0, 100.0, 200.0, 0.0)
    st.donor_gain_db("o", 0, "r", 0, 100.0, 200.0, 0.0, pre=2.0, post=3.0)
    assert cmds[0] == (100 - st.GAP_CLEAR_S - st.LEVEL_WIN_S, st.LEVEL_WIN_S) and cmds[2] == (200.5, st.LEVEL_WIN_S)
    assert cmds[4] == (100 - 2.0 - st.LEVEL_WIN_S, st.LEVEL_WIN_S) and cmds[6] == (203.0, st.LEVEL_WIN_S)


def _first_loud(a):
    return next(i for i, x in enumerate(a) if abs(x) > 2000)


def test_envelope_start_is_exact_on_avi_sound(tmp_path):
    # An input -ss on AVI AC-3 sound lands on its 32 ms chunk grid (up to 16 ms off); a decode that starts at 0 does not. Skips without ffmpeg; fails on the plain -ss read.
    import shutil
    import subprocess
    from array import array
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    f = str(tmp_path / "a.avi")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "aevalsrc='(random(0)*2-1)*0.5*gte(t,10.7)|(random(1)*2-1)*0.5*gte(t,10.7)':s=48000:d=14",
                    "-vn", "-c:a", "ac3", "-b:a", "192k", f], check=True)
    for start in (10.68, 10.66, 10.64):  # the plain input seek is 8, 4 and 16 ms off here
        ref = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", f, "-ss", "%.3f" % start, "-t", "1", "-ac", "1",
                              "-ar", "1000", "-f", "s16le", "-"], capture_output=True, check=True).stdout
        assert abs(_first_loud(st.envelope(f, start, 1.0)) - _first_loud(array("h", ref[:len(ref) // 2 * 2]))) <= 1, start


def _fine_noise(monkeypatch, shift):
    # the donor is the original delayed by `shift` samples at FINE_RATE
    rng = random.Random(7)
    sig = [rng.uniform(-1, 1) for _ in range(5 * st.FINE_RATE)]
    def pcm(path, start, dur, track=0, rate=1000):
        i = int(round(start * rate)) - (shift if path == "r" else 0)
        return sig[i:i + int(round(dur * rate))]
    monkeypatch.setattr(st, "pcm", pcm)


def test_fine_offset_refines_a_1khz_answer_to_the_sample(monkeypatch):
    _fine_noise(monkeypatch, 31)  # 1.29 ms: the 1 kHz match says 1 ms
    got = st.fine_offset("o", "r", [5] * 3000, 1.0, 0.001)
    assert abs(got - 31 / st.FINE_RATE) < 1e-9


def test_fine_offset_keeps_the_answer_when_the_match_is_not_clear(monkeypatch):
    rng = random.Random(1)
    monkeypatch.setattr(st, "pcm", lambda path, start, dur, track=0, rate=1000: [rng.uniform(-1, 1) for _ in range(int(dur * rate))])
    assert st.fine_offset("o", "r", [5] * 3000, 1.0, 0.001) == 0.001  # unrelated sound
    _fine_noise(monkeypatch, 200)  # 8 ms away: outside the span
    assert st.fine_offset("o", "r", [5] * 3000, 1.0, 0.001) == 0.001
    _fine_noise(monkeypatch, 24 + 71)  # a clear match at the span's edge (71 samples past the 1 ms answer): a different peak, not a finer one
    assert st.fine_offset("o", "r", [5] * 3000, 1.0, 0.001) == 0.001
    monkeypatch.setattr(st, "pcm", lambda *a: (_ for _ in ()).throw(OSError("gone")))
    assert st.fine_offset("o", "r", [5] * 3000, 1.0, 0.001) == 0.001


def test_a_failed_fine_read_keeps_the_1khz_answer(monkeypatch):
    def broken(*a, **k):
        raise st.ToolError("ffmpeg failed: boom")
    monkeypatch.setattr(st, "pcm", broken)
    assert st.fine_offset("o", "r", [1.0] * 3000, 10.0, 1.25) == 1.25


def _gpu_reads(monkeypatch):
    monkeypatch.setenv("TIERING_QSV", "1")
    monkeypatch.setenv("TIERING_QSV_DEVICE", "/dev/dri/renderD129")
    monkeypatch.delenv("TIERING_HWDEC", raising=False)
    cmds = []
    monkeypatch.setattr(st, "run", lambda c, **k: cmds.append(c) or subprocess.CompletedProcess(c, 0, b"", b""))
    return cmds


def test_4k_grey_frames_are_shrunk_on_the_gpu_before_the_download_and_read_as_before_when_that_gives_none(monkeypatch):
    cmds = _gpu_reads(monkeypatch)
    st.grey_frames("in.mkv", 0, 3, big=True)
    gpu, again = cmds
    assert gpu[gpu.index("-hwaccel_output_format") + 1] == "vaapi"
    vf = gpu[gpu.index("-vf") + 1]
    assert vf.startswith("scale_vaapi=w=trunc(iw/16)*2:h=trunc(ih/16)*2:format=p010,hwdownload,format=p010le,scale=32:18:flags=area")
    assert "-hwaccel_output_format" not in again and again[again.index("-vf") + 1].startswith("scale=32:18")
    cmds.clear()
    st.grey_frames("in.mkv", 0, 3)  # not 4K
    st.grey_frames("in.mkv", 0, 3, "crop=3840:1600:0:280", big=True)  # a crop does not run on GPU frames
    st.grey_frames("in.mkv", 0, 3, size=(96, 80), big=True)  # full-size pictures
    assert len(cmds) == 3 and not any("scale_vaapi" in c[c.index("-vf") + 1] for c in cmds)
    monkeypatch.setenv("TIERING_HWDEC", "0")
    cmds.clear()
    st.grey_frames("in.mkv", 0, 3, big=True)
    assert len(cmds) == 1 and "scale_vaapi" not in cmds[0][cmds[0].index("-vf") + 1]


SRT = ("1\n00:00:01,000 --> 00:00:03,000\nbefore\n\n2\n00:01:38,500 --> 00:01:41,000\nbegun before the gap\nsecond row\n\n"
       "3\n00:01:45,250 --> 00:01:47,000\n<i>inside</i> gap\n\n4\n00:03:00,000 --> 00:03:02,000\nafter\n")
LINE = "1\\n00:00:06,750 --> 00:00:08,500\\n<i>inside</i> gap\\n\\n"


def test_a_plan_wires_the_short_gpu_reads():
    plan = inspect.getsource(st._plan)
    assert "video_align(src, repl, clear_end(cA), off, big=vt[\"w\"] > GPU_SHRINK_W)" in plan
    fit = inspect.getsource(st.donor_fit)
    assert fit.count("big=osz[0] > GPU_SHRINK_W") == 1 and fit.count("big=rsz[0] > GPU_SHRINK_W") == 1
    assert "clear_end(cA)" in inspect.getsource(st.early_fit)  # the same window, or the plan does not adopt its result
    for mod in (mp4stitch, avistitch):
        assert 'video_align(src, repl, sx.clear_end(cA), off, big=vt["w"] > sx.GPU_SHRINK_W)' in inspect.getsource(mod)


def test_the_video_encoders_settings_of_every_plan_path_carry_the_donors_tags():
    import ast
    import inspect
    tree = ast.parse(inspect.getsource(st))
    sites = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "dict"
             and {"enc", "trc", "hdr"} <= {k.arg for k in n.keywords}]
    assert len(sites) >= 2  # v and v2 of the plan
    for n in sites:
        d = [k.value for k in n.keywords if k.arg == "donor"]
        assert d and getattr(d[0].func, "id", "") == "donor_tags"


def _early(monkeypatch, voff=2.0):
    monkeypatch.setattr(st, "open_layout", lambda p: SimpleNamespace(tracks={1: {"type": 1, "w": 3840, "h": 2160}}, f=SimpleNamespace(close=lambda: None)))
    monkeypatch.setattr(st, "align", lambda *a, **kw: (voff, 0.9))
    monkeypatch.setattr(st, "video_align", lambda *a, **kw: (voff, 1.0))
    monkeypatch.setattr(st, "ffprobe_json", lambda p, *a: {"streams": [{"codec_type": "video"}]})
    calls = []

    def fit(*a):
        calls.append(a[3])
        a[-1]["donor"] = {"size": [1, 1]}
        return {"pre_vf": "x"}
    monkeypatch.setattr(st, "donor_fit", fit)
    f = Future()
    f.set_result(st.early_fit("o.mkv", "http://r", 100.0, 7))
    return f, calls


def test_the_early_donor_fit_is_taken_by_the_plan_when_its_alignment_comes_to_the_same_key(monkeypatch):
    pre, calls = _early(monkeypatch)
    rep = {"plan_laps": {"layout": 0.1}}
    with ThreadPoolExecutor(1) as ex:
        key, args = ("http://r", 7, 2.0, (3840, 2160)), ("o.mkv", "http://r", 100.0, 2.0, (3840, 2160), {}, {}, rep)
        assert st.fit_beside(SimpleNamespace(fit_pre=pre), ex.submit, key, args).result() == {"pre_vf": "x"}
        assert calls == [2.0] and rep["donor"] == {"size": [1, 1]} and rep["plan_laps"] == {"layout": 0.1}
        # another alignment, or no early fit: donor_fit runs again with the plan's own arguments
        assert st.fit_beside(SimpleNamespace(fit_pre=pre), ex.submit, key[:2] + (2.5,) + key[3:], args[:3] + (2.5,) + args[4:]).result()
        assert st.fit_beside(SimpleNamespace(), ex.submit, key, args).result() and calls == [2.0, 2.5, 2.0]


def test_an_early_donor_fit_still_running_is_waited_for_and_one_that_never_ends_is_not(monkeypatch):
    pre, calls = _early(monkeypatch)
    late = Future()
    with ThreadPoolExecutor(1) as ex:
        key, args = ("http://r", 7, 2.0, (3840, 2160)), ("o.mkv", "http://r", 100.0, 2.0, (3840, 2160), {}, {}, {})
        got = st.fit_beside(SimpleNamespace(fit_pre=late), ex.submit, key, args)
        late.set_result(pre.result())
        assert got.result() == {"pre_vf": "x"} and calls == [2.0]
        failed = Future()
        failed.set_result(None)  # what livestitch leaves of an early fit that failed
        assert st.fit_beside(SimpleNamespace(fit_pre=failed), ex.submit, key, args).result() and calls == [2.0, 2.0]
        monkeypatch.setattr(st, "EARLY_FIT_S", 0.05)
        assert st.fit_beside(SimpleNamespace(fit_pre=Future()), ex.submit, key, args).result() and calls == [2.0, 2.0, 2.0]


def _aligned_future():
    f = Future()
    f.key, f.keyed, f.aligned = None, threading.Event(), threading.Event()
    return f


def test_the_early_fit_publishes_its_quick_alignment_before_the_fit_and_find_offset_takes_it(monkeypatch):
    seen = []
    monkeypatch.setattr(st, "open_layout", lambda p: SimpleNamespace(tracks={1: {"type": 1, "w": 3840, "h": 2160}}, f=SimpleNamespace(close=lambda: None)))
    monkeypatch.setattr(st, "video_align", lambda *a, **kw: (0.5, 1.0))
    monkeypatch.setattr(st, "ffprobe_json", lambda p, *a: {"streams": [{"codec_type": "video"}]})
    pre = _aligned_future()
    monkeypatch.setattr(st, "align", lambda *a, **kw: (0.5, 0.9))

    def fit(*a):
        seen.append((pre.aligned.is_set(), pre.align))  # published before the fit begins
        return {}
    monkeypatch.setattr(st, "donor_fit", fit)
    st.early_fit("o.mkv", "http://r", 100.0, 7, pre)
    assert seen == [(True, ("o.mkv", "http://r", 100.0, 0.5, 0.9))]
    # find_offset: one read behind the gap, the quick one before it is the early fit's
    calls, rep = [], {}
    monkeypatch.setattr(st, "align", lambda *a, **kw: calls.append(a[2]) or (0.5, 0.9))
    assert st.find_offset("o.mkv", "http://r", 100.0, 160.0, 20.0, rep, early=pre) == 0.5
    assert calls == [160.5] and rep["align"]["path"] == "quick"
    del calls[:]
    assert st.find_offset("o.mkv", "http://r", 100.0, 160.0, 20.0, {}) == 0.5 and len(calls) == 2  # no early fit: its own read too


@pytest.mark.parametrize("how", ["cA", "release", "unclear", "late"])
def test_find_offset_reads_its_own_when_the_early_alignment_is_not_for_it_or_never_comes(monkeypatch, how):
    monkeypatch.setattr(st, "EARLY_FIT_S", 0.05)
    calls = []
    monkeypatch.setattr(st, "align", lambda *a, **kw: calls.append(a[2]) or (0.5, 0.9))
    pre = _aligned_future()
    if how != "late":
        if how != "unclear":  # early_fit publishes none under QUICK_CONF
            pre.align = ("o.mkv", "http://other" if how == "release" else "http://r", 101.0 if how == "cA" else 100.0, 9.0, 0.9)
        pre.aligned.set()
    assert st.find_offset("o.mkv", "http://r", 100.0, 160.0, 20.0, {}, early=pre) == 0.5 and len(calls) == 2


def test_the_four_loudness_reads_run_side_by_side_and_sum_as_a_serial_run_does(monkeypatch):
    gate = threading.Barrier(4)

    def power(cmd):
        gate.wait(5)  # one at a time never gets all four here
        return (1.0, 1.0) if cmd[cmd.index("-i") + 1] == "o.mkv" else (0.25, 1.0)
    monkeypatch.setattr(st, "_power", power)
    assert st.donor_gain_db("o.mkv", 0, "d.mkv", 0, 100.0, 200.0, 0.0, None, 300.0) == pytest.approx(10 * math.log10(4))

    def bad(cmd):
        if cmd[cmd.index("-i") + 1] == "d.mkv":
            raise st.ToolError("read failed")
        return 1.0, 1.0
    monkeypatch.setattr(st, "_power", bad)
    notes = []
    assert st.donor_gain_db("o.mkv", 0, "d.mkv", 0, 100.0, 200.0, 0.0, None, 300.0, notes) == 0.0 and "level not matched" in notes[0]


def _keyed_future(key=None):
    f = Future()
    f.key, f.keyed = key, threading.Event()
    if key:
        f.keyed.set()
    return f


def test_a_matching_early_fit_is_waited_for_past_the_wait_for_a_key_and_donor_fit_runs_once(monkeypatch):
    pre, calls = _early(monkeypatch)
    done = pre.result()
    live = _keyed_future(done[0])  # the key is out, the fit is not done
    monkeypatch.setattr(st, "EARLY_FIT_S", 0.05)  # past this, the old wait gave up and fitted again
    threading.Timer(0.3, live.set_result, (done,)).start()
    with ThreadPoolExecutor(1) as ex:
        key, args = done[0], ("o.mkv", "http://r", 100.0, 2.0, (3840, 2160), {}, {}, {})
        assert st.fit_beside(SimpleNamespace(fit_pre=live), ex.submit, key, args).result() == {"pre_vf": "x"}
        assert calls == [2.0]  # the one call is the early fit's


def test_an_early_fit_of_another_key_does_not_hold_the_plan_and_a_failed_one_releases_it(monkeypatch):
    pre, calls = _early(monkeypatch)
    key, args = pre.result()[0], ("o.mkv", "http://r", 100.0, 2.0, (3840, 2160), {}, {}, {})
    del calls[:]
    other = _keyed_future(key[:2] + (9.0,) + key[3:])  # never finishes: the plan must not wait for it
    unknown = _keyed_future()  # no key within EARLY_FIT_S
    monkeypatch.setattr(st, "EARLY_FIT_S", 0.05)
    failed = _keyed_future()
    failed.keyed.set()  # what livestitch does when the early fit ends with no key, or a stop
    failed.set_result(None)
    with ThreadPoolExecutor(1) as ex:
        for pre_ in (other, unknown, failed):
            assert st.fit_beside(SimpleNamespace(fit_pre=pre_), ex.submit, key, args).result() == {"pre_vf": "x"}
    assert calls == [2.0] * 3


def test_a_matching_early_fit_that_hangs_is_given_up_after_its_own_limit(monkeypatch):
    pre, calls = _early(monkeypatch)
    key, args = pre.result()[0], ("o.mkv", "http://r", 100.0, 2.0, (3840, 2160), {}, {}, {})
    del calls[:]
    monkeypatch.setattr(st, "EARLY_FIT_WAIT_S", 0.05)
    hung = _keyed_future(key)  # the key is out, the fit never ends
    with ThreadPoolExecutor(1) as ex:
        assert st.fit_beside(SimpleNamespace(fit_pre=hung), ex.submit, key, args).result() == {"pre_vf": "x"}
    assert calls == [2.0]


def test_the_early_fit_log_names_the_true_reason(monkeypatch, caplog):
    pre, calls = _early(monkeypatch)
    key, args = pre.result()[0], ("o.mkv", "http://r", 100.0, 2.0, (3840, 2160), {}, {}, {})
    monkeypatch.setattr(st, "EARLY_FIT_S", 0.05)
    failed = _keyed_future(key)
    failed.set_result(None)
    with caplog.at_level("INFO"):
        st._fit(failed, key, args)
        assert "not adopted: failed" in caplog.text
        caplog.clear()
        st._fit(None, key, args)
        assert "early donor fit" not in caplog.text
        st._fit(_keyed_future(), key, args)
        assert "not adopted: no key" in caplog.text


def test_early_fit_publishes_its_key_before_donor_fit_runs(monkeypatch):
    seen = []
    _early(monkeypatch)
    pre = _keyed_future()
    monkeypatch.setattr(st, "donor_fit", lambda *a: seen.append((pre.keyed.is_set(), pre.key)) or {})
    res = st.early_fit("o.mkv", "http://r", 100.0, 7, pre)
    assert seen == [(True, res[0])] and res[0][1] == 7


def test_the_other_track_blocks_of_a_live_ramp_start_short_from_the_viewers_chunk():
    chunks = [dict(i0=i, i1=i + 1) for i in range(100)]
    cd = [10.0] * 100
    plain = st.aux_ranges(chunks, cd, None)
    assert plain[0] == (0, 30) and all(b - a == 30 for a, b in plain[:2])
    ramped = st.aux_ranges(chunks, cd, 30)  # the viewer waits at interval (chunk) 30
    assert ramped[:7] == [(0, 30), (30, 31), (31, 32), (32, 35), (35, 41), (41, 53), (53, 83)]
    assert [b - a for a, b in ramped[:6]] == [30, 1, 1, 3, 6, 12]  # 300 s before it, then 4, 8, 24, 60, 120 s, then 300
    assert st.aux_ranges(chunks, cd, 0)[:3] == [(0, 1), (1, 2), (2, 5)]


@pytest.mark.parametrize("codec,rate,frame", [("A_AC3", 48000, 1536), ("A_AAC", 44100, 1024)])
def test_short_blocks_of_a_ramp_give_the_packets_of_one_block(tmp_path, monkeypatch, codec, rate, frame):
    S, _encs, _reads = _long_gap(tmp_path, monkeypatch, codec, rate, frame, blocks=((0, 1), (1, 2), (2, 6)))
    parts = [st.aux_block(S, *b) for b in ((0, 1), (1, 2), (2, 6))]
    assert [iv for p in parts for iv in p] == st.aux_block(S, 0, 6)


def test_aux_seconds_are_counted_where_a_block_is_made(monkeypatch):
    S = SimpleNamespace(aux_blocks=[(0, 2, 0, 1)], aux_of=[0], aux_have=[], aux_by=[None, None], ivs=[0, 0], kidx=[0, 1], N=2,
                        ps_est=0, pid=None, fb=0, clock={})
    monkeypatch.setattr(st, "aux_block", lambda S, i0, i1: [[], []])
    monkeypatch.setattr(st, "balance_aux", lambda *a, **k: 0)
    st.aux_fill(S, 0)
    st.aux_fill(S, 0)  # held: no second block
    assert S.clock["aux_wall"] >= 0 and set(S.clock) == {"aux_wall"}


def test_no_early_donor_fit_when_the_quick_alignment_is_not_clear(monkeypatch):
    monkeypatch.setattr(st, "open_layout", lambda p: SimpleNamespace(tracks={1: {"type": 1, "w": 1, "h": 1}}, f=SimpleNamespace(close=lambda: None)))
    monkeypatch.setattr(st, "align", lambda *a, **kw: (0.0, 0.2))
    assert st.early_fit("o.mkv", "http://r", 100.0, 7) is None


def test_no_early_donor_fit_for_a_container_whose_plan_never_takes_it(monkeypatch):
    from tiering.offload import avistitch, mp4stitch
    for cls in (mp4stitch.Mp4Layout, avistitch.AviLayout):
        lay = cls.__new__(cls)
        lay.f = SimpleNamespace(close=lambda: None)
        monkeypatch.setattr(st, "open_layout", lambda p, lay=lay: lay)
        monkeypatch.setattr(st, "align", lambda *a, **kw: pytest.fail("aligned"))
        assert st.early_fit("o.mp4", "http://r", 100.0, 7) is None


def test_an_early_fit_that_refuses_the_donor_hands_the_refusal_to_the_plan_but_a_read_error_does_not(monkeypatch):
    pre, _calls = _early(monkeypatch)

    def refuse(*a):
        raise st.Refuse("its picture is not HDR")
    monkeypatch.setattr(st, "donor_fit", refuse)
    f = Future()
    f.set_result(st.early_fit("o.mkv", "http://r", 100.0, 7))
    key, args = ("http://r", 7, 2.0, (3840, 2160)), ("o.mkv", "http://r", 100.0, 2.0, (3840, 2160), {}, {}, {})
    with ThreadPoolExecutor(1) as ex:
        with pytest.raises(st.Refuse, match="its picture is not HDR"):
            st.fit_beside(SimpleNamespace(fit_pre=f), ex.submit, key, args).result()

    def torn(*a):
        raise OSError("read failed")
    monkeypatch.setattr(st, "donor_fit", torn)
    with pytest.raises(OSError):
        st.early_fit("o.mkv", "http://r", 100.0, 7)  # reaches livestitch's go(): the plan fits afresh


def test_a_block_track_is_tried_at_the_end_of_the_gap_too_and_judged_by_its_highest_rate():
    assert st.aux_trial_spans(2.5) == ((0.0, 1.0),) and st.aux_trial_spans(362.0) == ((0.0, 1.0), (360.0, 2.0))
    pk = [(0.0, b"x" * 100, None)] * 3
    assert st.aux_est_bps(pk, 50.0) == 300 and st.aux_est_bps(pk, 900.0) == 900  # a quiet first second of a variable-rate codec
    # the sound alone fitting is not enough: the picture keeps ROOM_MIN bytes
    assert st.room_left(10_000, 1000, 5.0) >= st.ROOM_MIN and st.room_left(6_000, 1000, 5.0) < st.ROOM_MIN


def test_only_text_in_the_donors_own_format_is_made_in_blocks_of_a_short_gap():
    rtr = [{"type": 17, "codec": "S_TEXT/UTF8"}, {"type": 17, "codec": "S_TEXT/UTF8", "enc": 1}]
    t = {"type": 17, "codec": "S_TEXT/ASS"}
    assert not st.text_asis(t, 0, rtr) and not st.text_asis(dict(t, codec="S_TEXT/UTF8"), 1, rtr)
    assert st.text_asis(dict(t, codec="S_TEXT/UTF8"), 0, rtr) and not st.text_asis({"type": 2, "codec": "A_AC3"}, 0, rtr)


def test_a_block_whose_sound_fails_is_the_donors_fault_not_the_gpus(tmp_path, monkeypatch):
    from tiering.offload import livestitch as ls
    S, _encs, _reads = _long_gap(tmp_path, monkeypatch)

    def bad(t, idx, ss, dur, out):
        raise st.ToolError("the encode of audio track 2 ends 3.0 s into the 10.0 s asked for")
    S.aux_make = bad
    with pytest.raises(st.ToolError) as ei:
        st.aux_block(S, 3, 6)
    assert ls._blame(ei.value) == "donor"


def test_an_open_gop_end_that_cannot_be_joined_is_known_without_an_encode():
    # each refused cue cost a whole plan (the sound encoded first); the check needs only the SPS and the I
    o = {"fn_bits": 4, "poc_type": 0, "poc_bits": 6}
    assert st.og_open_why(o, {"frame_num": 5, "poc_lsb": 20}, 100, 10)[2] is None
    assert "frame_num 5" in st.og_open_why(o, {"frame_num": 5, "poc_lsb": 20}, 12, 10)[2]
    assert "picture order count" in st.og_open_why(o, {"frame_num": 1, "poc_lsb": 40}, 100, 10)[2]


def test_a_stretch_that_ends_at_a_non_idr_i_gets_the_original_s_sps_and_its_forced_idr(tmp_path, monkeypatch):
    # og_setup up to its answer: nothing else in the suite ran its last lines (12-31: they named a variable that was gone)
    sps = bytes([0x67, 66, 0, 30]) + _bw([st._ue(0), st._ue(0), st._ue(0), st._ue(2), st._ue(1), (0, 1), st._ue(79), st._ue(44), (1, 1), (0, 1), (0, 1), (0, 1)])
    pps = bytes([0x68]) + _bw([st._ue(0), st._ue(0), (0, 1), (0, 1), st._ue(0), st._ue(0), st._ue(0), (0, 1), (0, 2), st._ue(0), st._ue(0), st._ue(0), (0, 1), (0, 1), (0, 1)])
    monkeypatch.setattr(st, "video_cmd", lambda *a, **k: [])
    monkeypatch.setattr(st, "MkvLayout", lambda p: SimpleNamespace(tracks={1: {"private": b""}}))
    monkeypatch.setattr(st, "parse_cp", lambda codec, private: {"nals": [sps, pps]})
    h264c, ifr = {"sps": st.h264_sps_info(sps), "sps_nal": sps}, {"frame_num": 5, "poc_lsb": 20}
    n = st.h264_open_n(ifr, h264c["sps"]["fn_bits"], 1)

    def ask(N, k_last):
        return st.og_setup({}, {"nals": [sps, pps]}, h264c, ifr, "r", 0.0, lambda x: str(tmp_path / x), N, k_last, [], run=lambda cmd: None)
    ids, og, xkey = ask(100, 80)
    assert ids["share"] and og["n"] == n and xkey == 100 - n
    assert ask(100, 100 - n)[2] is None  # the last cue's own IDR is the one
    with pytest.raises(st.JoinRefuse, match="frame_num 5"):
        ask(100, 101 - n)


def test_a_live_rebuilds_sound_encodes_run_at_a_higher_priority_only_while_its_plan_runs(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(st, "_plan", lambda a, rep, work, beside, due: seen.append(st.audio_nice()))
    mk = tmp_path / "o.mkv"
    mk.write_bytes(b"")
    A = lambda at: type("A", (), {"at": at, "orig": str(mk)})()  # noqa: E731
    st.plan(A(5), {}, "")
    st.plan(A(None), {}, "")
    assert seen == [st.LIVE_AUDIO_NICE, 19] and st.audio_nice() == 19


def test_a_live_rebuilds_sound_is_made_in_blocks_at_any_width():
    live, whole = type("A", (), {"at": 5})(), type("A", (), {"at": None})()
    assert st.sound_by_blocks(live, ()) and st.sound_by_blocks(live, st.LIVE_RAMP_S)
    assert st.sound_by_blocks(whole, st.LIVE_RAMP_S) and not st.sound_by_blocks(whole, ())


def test_a_live_rebuilds_sound_blocks_stay_short_and_run_at_the_higher_priority(monkeypatch):
    chunks = [{"i0": i, "i1": i + 1} for i in range(40)]
    cd = [30.0] * 40
    blocks = lambda live: [sum(cd[c0:c1]) for c0, c1 in st.aux_ranges(chunks, cd, 0, live)]  # noqa: E731
    assert max(blocks(True)) <= st.AUX_LIVE_S + 30.0 and max(blocks(False)) > 200.0
    assert st.audio_nice() == 19
    with st.live_audio(True):
        assert st.audio_nice() == st.LIVE_AUDIO_NICE
        with st.live_audio(False):
            assert st.audio_nice() == st.LIVE_AUDIO_NICE  # another live piece still runs
    assert st.audio_nice() == 19
    with st.live_audio(False):
        assert st.audio_nice() == 19


def _exss_fields(b):
    """an independent reading of an extension substream as ffmpeg's dca_exss.c does (one asset, static fields on)"""
    v, pos = int.from_bytes(b, "big"), [0]
    tot = len(b) * 8

    def get(n):
        pos[0] += n
        return v >> (tot - pos[0]) & ((1 << n) - 1)
    out = {"sync": get(32)}
    get(8)
    out["index"], out["wide"] = get(2), get(1)
    out["hsize"] = get(8) + 1
    out["size"] = get(16) + 1
    assert get(1) == 1  # static fields
    get(2 + 3)
    assert get(1) == 0  # clock, duration, no timecode
    out["npres"], out["nassets"] = get(3) + 1, get(3) + 1
    get(1 + 8)  # active masks
    assert get(1) == 0  # no mixing metadata
    out["asset"] = get(16) + 1
    d0 = pos[0]
    out["dsize"] = get(9) + 1
    get(3)
    assert (get(1), get(1), get(1)) == (0, 0, 0)
    get(5 + 4)
    out["nch"] = get(8) + 1
    assert get(1) == 0
    get(3)
    assert (get(1), get(1)) == (0, 0)
    out["mode"] = get(2)
    out["xll"] = get(16) + 1
    out["xll_sync"] = get(1)
    out["hd_id"] = get(3)
    out["d_end"] = d0 + out["dsize"] * 8
    out["d_used"] = pos[0]
    return out


def test_the_dts_reset_extension_reads_as_an_xll_only_substream_of_another_stream_id():
    e = st.dts_reset_ext()
    f = _exss_fields(e)
    assert f["sync"] == 0x64582025 and (f["index"], f["wide"], f["npres"], f["nassets"], f["mode"]) == (0, 0, 1, 1, 1)
    assert f["hsize"] + f["asset"] == f["size"] == len(e) and f["asset"] == f["xll"] == 8 and f["xll_sync"] == 0
    assert f["hd_id"] == st.DTS_HD_RESET_ID != 0 and f["nch"] == 6 and f["d_used"] <= f["d_end"]
    assert f["hsize"] * 8 >= f["d_end"] + 16 and st._crc16(e[5:f["hsize"]]) == 0  # the header check runs out to zero
    assert e[f["hsize"]:] == bytes(8) and not e[f["hsize"]:].startswith(bytes.fromhex("41a29547"))


def test_a_rebuilt_core_frame_gets_the_reset_behind_its_four_byte_aligned_end():
    fs = 2013
    core = bytearray(fs)
    core[:4] = st.DTS_CORE_SYNC
    core[4:8] = ((fs - 1) << 4).to_bytes(4, "big")
    out = st.dts_with_reset(bytes(core) + b"\0" * 3)
    assert out[:fs] == bytes(core) and out[fs:2016] == b"\0\0\0" and out[2016:] == st.dts_reset_ext()
    assert st.dts_with_reset(b"\x01" * 40) == b"\x01" * 40 and st.dts_with_reset(bytes(core)[:100]) == bytes(core)[:100]


def test_only_the_last_rebuilt_packet_of_a_dts_hd_track_gets_the_reset():
    core = bytearray(64)
    core[:4] = st.DTS_CORE_SYNC
    core[4:8] = (63 << 4).to_bytes(4, "big")
    c = bytes(core)
    rows = [[(1, 10, c, 5), (2, 90, c, 5)], [(1, 30, c, 5), (1, 20, c, 5)], [(2, 95, c, 5)]]
    st.add_dts_reset(rows, {1: 5})
    assert rows[1][0][2] == c + st.dts_reset_ext() and rows[0][0][2] == c and rows[1][1][2] == c
    assert rows[0][1][2] == c and rows[2][0][2] == c
    st.add_dts_reset(rows, {7: 5})  # a track with no rebuilt packet: nothing happens


def _film_ext(mask, hd_id, mix=False, drc=True):
    """an extension substream the way a film carries it (DRC, dialog norm, optional mixing metadata, coding mode 0 with the given
    component flags: 0x200 XLL, 0x020 XBR), written field by field from dca_exss.c and independently of dts_reset_ext"""
    def pack(fields):
        v = n = 0
        for val, nb in fields:
            v, n = (v << nb) | val, n + nb
        return v, n
    d = [(0, 3), (0, 1), (0, 1), (0, 1), (15, 5), (12, 4), (5, 8), (0, 1), (0, 3), (1 if drc else 0, 1)]  # index, static flags, 6 ch, representation
    d += [(0, 8)] if drc else []
    d += [(1, 1), (0, 5)]  # dialog norm
    d += [(1 if drc else 0, 0)] * 0
    if mix:
        d += [(1, 1), (0, 1), (0, 6), (1, 2), (0, 3), (0, 1), (0, 6)]  # mixing: external, gain, DRC type 1 + 3 bits, one scale of 6 bits
        d += [(0, 9)] * 6  # six channels, a 9 channel mask of none each
    d += [(0, 2), (mask, 12)]
    d += [(99, 14)] if mask & 0x020 else []
    d += [(2999, 16), (0, 1)] if mask & 0x200 else []
    d += [(hd_id, 3)] if mask & 0x200 else []
    dv, dn = pack(d)
    dbytes = (9 + dn + 7) // 8
    dv, dn = ((dbytes - 1) << dn | dv), 9 + dn
    dsc = dv << (dbytes * 8 - dn)
    h = [(0, 8), (0, 2), (0, 1)]
    hdr_tail = [(1, 1), (0, 2), (0, 3), (0, 1), (0, 3), (0, 3), (1, 1), (1, 8), (1 if mix else 0, 1)]
    if mix:
        hdr_tail += [(0, 2), (1, 2), (0, 2), (0x3F, 8)]
    hdr_tail += [(4999, 16)]
    fixed = sum(nb for _v, nb in h) + 8 + 16 + sum(nb for _v, nb in hdr_tail)
    hsize = 4 + (fixed + dbytes * 8 + 7) // 8 + 2
    tot = hsize + 16
    hv, hn = pack(h + [(hsize - 1, 8), (tot - 1, 16)] + hdr_tail)
    allv = (hv << dbytes * 8 | dsc) << ((hn + dbytes * 8 + 7) // 8 * 8 - hn - dbytes * 8)
    body = allv.to_bytes(hsize - 6, "big")
    return bytes.fromhex("64582025") + body + st._crc16(body[1:]).to_bytes(2, "big") + bytes(16)


def test_a_films_own_extension_header_is_read_with_its_mixing_metadata_and_components():
    assert st.dts_exss_xll(_film_ext(0x200, 3)) == (True, 3)
    assert st.dts_exss_xll(_film_ext(0x200, 0, mix=True)) == (True, 0)
    assert st.dts_exss_xll(_film_ext(0x200 | 0x020, 6, mix=True, drc=False)) == (True, 6)
    assert st.dts_exss_xll(_film_ext(0x020, 0)) == (False, None)  # an HRA-like stream: no lossless asset
    assert st.dts_exss_xll(_film_ext(0x020, 0, mix=True)) == (False, None)


def test_the_kept_frames_own_stream_id_is_read_and_the_reset_takes_another():
    for i in range(8):
        assert st.dts_exss_xll(st.dts_reset_ext(i)) == (True, i)
    assert st.dts_exss_xll(b"\0" * 40) is None and st.dts_exss_xll(st.dts_reset_ext()[:20]) is None
    core = bytearray(2016)
    core[:4] = st.DTS_CORE_SYNC
    core[4:8] = (2012 << 4).to_bytes(4, "big")
    for i in (0, 5, 7):
        assert st.dts_kept_xll(bytes(core) + st.dts_reset_ext(i)) == (True, i)
    assert st.dts_kept_xll(bytes(core)) is None and st.dts_kept_xll(b"\1" * 64) is None


def test_the_reset_is_decided_from_the_kept_frames_bytes_not_from_a_probe_profile(monkeypatch):
    core = bytearray(2016)
    core[:4] = st.DTS_CORE_SYNC
    core[4:8] = (2012 << 4).to_bytes(4, "big")
    core = bytes(core)
    hra = core + st.dts_reset_ext()[:0]
    seen = []

    def blocks(frames):
        def window(orig, lo, hi, want=None, hashed=False):
            seen.append((lo, hi))
            return {3: [(lo, True, f, 0.1) for f in frames]}
        return window
    for frames, want in (([core + st.dts_reset_ext(0)], 5), ([core + st.dts_reset_ext(5)], 6), ([core + st.dts_reset_ext(7)], 5),
                         ([core], None), ([hra], None), ([], None)):
        monkeypatch.setattr(st, "window_packets", blocks(frames))
        fid = st.dts_kept_stream_id(None, 3, 100.0, 200.0)
        assert (None if fid is None else st.DTS_HD_RESET_ID if fid != st.DTS_HD_RESET_ID else (st.DTS_HD_RESET_ID + 1) % 8) == want
    assert seen[0] == (200.0, 203.0) and (97.0, 100.0) in seen  # behind the stretch first, then before it
    # nothing behind it, a lossless frame before it
    calls = iter([[], [core + st.dts_reset_ext(2)]])
    monkeypatch.setattr(st, "window_packets", lambda *a, **k: {3: [(0, True, f, 0.1) for f in next(calls)]})
    assert st.dts_kept_stream_id(None, 3, 100.0, 200.0) == 2

    def damaged(*a, **k):
        raise IndexError("a damaged cluster")
    monkeypatch.setattr(st, "window_packets", damaged)
    assert st.dts_kept_stream_id(None, 3, 100.0, 200.0) is None  # no reset, never a rebuild that stops
