import subprocess
import types

import pytest

from tiering.offload import mp4audio as ma


def _bits(b):
    return "".join(format(x, "08b") for x in b)


def _aac(nbits):
    """a toy raw_data_block: nbits of payload ending in the END element, zero padded"""
    body = ("10" * nbits)[:nbits]
    s = body + "111"
    s += "0" * (-len(s) % 8)
    return bytes(int(s[i:i + 8], 2) for i in range(0, len(s), 8))


def _walk(frame):
    return _bits(frame).rstrip("0")


@pytest.mark.parametrize("nbits", [5, 8, 13, 21, 64, 101])
def test_aac_pad_lands_on_every_size_and_keeps_end_last(nbits):
    f = _aac(nbits)
    for size in range(len(f), len(f) + 700, 1):
        g = ma.pad_aac(f, size)
        assert g is not None and len(g) == size
        e = _walk(g)
        assert e.endswith("111")
        # the original's own bits come first, unchanged
        assert _bits(g).startswith(_bits(f)[:nbits])


def test_aac_pad_is_a_fil_element_the_decoder_skips():
    f = _aac(40)
    g = ma.pad_aac(f, len(f) + 3)
    s = _bits(g)
    p = 40
    assert s[p:p + 3] == "110"  # ID_FIL
    cnt = int(s[p + 3:p + 7], 2)
    assert s[p + 7:p + 11] == "0000"  # EXT_FILL, fill nibble 0
    assert s[p + 7 + 8 * cnt:p + 10 + 8 * cnt] == "111"  # END follows the payload
    assert ma.pad_aac(f, len(f) - 1) is None


def test_aac_pad_with_an_escape_count():
    f = _aac(16)
    g = ma.pad_aac(f, len(f) + 100)
    s = _bits(g)
    assert s[16:19] == "110" and s[19:23] == "1111"  # count 15: an escape byte follows
    cnt = 14 + int(s[23:31], 2)
    assert s[31 + 8 * cnt:34 + 8 * cnt] == "111"


def _opus_parse(p):
    toc = p[0]
    assert toc & 3 == 3
    n = p[1]
    assert n & 0x3F == 1 and not n & 0x80
    if not n & 0x40:
        return toc & 0xFC, p[2:], b""
    i, pad = 2, 0
    while p[i] == 255:
        pad += 254
        i += 1
    pad += p[i]
    i += 1
    return toc & 0xFC, p[i:len(p) - pad], p[len(p) - pad:]


@pytest.mark.parametrize("size", [42, 43, 44, 100, 296, 297, 298, 600, 1275])
def test_opus_pad_makes_a_code_3_packet_of_the_size_with_the_same_frame(size):
    pkt = bytes([0xFC]) + bytes(range(40))
    g = ma.pad_opus(pkt, size)
    assert len(g) == size
    toc, frame, pad = _opus_parse(g)
    assert toc == 0xFC and frame == pkt[1:] and not any(pad)


def test_opus_pad_refuses_a_multi_frame_or_too_big_packet():
    assert ma.pad_opus(bytes([0xFD]) + bytes(10), 40) is None
    assert ma.pad_opus(bytes([0xFC]) + bytes(50), 40) is None
    assert ma.pad_opus(b"\xfc\x01", 2) == b"\xfc\x01"


def test_fit_for_ac3_wants_the_exact_size():
    assert ma.fit("ac3", b"x" * 10, 10) == b"x" * 10 and ma.fit("ac3", b"x" * 10, 11) is None


def test_entry_info_takes_only_what_can_be_made_again():
    asc = bytes([0x11, 0x90])  # AAC-LC (2), 48 kHz, stereo
    esds = bytes(4) + bytes([3, 25, 0, 1, 0, 4, 17, 0x40, 0x15] + [0] * 11 + [5, 2]) + asc
    assert ma.entry_info(b"mp4a", {b"esds": esds}, 2, 48000)["key"] == "aac"
    he = bytes([0x2B, 0x92])  # type 5: SBR
    assert ma.entry_info(b"mp4a", {b"esds": esds[:-2] + he}, 2, 48000) is None
    assert ma.entry_info(b"mp4a", {b"esds": esds}, 2, 24000) is None  # half rate: SBR may hide
    assert ma.entry_info(b"ac-3", {b"dac3": bytes([0x10, 0x3D, 0xC0])}, 6, 48000)["key"] == "ac3"
    assert ma.entry_info(b"ac-3", {b"dac3": bytes([0x20, 0, 0])}, 6, 48000) is None  # bsid 16: E-AC-3 numbering
    joc = bytes([0x03, 0xC0, 0x20, 0x0F, 0x00, 0x01, 0x00])  # 5.1 (acmod 7, lfe), JOC extension
    assert ma.entry_info(b"ec-3", {b"dec3": joc}, 6, 48000) == dict(key="eac3", ch=6, rate=48000, joc=True, dep=False)
    plain = bytes([0x03, 0xC0, 0x20, 0x0F, 0x00])
    assert ma.entry_info(b"ec-3", {b"dec3": plain}, 6, 48000) == dict(key="eac3", ch=6, rate=48000, joc=False, dep=False)
    dep = bytes([0x03, 0xC0, 0x20, 0x0F, 0x02, 0x00])  # one dependent substream: 7.1
    assert ma.entry_info(b"ec-3", {b"dec3": dep}, 8, 48000)["dep"] is True
    assert ma.entry_info(b"ec-3", {b"dec3": bytes([0x03, 0xC1]) + plain[2:]}, 6, 48000) is None  # two independent substreams
    assert ma.entry_info(b"fLaC", {}, 2, 48000) is None


def test_a_track_the_donor_lacks_takes_its_first_sound_track_not_silence():
    orig = {1: {"ordinal": 0, "lang": "eng"}, 2: {"ordinal": 1, "lang": "eng"}}  # main + commentary
    donor = [{"codec_type": "video"}, {"codec_type": "audio", "codec_name": "ac3", "tags": {"language": "eng"}}]
    assert ma.donor_streams(orig, donor) == {1: (0, "ac3"), 2: (0, "ac3")}
    assert ma.donor_streams(orig, [{"codec_type": "video"}]) == {}


# ---------------------------------------------------------------- E-AC-3 (audio only: no video is encoded here)

def _ffm(*a):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *a], check=True, timeout=120)


@pytest.fixture(scope="module")
def eac3_mka(tmp_path_factory):
    d = tmp_path_factory.mktemp("eac3")
    out = {}
    for name, f in (("a", 440), ("b", 660)):  # two sounds, the same 5.1 layout and 384 kb/s (1536-byte frames)
        out[name] = str(d / (name + ".mka"))
        _ffm("-f", "lavfi", "-i", "sine=f=%d:r=48000" % f, "-t", "4", "-ac", "6", "-c:a", "eac3", "-b:a", "384k", out[name])
    out["flac"] = str(d / "c.mka")
    _ffm("-f", "lavfi", "-i", "sine=f=330:r=48000", "-t", "4", "-ac", "6", "-c:a", "flac", out["flac"])
    return out


def test_packets_read_from_a_seek_keep_the_files_own_times(eac3_mka):
    full = ma.read_packets(eac3_mka["a"], 0)
    part = ma.read_packets(eac3_mka["a"], 0, 2.0, 10)
    assert len(part) == 10 and part[0][0] <= 2.0 + 0.032
    by_time = {round(p, 3): d for p, d in full}
    assert all(by_time.get(round(p, 3)) == d for p, d in part)  # the same packets at the same times as a read from 0


def test_eac3_probe_shows_which_sizes_the_encoder_can_write():
    info = dict(key="eac3", ch=6, rate=48000)
    assert ma.provable(info, [1536] * 100) and ma.provable(dict(info, key="ac3"), [3])
    assert not ma.provable(info, [1537]) and not ma.provable(info, [1536, 1538, 1540, 1542, 1544])  # odd size; too many sizes


def test_eac3_make_lands_every_frame_on_the_size_and_decodes(eac3_mka):
    info = dict(key="eac3", ch=6, rate=48000, spf=1536)
    fr = ma.make("eac3", info, eac3_mka["flac"], 0, 0.5, [1536] * 20, {})
    assert [len(f) for f in fr] == [1536] * 20
    raw = eac3_mka["flac"] + ".eac3"
    open(raw, "wb").write(b"".join(fr))
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", raw, "-f", "null", "-"], capture_output=True, timeout=60)
    assert r.returncode == 0 and not r.stderr


def test_eac3_encode_keeps_the_sound_where_it_was(tmp_path):
    src = str(tmp_path / "click.mka")  # a click at 0.5 s, mono
    _ffm("-f", "lavfi", "-i", "aevalsrc=if(eq(n\\,24000)\\,1\\,0):s=48000:d=2", "-c:a", "flac", src)
    fr = ma.make("eac3", dict(key="eac3", ch=1, rate=48000, spf=1536), src, 0, 0.0, [768] * 30, {})  # 192 kb/s mono
    raw = str(tmp_path / "c.eac3")
    open(raw, "wb").write(b"".join(fr))
    pcm = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", raw, "-f", "s16le", "-ac", "1", "-"], capture_output=True, timeout=60).stdout
    v = [int.from_bytes(pcm[i:i + 2], "little", signed=True) for i in range(0, len(pcm) - 1, 2)]
    peak = max(range(len(v)), key=lambda i: abs(v[i]))
    assert abs(peak - 24000) <= 64, peak  # the encoder's 256-sample delay is undone, a coded click only smears


def _track(pk, rate=48000, **kw):
    n = len(pk)
    return dict(dict(key="eac3", ch=6, rate=rate, spf=1536, joc=False, dep=False), **kw, sizes=[len(d) for _p, d in pk], offs=[1000 + 2000 * i for i in range(n)],
                dts=[i * 1536 for i in range(n)], timescale=rate, spf_ticks=1536, clk=pk[0][0], lang="eng")


def _stretch(src, t, lo, hi, donor):
    pk = ma.read_packets(src, 0)
    keep = {t["offs"][i]: (t["sizes"][i], ma.hash8(pk[i][1])) for i in range(lo, hi)}
    S = types.SimpleNamespace(
        orig=types.SimpleNamespace(atracks={1: t}, _read=lambda o, n: pk[t["offs"].index(o)][1]), kept=types.SimpleNamespace(hashes=keep),
        rep={}, donor_audio={1: (0, "eac3" if donor != "flac" else "flac")}, voff_a=0.0, repl=donor_path[donor])
    return S, pk


donor_path = {}


def test_eac3_rebuild_copies_identical_frames_and_encodes_a_foreign_donor(eac3_mka):
    donor_path.update(eac3_mka)
    t = _track(ma.read_packets(eac3_mka["a"], 0))
    for donor in ("a", "flac"):
        S, pk = _stretch(eac3_mka["a"], t, 20, 60, donor)
        out = ma.rebuild(S, 0, 10 ** 9)
        assert sorted(out) == t["offs"][20:60] and all(len(out[t["offs"][i]]) == 1536 for i in range(20, 60))
        r = S.rep["audio"]["1"]
        assert (r["copied"], r["silent"]) == ((40, 0) if donor == "a" else (0, 0))
        if donor == "a":
            assert all(out[t["offs"][i]] == pk[i][1] for i in range(20, 60))


def test_eac3_rebuild_refuses_without_a_donor_sound_track(eac3_mka):
    donor_path.update(eac3_mka)
    t = _track(ma.read_packets(eac3_mka["a"], 0))
    S, _pk = _stretch(eac3_mka["a"], t, 20, 30, "a")
    S.donor_audio = {}
    with pytest.raises(ma.sx.Refuse):
        ma.rebuild(S, 0, 10 ** 9)


def test_eac3_dependent_track_takes_the_donors_frames_else_the_core_and_says_so(eac3_mka):
    donor_path.update(eac3_mka)
    t = _track(ma.read_packets(eac3_mka["a"], 0), dep=True)
    S, _pk = _stretch(eac3_mka["a"], t, 20, 60, "b")  # another sound of the same layout: no hash matches, the frames are copied
    donor = ma.read_packets(eac3_mka["b"], 0)
    out = ma.rebuild(S, 0, 10 ** 9)
    assert [out[t["offs"][i]] for i in range(20, 60)] == [donor[i][1] for i in range(20, 60)]
    assert S.rep["audio"]["1"]["framed"] == 40 and "loses" not in S.rep["audio"]["1"]
    S, _pk = _stretch(eac3_mka["a"], t, 20, 60, "flac")  # a donor of no layout to copy: the 5.1 core is encoded
    ma.rebuild(S, 0, 10 ** 9)
    r = S.rep["audio"]["1"]
    assert r["cored"] == 40 and "7.1" in r["loses"]


def test_copy_frames_wants_the_size_the_layout_and_the_time():
    def fr(sz):
        w = sz // 2 - 1
        return b"\x0b\x77" + bytes([w >> 8, w & 255, 0x3F]) + bytes(sz - 5)
    pk = [(0.032 * i, fr(100)) for i in range(10)]
    fp = ma._fp(pk[0][1])
    assert ma.copy_frames(pk, [0.1, 0.132], [100, 100], 0.032, fp) == [pk[3][1], pk[4][1]]
    assert ma.copy_frames(pk, [0.1, 0.132], [100, 102], 0.032, fp) is None  # a size that differs
    assert ma.copy_frames(pk, [0.1, 0.2], [100, 100], 0.032, fp) is None  # the second over half a frame off its time
    assert ma.copy_frames(pk, [0.1], [100], 0.032, ma._fp(fr(102))) is None  # another layout
    assert ma.copy_frames(pk, [0.3, 0.332, 0.364], [100] * 3, 0.032, fp) is None  # the donor ends first
