"""mp4stitch: frame types and coded order, access-unit split, filler, the y4m relay. Pure Python, no ffmpeg."""
import contextlib
import io
import os
import threading
import shutil
import subprocess
import sys
import time
from fractions import Fraction
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from tiering.offload import mp4stitch as m4  # noqa: E402
from tiering.offload import stitch as st  # noqa: E402
from tiering.offload import subkeep  # noqa: E402


def _lay(cts, sync=(0,)):
    return SimpleNamespace(cts=list(cts), syncset=set(sync))


def test_pyramid_order_x264_makes_is_typed_and_accepted():
    # decode order I0 P4 B2 b1 b3: the run of rising ranks after P4 is the referenced B, the rest b
    lay = _lay([0, 4, 2, 1, 3])
    D = list(range(5))
    rank, ty = m4.frame_types(lay, D)
    assert ty == {0: "I", 4: "P", 2: "B", 1: "b", 3: "b"}
    assert m4.coded_order_ok(lay, D, rank, ty) and m4._longest_run(ty) == 3


def test_an_order_the_encoders_cannot_make_is_refused():
    # I0 P4 B2 b3 b1: x264 codes the b's in display order (1 before 3)
    lay = _lay([0, 4, 2, 3, 1])
    D = list(range(5))
    rank, ty = m4.frame_types(lay, D)
    assert not m4.coded_order_ok(lay, D, rank, ty)


def test_access_units_split_on_delimiters_and_drop_sei():
    sc = b"\x00\x00\x00\x01"
    aud, sps, pps, sei, idr, sl = b"\x09\xf0", b"\x67\x64\x00\x28", b"\x68\xee", b"\x06\x05\x01", b"\x65\x88", b"\x41\x9a"
    es = sc + aud + sc + sps + sc + pps + sc + sei + sc + idr + sc + aud + sc + sl
    aus = m4._split_aus(es, m4.AVC)
    assert [(a[0], a[1]) for a in aus] == [([sps, pps], [idr]), ([], [sl])]
    assert aus[0][2] == 0 and es[aus[1][2]:].startswith(sc + aud)


@pytest.mark.parametrize("codec", [m4.AVC, m4.HEVC])
def test_filler_is_exactly_its_size(codec):
    for f in (m4.FILL_MIN[codec], 100, 5000):
        b = m4._filler(codec, f)
        assert len(b) == f and int.from_bytes(b[:4], "big") == f - 4 and b.endswith(b"\x80")
        assert m4._ps_type(codec, b[4:]) == (12 if codec == m4.AVC else 38)


def test_relay_freezes_and_greys_frames():
    hdr = b"YUV4MPEG2 W2 H2 F24:1 C420jpeg\n"
    frames = [bytes([i]) * 6 for i in (10, 20, 30, 40)]
    src = io.BytesIO(hdr + b"".join(b"FRAME\n" + f for f in frames))
    dst = io.BytesIO()
    m4._relay(src, dst, 4, {2: 1, 3: 1}, {1}, 1)
    out = dst.getvalue()[len(hdr):].split(b"FRAME\n")[1:]
    assert out == [frames[0], b"\x80" * 6, b"\x80" * 6, b"\x80" * 6]  # 1 is grey, so are the frames frozen to it
    src.seek(0)
    with pytest.raises(st.ToolError):
        m4._relay(src, io.BytesIO(), 5, {}, set(), 1)  # the decode gave fewer frames than asked


def test_relay_pick_list_repeats_and_skips_frames():
    hdr = b"YUV4MPEG2 W2 H2 F24:1 C420jpeg\n"
    frames = [bytes([i]) * 6 for i in (10, 20, 30, 40, 50)]
    mk = lambda: io.BytesIO(hdr + b"".join(b"FRAME\n" + f for f in frames))  # noqa: E731
    dst = io.BytesIO()
    m4._relay(mk(), dst, 5, {3: 2}, {4}, 1, [0, 0, 2, 3, 4])  # frame 1 skipped, frame 0 repeated
    out = dst.getvalue()[len(hdr):].split(b"FRAME\n")[1:]
    assert out == [frames[0], frames[0], frames[2], frames[2], b"\x80" * 6]  # rank 3 frozen to rank 2, rank 4 grey
    dst = io.BytesIO()
    m4._relay(mk(), dst, 3, {1: 0}, {0}, 1, [0, 0, 0])  # a repeat after a grey or frozen rank is the decoded frame
    assert dst.getvalue()[len(hdr):].split(b"FRAME\n")[1:] == [b"\x80" * 6, b"\x80" * 6, frames[0]]
    with pytest.raises(st.ToolError):
        m4._relay(mk(), io.BytesIO(), 3, {}, set(), 1, [0, 2, 5])  # frame 5 is past the end


def test_pick_frames_identity_for_even_gop_and_nearest_for_vfr():
    fr = 24000 / 1001
    assert m4._pick_frames([r / fr for r in range(6)], fr) == list(range(6))
    # 1001/24000 steps, then 1001/30000: the faster stretch's frames fall nearer to every frame of the 24 decode
    T, t = [], 0.0
    for d in [1001 / 24000] * 3 + [1001 / 30000] * 3:
        T.append(t)
        t += d
    k = m4._pick_frames(T, fr)
    assert k[:3] == [0, 1, 2] and k == sorted(k) and k[-1] == round((T[-1] - T[0]) * fr)


def _dts_lay(steps):
    dts = [0]
    for d in steps:
        dts.append(dts[-1] + d)
    return SimpleNamespace(dts=dts, offs=list(dts))


def test_vfr_is_not_refused_but_non_increasing_decode_times_are():
    vfr = _dts_lay([1001] * 50 + [800] * 50)
    assert m4._is_vfr(vfr) and m4._timing_why(vfr) is None
    assert not m4._is_vfr(_dts_lay([1001] * 100))
    assert m4._timing_why(_dts_lay([1001] * 50 + [0] + [1001] * 49)) == "decode times that do not increase"


def test_open_layout_sends_mp4_to_mp4stitch(tmp_path):
    p = tmp_path / "a.mp4"
    p.write_bytes(b"\0\0\0\x18ftypisom" + b"\0" * 64)
    with pytest.raises(st.Unsupported, match="moov"):
        st.open_layout(str(p))
    assert st.rebuild_blockers(str(p)).startswith("mp4 stitch cannot read")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg with libx265")
def test_dolby_vision_sample_entry_is_rebuilt_like_hvc1(tmp_path):
    p = tmp_path / "a.mp4"
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=128x72:rate=25", "-frames:v", "150",
                        "-pix_fmt", "yuv420p10le", "-c:v", "libx265", "-x265-params", "keyint=25:min-keyint=25:bframes=0:log-level=none",
                        "-tag:v", "hvc1", "-y", str(p)], capture_output=True)
    if r.returncode:
        pytest.skip("no libx265")
    assert st.rebuild_blockers(str(p)) is None
    b = p.read_bytes()
    assert b.count(b"hvc1") == 1
    dv = tmp_path / "dv.mp4"
    # same layout; the sample entry's size is unchanged by the fourcc swap, and a dvcC child is not read by the parser
    dv.write_bytes(b.replace(b"hvc1", b"dvh1"))
    lay = m4.Mp4Layout(str(dv))
    assert lay.tracks[lay.vtrack]["codec"] == m4.HEVC and lay.tracks[lay.vtrack]["private"]
    lay.f.close()
    assert st.rebuild_blockers(str(dv)) is None
    dv.write_bytes(b.replace(b"hvc1", b"dvhe"))
    assert st.rebuild_blockers(str(dv)) is None


def _sps(frame=1, matrix=False, full=None):
    """a High profile H.264 SPS NAL. frame 0: frame_mbs_only_flag 0 with MBAFF. matrix: a scaling matrix before
    it. full: a VUI whose video signal type carries this full range flag"""
    ue0, ue1 = (1, 1), (2, 3)
    f = [ue0, ue1, ue0, ue0, (0, 1)]  # id 0, 4:2:0, 8-bit luma and chroma, no bypass
    f += [(1, 1), (1, 1), (17, 9)] + [(0, 1)] * 7 if matrix else [(0, 1)]  # list 0 alone; its first delta (-8) ends it
    f += [ue0, (3, 3), ue1, (0, 1), ue1, ue1]  # frame numbers, order count type 2, 1 reference, no gaps, 2x2 macroblocks
    f += [(1, 1)] if frame else [(0, 1), (1, 1)]
    f += [(1, 1), (0, 1)]  # direct 8x8, no crop
    f += [(0, 1)] if full is None else [(1, 1), (0, 1), (0, 1), (1, 1), (5, 3), (full, 1)] + [(0, 1)] * 7
    s = "".join(format(v, "0%db" % n) for v, n in f) + "1"
    s += "0" * (-len(s) % 8)
    body = bytes(int(s[i:i + 8], 2) for i in range(0, len(s), 8))
    assert b"\0\0" not in body  # nothing an encoder would have had to escape
    return bytes([0x67, 100, 0, 40]) + body


def _gate(monkeypatch, sps):
    """blockers' answer for an avc1 MP4 whose sample entry holds this SPS. The stand-in has no samples: a stream
    that passes every header check ends at "too few samples"."""
    avcc = bytes([1, 100, 0, 40, 0xFF, 0xE1]) + len(sps).to_bytes(2, "big") + sps + b"\x01\x00\x04\x68\xce\x38\x80"
    lay = SimpleNamespace(tracks={1: dict(codec=m4.AVC, entries=1, private=avcc, dv=None)}, vtrack=1, offs=[], sync=[],
                          f=SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(m4, "Mp4Layout", lambda path: lay)
    return m4.blockers("x.mp4")


def test_an_interlaced_h264_mp4_stays_local(monkeypatch):
    # the rebuild writes progressive frames under its own SPS and marks nothing interlaced: a player that
    # deinterlaces by the stream's flags would show the rebuilt stretch combed
    assert _gate(monkeypatch, _sps()) == _gate(monkeypatch, _sps(matrix=True)) == "too few samples or sync samples"
    for matrix in (False, True):  # the flag is read behind a scaling matrix too
        assert _gate(monkeypatch, _sps(frame=0, matrix=matrix)).startswith("interlaced H.264")


def test_a_full_range_h264_mp4_stays_local(monkeypatch):
    # ffmpeg decodes it as yuvj420p, which the rebuild's plan refuses: the gate has to say so before the offload
    assert _gate(monkeypatch, _sps(full=0)) == "too few samples or sync samples"
    for matrix in (False, True):
        assert _gate(monkeypatch, _sps(full=1, matrix=matrix)).startswith("full-range 8-bit video")
    assert st.h264_sps_info(_sps(full=1))["full_range"] == 1 and st.h264_sps_info(_sps())["full_range"] == 0


def test_an_h264_sps_not_read_to_its_end_stays_local(monkeypatch):
    # its VUI cut before the full range flag: that flag would read as its default 0, and ffmpeg's yuvj420p would
    # refuse the rebuild mid-play
    cut = _sps(full=1)[:8]
    assert "reorder" not in st.h264_sps_info(cut, lists=True)
    assert _gate(monkeypatch, cut).startswith("an H.264 SPS this cannot read to its end")
    assert _gate(monkeypatch, _sps()[:5]).startswith("an H.264 SPS this cannot read to its end")  # before frame_mbs_only


def test_an_hevc_sps_read_only_up_to_scaling_lists_or_pcm_stays_local(monkeypatch):
    # hevc_sps_fields stops there: field_seq and full_range are missing, not 0
    sps = bytes([33 << 1, 1, 1])
    hvcc = bytes(21) + b"\x0f\x01\xa1\x00\x01" + len(sps).to_bytes(2, "big") + sps
    lay = SimpleNamespace(tracks={1: dict(codec=m4.HEVC, entries=1, private=hvcc, dv=None)}, vtrack=1, offs=[], sync=[],
                          f=SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(m4, "Mp4Layout", lambda path: lay)
    for stop, want in ((None, "too few samples"), ("PCM", "HEVC PCM:"), ("scaling list data in the SPS", "HEVC scaling list")):
        f = dict(chroma_format_idc=1, bit_depth_luma=8, **({"stop": stop} if stop else {}))
        monkeypatch.setattr(st, "hevc_sps_fields", lambda sps, f=f: f)
        assert m4.blockers("x.mp4").startswith(want)


def test_a_scaling_matrix_is_read_past_only_when_asked():
    assert "frame_mbs_only" not in st.h264_sps_info(_sps(frame=0, matrix=True))  # a rewrite under this SPS stays refused
    f = st.h264_sps_info(_sps(frame=0, matrix=True), lists=True)
    assert (f["frame_mbs_only"], f["mbaff"], f["poc_type"], f["ref"]) == (0, 1, 2, 1)
    assert st.h264_sps_info(_sps(frame=0))["frame_mbs_only"] == 0


# ---------------------------------------------------------------- a real rebuild of an open-GOP MP4

NEED_ENC = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("x265")), reason="needs ffmpeg and the x265 command line")
NEED_FF = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg with libx264 and libx265")
SRC = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=192x108:rate=24:duration=12", "-y"]
HEVC_OG = ["-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1", "-x265-params",
           "open-gop=1:keyint=48:min-keyint=24:bframes=4:scenecut=0:crf=14:log-level=none"]
AVC_OG = ["-c:v", "libx264", "-crf", "14", "-x264-params", "open-gop=1:keyint=48:min-keyint=24:bframes=3:scenecut=0"]


def _fixture(tmp, args):
    orig, repl = tmp / "o.mp4", tmp / "r.mkv"
    r = subprocess.run(SRC + args + [str(orig)], capture_output=True)
    if r.returncode:
        pytest.skip("encoder missing: %s" % r.stderr[-100:])
    subprocess.run(SRC + ["-c:v", "ffv1", str(repl)], check=True)
    return orig, repl


def _frames(path):
    """{pts: md5} of every picture ffmpeg decodes, and its error output"""
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:v:0", "-f", "framemd5", "-"],
                       capture_output=True, text=True)
    fr = {}
    for ln in r.stdout.splitlines():
        if ln and not ln.startswith("#"):
            f = [x.strip() for x in ln.split(",")]
            fr[int(f[2])] = f[5]
    return fr, r.stderr


def _kept(tmp, data, m, lo, hi):
    """what a KeepTap keeps for [lo, hi): every byte but the video samples'"""
    runs, at, fo, out = [], lo, 0, b""
    for o, n in m4.keep_spans(str(tmp / "o.mp4"), lo, hi) + [(hi, 0)]:
        if o > at:
            runs.append((at, o - at, fo))
            out += data[at:o]
            fo += o - at
        at = o + n
    (tmp / "k").write_bytes(out)
    return subkeep.Kept(str(tmp / "k"), lo, hi, runs)


def _rebuild(tmp, monkeypatch, args, g0=2, g1=5):
    """(the rebuilt file's bytes, the original's, the plan, [lo, hi) of the stretch) after the module's own plan and build_chunk
    rebuilt the GOPs g0..g1-1 of the original from a replacement of the same picture, and the plan's patch at B went in"""
    orig, repl = _fixture(tmp, args)
    monkeypatch.setattr(st, "find_offset", lambda *a: 0.0)
    monkeypatch.setattr(st, "video_align", lambda *a, **k: (0.0, 1.0))
    data = orig.read_bytes()
    m = m4.Mp4Layout(str(orig))
    try:
        lo, hi = m.offs[m.sync[g0]], m.offs[m.sync[g1]]
        a = SimpleNamespace(orig=str(orig), repl=str(repl), at=lo, to=hi, subs=_kept(tmp, data, m, lo, hi))
    finally:
        m.f.close()
    S = m4.plan(a, {}, str(tmp / "w"))
    out = bytearray(data)
    try:
        for c in range(len(S.chunks)):
            pos, blob, _reps = m4.build_chunk(S, c)
            out[pos:pos + len(blob)] = blob
        for o, v in S.bpatch:
            out[S.nxt[0] + o] = v
    finally:
        S.orig.f.close()
    return bytes(out), data, S, (lo, hi)


@NEED_FF
def test_hevc_open_gop_is_refused_while_the_switch_is_off(tmp_path, monkeypatch):
    monkeypatch.setattr(m4, "OPEN_GOP", False)
    assert st.rebuild_blockers(str(_fixture(tmp_path, HEVC_OG)[0])) == "leading frames (open GOP)"


@NEED_ENC
def test_hevc_open_gop_stretch_is_rebuilt_with_the_rasl_after_it_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(m4, "OPEN_GOP", True)
    assert st.rebuild_blockers(str(_fixture(tmp_path, HEVC_OG)[0])) is None
    out, data, S, (lo, hi) = _rebuild(tmp_path, monkeypatch, HEVC_OG)
    reb = tmp_path / "rebuilt.mp4"
    reb.write_bytes(out)
    o, _ = _frames(tmp_path / "o.mp4")
    r, err = _frames(reb)
    assert err == ""  # a clean decode at -v error
    m = m4.Mp4Layout(str(tmp_path / "o.mp4"))
    try:
        ia, ib = m.index_at(lo), m.index_at(hi)
        shown = {m.cts[i] for i in range(ia, ib)}
        held = {m.cts[i] for i in range(ib + 1, ib + 1 + m4._lead_after(m, ib))}
        assert m4._lead_after(m, ia) > 0  # the stretch opens on a CRA with leading pictures: rebuilt as RADL
    finally:
        m.f.close()
    fr, base = m.timescale // 24, min(m.cts)  # ffmpeg counts in frames from the first picture
    held = {(t - base) // fr + min(o) for t in held}
    shown = {(t - base) // fr + min(o) for t in shown}
    assert 0 < len(held) <= m4.MAX_HELD and set(o) - set(r) == held and set(r) <= set(o)  # k pictures skipped, none else
    assert shown - held == shown and len(r) == len(o) - len(held)
    for t in set(r) - shown:  # every picture outside the stretch decodes to the same bytes
        assert r[t] == o[t], t
    assert sum(1 for t in shown if r[t] != o[t]) > 0  # the stretch really was re-encoded
    # every byte outside the stretch is the original's but the BLA patch
    patch = {S.nxt[0] + k: v for k, v in S.bpatch}
    assert patch and all(out[i] == data[i] or patch.get(i) == out[i] for i in range(len(out)) if not lo <= i < hi)
    assert [i for i in range(len(out)) if not lo <= i < hi and out[i] != data[i]] == sorted(patch)
    assert len(out) == len(data)


@NEED_FF
def test_a_stretch_end_with_more_skipped_pictures_than_the_cap_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(m4, "OPEN_GOP", True)
    orig, _ = _fixture(tmp_path, HEVC_OG)
    assert st.rebuild_blockers(str(orig)) is None
    monkeypatch.setattr(m4, "MAX_HELD", 0)
    assert "leading pictures after the stretch would be skipped" in st.rebuild_blockers(str(orig))
    with pytest.raises(st.OrigRefuse, match=r"\d+ leading pictures after the stretch"):
        _rebuild(tmp_path, monkeypatch, HEVC_OG)


@NEED_FF
def test_h264_open_gop_is_still_refused_with_its_reason(tmp_path):
    # leading B pictures after a non-IDR I refer to pictures the rebuilt GOP before lacks: such a sync sample starts no GOP,
    # so this 12 s file has no second GOP start left to rebuild between
    orig, _ = _fixture(tmp_path, AVC_OG)
    assert st.rebuild_blockers(str(orig)) == "too few samples or sync samples"


def test_h264_sync_samples_the_frames_around_cross_stay_inside_the_gop_before_them():
    # sync 4 has leading pictures (an open GOP's non-IDR I): no start; sync 7 has none: a start
    assert m4._closed_syncs([0, 3, 1, 2, 6, 4, 5, 7, 10, 8, 9], [0, 4, 7]) == [0, 7]
    # a picture decoded before sync 3 shows after it (the overlap of a splice, as in a Sistas episode): no start; 5 is
    assert m4._closed_syncs([0, 3, 1, 2, 4, 5, 6], [0, 3, 5]) == [0, 5]
    assert m4._closed_syncs([0, 2, 1, 3, 4, 6, 5, 7, 8], [0, 4, 7]) == [0, 4, 7]  # nothing crosses: every sync sample starts a GOP


def test_nal_types_tolerates_zero_padding_but_not_a_unit_running_past_its_sample():
    def lay(data):
        return SimpleNamespace(tracks={0: {"codec": m4.AVC}}, vtrack=0, offs=[0], sizes=[len(data)], _read=lambda o, n: data[o:o + n])
    nal = (6).to_bytes(4, "big") + b"\x65" + b"\x11" * 5
    assert m4._nal_types(lay(nal + nal + b"\0" * 9), 0) == [5, 5]
    with pytest.raises(ValueError, match="runs past"):
        m4._nal_types(lay(nal + b"\0\0\0\0\x01\x02\x03"), 0)
    with pytest.raises(ValueError, match="runs past"):
        m4._nal_types(lay(nal[:-2]), 0)


def test_nal_types_reads_a_one_byte_h264_unit_but_not_a_one_byte_hevc_one():
    def lay(codec, data):
        return SimpleNamespace(tracks={0: {"codec": codec}}, vtrack=0, offs=[0], sizes=[len(data)], _read=lambda o, n: data[o:o + n])
    nal = (6).to_bytes(4, "big") + b"\x65" + b"\x11" * 5
    eos = (1).to_bytes(4, "big") + b"\x0a"  # H.264 end of sequence: a header byte and nothing else
    assert m4._nal_types(lay(m4.AVC, nal + eos), 0) == [5, 10]
    with pytest.raises(ValueError, match="runs past"):
        m4._nal_types(lay(m4.HEVC, nal + eos), 0)


def test_a_poc_type_2_encode_is_in_order_only_without_reordering(monkeypatch):
    # Quick Sync codes a no-B GOP with picture order count type 2 (no counts in the slice headers): output order is decode order
    monkeypatch.setattr(st, "h264_sps_info", lambda sps: {"poc_type": 2, "frame_mbs_only": 1})
    aus = [([b"\x67"], [b"\x65"], 0)]
    assert m4._order_why(aus, m4.AVC, ["I"], [0, 1, 2], 0) is None
    assert "no frame order counts" in m4._order_why(aus, m4.AVC, ["I"], [0, 2, 1], 0)
    assert "no frame order counts" in m4._order_why(aus, m4.AVC, ["I"], [0, 1, 2], 2)


def test_a_sync_sample_inside_a_gop_is_a_non_idr_i_in_the_frame_list(monkeypatch):
    cts = [0, 3, 1, 2, 6, 4, 5, 7]  # the sync sample 4 is shown after everything before it: an anchor
    D = list(range(8))
    rank, ty = m4.frame_types(_lay(cts, sync=(0, 4)), D)
    lst = m4._qsv_list(D, rank, ty, {r: 20 for r in range(8)}, list(range(8)))
    assert [x.split()[1] for x in lst] == ["I", "P", "B", "b", "i", "B", "b", "P"]
    # without qsvenc ffmpeg's encoder cannot place it; with qsvenc the GOP passes
    g = SimpleNamespace(cts=cts, offs=cts, sync=[0], syncset={0, 4})
    monkeypatch.setattr(m4.shutil, "which", lambda name: None)
    assert "sync sample inside the GOP" in m4._gpu_gop_why(g, 0)
    monkeypatch.setattr(m4.shutil, "which", lambda name: "/usr/local/bin/" + name)
    assert m4._gpu_gop_why(g, 0) is None


def test_an_encoder_hung_after_its_last_frame_fails_the_encode_and_does_not_stall(tmp_path, monkeypatch):
    monkeypatch.setattr(m4, "ENC_DRAIN_S", 1)
    dec = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'YUV4MPEG2 W2 H2 F25:1 C420\\nFRAME\\n' + bytes(6))"]
    enc = [sys.executable, "-c", "import sys, time; sys.stdin.buffer.read(); time.sleep(600)"]
    with pytest.raises(st.ToolError, match="still running 1 s after its last frame"):
        m4._run_pair(dec, enc, 1, {}, set(), 1, str(tmp_path / "err"))


def test_a_decoder_is_ended_when_its_encoder_cannot_start(tmp_path, monkeypatch):
    real, made = subprocess.Popen, []

    def popen(cmd, **kw):
        made.append(real(cmd, **kw))
        return made[-1]
    monkeypatch.setattr(m4.subprocess, "Popen", popen)
    with pytest.raises(OSError):
        m4._run_pair([sys.executable, "-c", "import time; time.sleep(60)"], [str(tmp_path / "no-encoder")], 1, {}, set(), 1, str(tmp_path / "err"))
    assert len(made) == 1 and made[0].returncode is not None  # killed and waited for, not left running


def test_a_hung_decode_or_gpu_encode_tool_fails_the_step_and_does_not_stall(tmp_path, monkeypatch):
    monkeypatch.setattr(m4, "RUN_S", 1)
    hang = [sys.executable, "-c", "import time; time.sleep(20)"]
    t0 = time.monotonic()
    with pytest.raises(st.ToolError, match="still running after 1 s"):  # qsvenc, or a spool's decode
        m4._run_one(hang, str(tmp_path / "e"))
    with pytest.raises(st.ToolError, match="still running after 1 s"):  # a decoder that never writes a picture
        m4._run_pair(hang, [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"], 1, {}, set(), 1, str(tmp_path / "err"))
    dec = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'YUV4MPEG2 W2 H2 F25:1 C420\\n' + (b'FRAME\\n' + bytes(6)) * 40000)"]
    with pytest.raises(st.ToolError, match="still running after 1 s"):  # an encoder that never reads one
        m4._run_pair(dec, hang, 40000, {}, set(), 1, str(tmp_path / "err"))
    assert time.monotonic() - t0 < 15


def test_a_hung_tool_run_with_a_timeout_fails_instead_of_stalling():
    with pytest.raises(st.ToolError, match="still running after 1 s"):
        st.run([sys.executable, "-c", "import time; time.sleep(600)"], timeout=1)


def _fit_gop(tmp_path, monkeypatch, slots, base, div=36, refs=None, rdiv=6, seen=None, wpp=0, last=None):
    """_encode_gop on a fake encoder: 9 frames I0 b1 B2 b3 P4 b5 B6 b7 P8 (decode order I0 P4 B2 b1 b3 P8 B6 b5 b7),
    each frame's sample `base[rank] * 2 ** (-(qp - 26) / div)` bytes, a frozen one 6; slots in decode order. refs
    {rank: [ranks]}: a frame also grows `2 ** ((qp - 26) / rdiv)` with each reference's QP (a softer reference costs bytes);
    seen, a list, gets each encode's {rank: qp}; wpp: bytes every frame costs while wavefronts are on (not tight); last {rank: size}: those frames' sample size at the last allowed encode"""
    ranks = [0, 4, 2, 1, 3, 8, 6, 5, 7]
    lay = SimpleNamespace(cts=[r * 1000 for r in ranks], syncset={0}, sizes=list(slots), timescale=24000)
    S = SimpleNamespace(ivs=[{"s": 0, "e": 9}], orig=lay, vt={"codec": m4.AVC}, lock=threading.Lock(), qp_seed={},
                        clk=0, voff=0, fr_r=24, vfr=False, work=str(tmp_path), v={"pix_fmt": "yuv420p", "w": 16, "h": 16}, orig_ps=[], pid=None, share_x=[], keep_ps=b"",
                        gpu=False)
    monkeypatch.setattr(m4, "_dec_cmd", lambda *a, **k: [])
    monkeypatch.setattr(m4, "_enc_cmd", lambda S, qpf, es, bf, lead=0, keyint=-1, tight=False: [qpf, es, tight])
    monkeypatch.setattr(m4, "_display_seq", lambda es, aus: [ranks.index(r) for r in range(9)])

    calls = []

    def run_pair(dec, enc, n, frozen, grey, bps, err, pick=None, pre=0):
        qp = {int(x.split()[0]): int(x.split()[2]) for x in open(enc[0])}
        if seen is not None:
            seen.append(qp)
        calls.append(1)
        with open(enc[1], "wb") as f:
            for r in ranks:
                grow = 2 ** sum((qp[x] - 26) / rdiv for x in (refs or {}).get(r, ()))
                size = (6 if r in frozen else round(base[r] * 2 ** (-(qp[r] - 26) / div) * grow)) + (0 if enc[2] else wpp)
                if last and len(calls) == m4.HARD_PASSES and r in last:
                    size = last[r]
                f.write(b"\0\0\0\1\x09\xf0\0\0\0\1" + (b"\x25" if r == 0 else b"\x21") + b"\x11" * max(1, size - 5))
    monkeypatch.setattr(m4, "_run_pair", run_pair)
    out, rep = m4._encode_gop(S, 0)
    assert [len(b) for b in out] == list(slots)
    return out, rep


def test_a_plain_b_too_big_for_its_slot_is_dropped_and_freezes_nothing(tmp_path, monkeypatch):
    # b1 (decode index 3) has an 8-byte slot: no picture fits; the old rule froze it, then the whole GOP after it
    out, rep = _fit_gop(tmp_path, monkeypatch, [200, 200, 200, 8, 200, 200, 200, 200, 200], [50] * 9)
    assert rep["frozen"] == 0 and rep["dropped"] == 1
    assert out[3] == m4._filler(m4.AVC, 8)  # no all-skip picture fits 8 bytes either: filler only, as before it existed
    assert all(out[j][4:5] in (b"\x25", b"\x21") for j in range(9) if j != 3)


def test_a_dropped_plain_b_whose_skip_body_fits_its_slot_exactly_is_not_still_over(tmp_path, monkeypatch):
    # b1 grows past its 200-byte slot only at the last encode, where its all-skip body is exactly 200 bytes: that fits
    monkeypatch.setattr(m4, "HARD_PASSES", 2)
    monkeypatch.setattr(m4, "_skip_nal", lambda ps, nals, w, h: b"\x21" + b"\x11" * 195)  # 4 + 196 bytes
    base = [50] * 9
    base[4] = 230  # P4 is over at the first encode, so there is a last one
    out, rep = _fit_gop(tmp_path, monkeypatch, [200] * 9, base, last={1: 400})
    assert len(out[3]) == 200 and out[3][4:5] == b"\x21" and rep["skipped"] == 1


def test_a_frozen_frame_still_too_big_is_coded_without_wavefronts(tmp_path, monkeypatch):
    # lab 2037, 7dc30339: a frozen B at QP 51 took 100 bytes of its 96-byte slot; wavefronts cost a skip frame ~37 bytes
    base = [50] * 9
    base[2] = 1000
    out, rep = _fit_gop(tmp_path, monkeypatch, [200, 200, 20, 200, 200, 200, 200, 200, 200], base, wpp=30)
    assert rep["tight"] and rep["frozen"] >= 1


def test_a_p_under_late_qp_takes_a_bigger_jump_before_it_is_frozen(tmp_path, monkeypatch):
    # P4 shrinks slowly with QP and is still over at the fifth encode (QP 33): it fits at 36 instead of freezing 4 frames
    base = [50] * 9
    base[4] = 230
    out, rep = _fit_gop(tmp_path, monkeypatch, [200] * 9, base)
    assert rep["frozen"] == 0 and rep["dropped"] == 0 and rep["passes"] == 6


def test_frames_pushed_over_by_their_references_raise_late_are_fitted_without_freezing(tmp_path, monkeypatch):
    # lab 1815: each raise made the frames referring to the raised one bigger, so frames in their slots went over one after
    # another until the passes ran out and 179 frames froze; this ripple must still fit without freezing
    base = [50, 140, 150, 140, 185, 140, 150, 140, 185]
    refs = {4: [0], 8: [4], 2: [0, 4], 6: [4, 8], 1: [0, 2], 3: [2, 4], 5: [4, 6], 7: [6, 8]}
    out, rep = _fit_gop(tmp_path, monkeypatch, [200] * 9, base, div=10, refs=refs, rdiv=9)
    assert rep["frozen"] == 0 and rep["dropped"] == 0


def test_the_late_raise_leaves_the_i_and_frames_with_room_alone(tmp_path, monkeypatch):
    # lab 1836: the GOP-wide raise took the I to 16% of its slot and frames frozen on its picture no longer fit; only a P or
    # B near its slot is at risk of being pushed over, so only those rise with it
    base = [50] * 9
    base[4] = 230  # P4 is over until the sixth encode
    base[6] = 185  # B6 sits at 92% of its slot
    seen = []
    _fit_gop(tmp_path, monkeypatch, [200] * 9, base, seen=seen)
    assert len(seen) >= 5
    # seen[3] is the last encode before the late rules: early, frames under half their slot were lowered
    assert seen[-1][0] == seen[3][0]  # the I
    assert seen[-1][2] == seen[3][2] and seen[-1][1] == seen[3][1]  # B2 and b1, far under their slots
    assert seen[-1][6] > seen[3][6]  # B6, near its slot, rose with the late raise


def test_late_an_over_p_raises_the_anchors_after_it_even_with_room(tmp_path, monkeypatch):
    # lab 1853: late, only frames within 20% of their slot rose with the raise; anchors after an over P with more room
    # grew past their slots a pass later (they refer back through it) and 184 frames froze; lab 1859: they rise with it
    base = [50] * 9
    base[4] = 230  # P4 is over until the sixth encode
    seen = []
    _fit_gop(tmp_path, monkeypatch, [200] * 9, base, seen=seen)
    assert seen[4][8] == seen[3][8] + m4.LATE_BUMP  # P8, at a quarter of its slot, rose with P4 over in the first late pass
    assert seen[4][0] == seen[3][0]  # the I, before the over P, did not


def _zero_stub(tmp, monkeypatch, args, g0=2, g1=5):
    """(orig, repl, a) with the original's bytes of GOPs g0..g1-1 read as zeros after the first sample, as the stub
    of a stretch lost on every Usenet copy reads them live; the kept bytes are the intact file's"""
    orig, repl = _fixture(tmp, args)
    data = orig.read_bytes()
    m = m4.Mp4Layout(str(orig))
    try:
        lo, hi = m.offs[m.sync[g0]], m.offs[m.sync[g1]]
        kept = _kept(tmp, data, m, lo, hi)
        z0 = m.offs[m.sync[g0] + 1]
    finally:
        m.f.close()
    orig.write_bytes(data[:z0] + bytes(hi - z0) + data[hi:])
    return orig, repl, SimpleNamespace(orig=str(orig), repl=str(repl), at=lo, to=hi, subs=kept)



@NEED_ENC
def test_zeroed_stretch_of_the_stub_plans_with_a_release_of_another_size(tmp_path, monkeypatch):
    """smoke 1900: the stub reads a lost stretch as zeros. With a release of another size, donor_fit reads the
    original's keyframes before A (-skip_frame nokey); its decoder runs on into the zeros, and ffmpeg failed the
    whole call on its error rate (each zeroed sample an error, only a few keyframes decoded)"""
    monkeypatch.setattr(m4, "OPEN_GOP", True)
    monkeypatch.setattr(st, "find_offset", lambda *a: 0.0)
    monkeypatch.setattr(st, "video_align", lambda *a, **k: (0.0, 1.0))
    _o, _r, a = _zero_stub(tmp_path, monkeypatch, HEVC_OG)
    small = tmp_path / "small.mkv"
    subprocess.run(SRC + ["-vf", "scale=160:90", "-c:v", "ffv1", str(small)], check=True)
    a.repl = str(small)
    rep = {}
    S = m4.plan(a, rep, str(tmp_path / "w"))
    S.orig.f.close()
    assert rep["donor"]["size"] == [160, 90]


# ---------------------------------------------------------------- the rebuilt stretch decodes under the original's SPS

HEVC_CG = ["-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1", "-x265-params",
           "open-gop=0:keyint=48:min-keyint=24:bframes=4:scenecut=0:crf=14:log-level=none"]


def _stretch_nal_types(out, data, S, lo, hi):
    """NAL types of every video sample of [lo, hi) in the rebuilt file"""
    got = set()
    for o, n in zip(S.orig.offs, S.orig.sizes):
        if lo <= o < hi:
            p = o
            while p < o + n:
                ln = int.from_bytes(out[p:p + 4], "big")
                got.add((out[p + 4] >> 1) & 0x3F)
                p += 4 + ln
    return got


@NEED_ENC
def test_hevc_stretch_decodes_under_the_originals_sps_with_none_of_its_own(tmp_path, monkeypatch):
    out, data, S, (lo, hi) = _rebuild(tmp_path, monkeypatch, HEVC_CG)
    assert S.sps_shared is True
    assert not _stretch_nal_types(out, data, S, lo, hi) & {32, 33}
    reb = tmp_path / "rebuilt.mp4"
    reb.write_bytes(out)
    r, err = _frames(reb)
    assert err == "" and len(r) == len(_frames(tmp_path / "o.mp4")[0])


@NEED_ENC
def test_hevc_stretch_falls_back_to_its_own_sets_when_the_original_is_not_shareable(tmp_path, monkeypatch):
    # x265_match refuses this original: our own sets stay in band
    monkeypatch.setattr(m4.sx, "x265_match", lambda of: ([], "refused"))
    out, data, S, (lo, hi) = _rebuild(tmp_path, monkeypatch, HEVC_CG)
    assert S.sps_shared is False
    assert {32, 33} <= _stretch_nal_types(out, data, S, lo, hi)
    reb = tmp_path / "rebuilt.mp4"
    reb.write_bytes(out)
    assert _frames(reb)[1] == ""



def test_an_original_coded_bigger_than_it_shows_is_padded_where_its_crop_shows_it():
    of = {"chroma_format_idc": 1, "log2_min_cb": 4, "width": 1280, "height": 736, "conf_win": (0, 0, 0, 8)}
    assert m4._share_pad(of, 1280, 720) == (1280, 736, 0, 0)  # 627818a3: libx265 codes 720 rows, a multiple of 16
    assert m4._share_pad(dict(of, conf_win=(0, 0, 4, 4)), 1280, 720) == (1280, 736, 0, 8)
    assert m4._share_pad(dict(of, height=1088, conf_win=(0, 0, 0, 4)), 1280, 1080) is None  # libx265's own 1088
    assert m4._share_pad(of, 1280, 704) is None  # the crop shows another size
    assert m4._share_pad({"stop": "not HEVC"}, 1280, 720) is None


def test_libx265_pyramid_follows_the_originals_reorder_and_tight_drops_wavefronts():
    S = SimpleNamespace(vt={"codec": m4.HEVC}, preset="fast", flags=[], share_x=[], of={"reorder": 1})
    cmd = m4._enc_cmd(S, "q", "o", 3)
    assert "--no-b-pyramid" in cmd and "--b-pyramid" not in cmd and "--no-wpp" not in cmd
    S.of = {"reorder": 2}
    assert "--b-pyramid" in m4._enc_cmd(S, "q", "o", 3)
    S.of = {"stop": "not HEVC"}
    cmd = m4._enc_cmd(S, "q", "o", 3, tight=True)
    assert "--b-pyramid" in cmd and "--no-wpp" in cmd


@NEED_ENC
def test_hevc_original_coded_taller_than_it_shows_shares_its_sps(tmp_path, monkeypatch):
    """627818a3: coded 1280x736, the SPS cropping 16 rows, reorder 1. Our pictures padded to the coded size, and libx265
    without a B-pyramid, decode under the original's SPS"""
    raw = tmp_path / "o.hevc"
    r = subprocess.run(SRC + ["-vf", "pad=192:128", "-c:v", "libx265", "-x265-params",
                              "ctu=32:min-cu-size=16:bframes=3:b-pyramid=0:open-gop=0:keyint=48:min-keyint=24:scenecut=0:crf=14:"
                              "log-level=none", "-bsf:v", "hevc_metadata=crop_bottom=20", str(raw)], capture_output=True)
    if r.returncode:
        pytest.skip("encoder missing: %s" % r.stderr[-100:])
    args = ["-c:v", "copy", "-tag:v", "hvc1"]
    orig, repl = tmp_path / "o.mp4", tmp_path / "r.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-r", "24", "-i", str(raw), "-y"] + args + [str(orig)], check=True)
    subprocess.run(SRC + ["-c:v", "ffv1", str(repl)], check=True)
    monkeypatch.setattr(sys.modules[__name__], "_fixture", lambda tmp, a: (orig, repl))
    out, data, S, (lo, hi) = _rebuild(tmp_path, monkeypatch, args)
    assert S.of["height"] == 128 and S.of["conf_win"] == (0, 0, 0, 10) and S.of["reorder"] == 1
    assert S.pad == (192, 128, 0, 0)
    assert S.sps_shared is True, getattr(S, "share_why", None)
    assert not _stretch_nal_types(out, data, S, lo, hi) & {32, 33}
    reb = tmp_path / "rebuilt.mp4"
    reb.write_bytes(out)
    fr, err = _frames(reb)
    assert err == "" and len(fr) == len(_frames(orig)[0])


def test_with_cpu_encodes_off_an_mp4_rebuild_needs_the_gpu_to_decode_and_open_an_encoder(monkeypatch):
    monkeypatch.setenv("TIERING_CPU_ENCODE", "0")
    monkeypatch.setattr(st, "hw_dec", lambda: [])
    orig = SimpleNamespace(tracks={1: {"codec": m4.HEVC}}, vtrack=1, timescale=1000)
    with pytest.raises(st.OrigRefuse, match="no GPU decode"):
        m4._plan(orig, SimpleNamespace(at=0), {}, "/nonexistent")
    monkeypatch.setattr(st, "hw_dec", lambda: ["-hwaccel", "vaapi"])
    monkeypatch.setattr(st, "_mkv_gpu_blocker", lambda vt, only_qsv=False: "no GPU encoder opens hevc yuv420p10le (%s)" % st.CPU_OFF)
    with pytest.raises(st.OrigRefuse, match="TIERING_CPU_ENCODE"):
        m4._plan(orig, SimpleNamespace(at=0), {}, "/nonexistent")


# ---- Quick Sync (TIERING_CPU_ENCODE=0): one constant QP per picture type, a regular GOP only

def test_quick_sync_orders_are_the_original_x264_ones_for_regular_gops():
    assert m4._qsv_order(9, 3, True) == [0, 4, 2, 1, 3, 8, 6, 5, 7]
    assert m4._qsv_order(9, 3, False) == [0, 4, 1, 2, 3, 8, 5, 6, 7]
    assert m4._qsv_order(8, 2, False) == [0, 3, 1, 2, 6, 4, 5, 7]  # the last anchor is the GOP's last frame
    assert m4._qsv_order(5, 0, False) == [0, 1, 2, 3, 4]
    assert m4._qsv_order(8, 3, True) is None  # a pyramid only over whole mini-GOPs
    assert m4._qsv_mode(9, 3, [0, 4, 2, 1, 3, 8, 6, 5, 7]) is True and m4._qsv_mode(9, 3, [0, 4, 1, 2, 3, 8, 5, 6, 7]) is False
    assert m4._qsv_mode(9, 3, [0, 4, 3, 1, 2, 8, 5, 6, 7]) is None


def test_the_gpu_gate_passes_only_gops_quick_sync_can_order(monkeypatch):
    def lay(cts):
        return SimpleNamespace(cts=cts, offs=cts, sync=[0], syncset={0})
    monkeypatch.setattr(m4.shutil, "which", lambda n: None)  # ffmpeg's encoder (deploy 42 in the container: qsvenc is there)
    assert m4._gpu_gop_why(lay([0, 4, 2, 1, 3, 8, 6, 5, 7]), 0) is None  # pyramid, whole mini-GOPs
    assert m4._gpu_gop_why(lay([0, 3, 1, 2, 6, 4, 5, 7]), 0) is None  # two B and a short last mini-GOP
    assert "Quick Sync cannot make" in m4._gpu_gop_why(lay([0, 4, 2, 1, 3, 6, 5]), 0)  # adaptive: a mini-GOP of 2 after one of 4
    assert "Quick Sync cannot make" in m4._gpu_gop_why(lay([2, 0, 1, 5, 3, 4]), 0)  # leading pictures before the sync sample
    monkeypatch.setattr(m4.shutil, "which", lambda n: "/usr/local/bin/qsvenc" if n == "qsvenc" else None)
    assert m4._gpu_gop_why(lay([0, 4, 2, 1, 3, 6, 5]), 0) is None  # qsvenc takes every picture's type and place
    assert m4._gpu_gop_why(lay([2, 0, 1, 5, 3, 4]), 0) is None  # leading pictures: coded after a grey IDR


def test_access_units_split_on_first_slices_when_the_encoder_writes_no_delimiters():
    sc = b"\x00\x00\x00\x01"
    sps, pps, sei, idr, p0, p1 = b"\x67\x64\x00\x28", b"\x68\xee", b"\x06\x05\x01", b"\x65\x88\x01", b"\x41\xc0\x01", b"\x41\x40\x01"
    es = sc.join([b"", sps, pps, sei, idr, p0, p1, p0])  # p1: a second slice of the third picture (first_mb != 0)
    aus = m4._split_aus(es, m4.AVC)
    assert [(a[0], a[1]) for a in aus] == [([sps, pps], [idr]), ([], [p0, p1]), ([], [p0])]


def test_quick_sync_command_sets_one_qp_per_type_and_the_originals_structure(monkeypatch):
    monkeypatch.setattr(st, "intel_node", lambda: "/dev/dri/renderD128")
    S = SimpleNamespace(v={"enc": "hevc_qsv", "pix_fmt": "yuv420p10le", "primaries": "bt2020", "trc": "smpte2084", "space": "unknown", "range": "tv"},
                        vt={"codec": m4.HEVC})
    c = m4._enc_cmd_gpu(S, {"I": 22, "P": 26, "B": 30}, "o.hevc", 3, True)
    at = lambda f: c[c.index(f) + 1]  # noqa: E731
    assert at("-global_quality") == str(26 * 118) and at("-i_qoffset") == "-4" and at("-b_qoffset") == "4"
    assert (at("-bf"), at("-b_strategy"), at("-adaptive_b"), at("-c:v"), at("-refs")) == ("3", "1", "0", "hevc_qsv", "3")
    assert "format=p010le,hwupload,hwmap=derive_device=qsv,format=qsv" in c and "-color_trc" in c and "-colorspace" not in c
    assert c[-3:] == ["-f", "hevc", "o.hevc"] and "libx265" not in c and "x265" not in c


def test_quick_sync_decode_stays_on_the_gpu_until_the_finished_picture(monkeypatch):
    monkeypatch.setattr(st, "intel_node", lambda: "/dev/dri/renderD128")
    v = {"enc": "h264_qsv", "w": 1280, "h": 720, "fps": Fraction(24), "pix_fmt": "yuv420p"}
    S = SimpleNamespace(gpu=True, v=v, repl="r.mkv")
    c = m4._dec_cmd(S, 12.0, 48)
    vf = c[c.index("-vf") + 1]
    assert vf.endswith(",hwdownload,format=nv12") and "scale_vaapi=w=1280:h=720:format=nv12" in vf and "lanczos" not in vf
    assert ["-hwaccel_output_format", "vaapi"] == c[c.index("-hwaccel_output_format"):][:2] and c[c.index("-pix_fmt") + 1] == "yuv420p"
    r = m4._dec_cmd(S, 12.0, 48, raw="g.raw")  # to the spool: the GPU's NV12 as it is, no swscale, no pipe
    assert r[-4:] == ["-y", "-f", "rawvideo", "g.raw"] and "-pix_fmt" not in r and "yuv4mpegpipe" not in r


@pytest.mark.parametrize("gpu", [True, False])
def test_a_donor_with_missing_equal_or_other_colour_tags_in_the_decode_command(monkeypatch, gpu):
    monkeypatch.setattr(st, "intel_node", lambda: "/dev/dri/renderD128")
    v = {"enc": "hevc_qsv", "w": 1280, "h": 720, "fps": Fraction(24), "pix_fmt": "yuv420p", "space": "bt709", "range": "tv"}
    vf = lambda donor, raw=None: (lambda c: (c[c.index("-vf") + 1], c))(m4._dec_cmd(  # noqa: E731
        SimpleNamespace(gpu=gpu, v=dict(v, donor=donor), repl="r.mkv"), 12.0, 48, raw=raw))
    same = vf({"space": "bt709", "range": "tv"})[0]
    assert "setparams" not in same and ("scale_vaapi" in same) is gpu  # equal tags: as before
    miss = vf({"space": None, "range": "tv"})[0]
    assert miss.startswith(("hwupload," if gpu else "") + "setparams=colorspace=bt709") and ("scale_vaapi" in miss) is gpu  # ours go on, no conversion
    f, c = vf({"space": "bt601", "range": "tv"})
    assert "scale_vaapi" not in f and "lanczos" in f and "hwdownload" not in f  # swscale converts; still no CPU encode
    f, c = vf({"space": "bt601", "range": "tv"}, raw="g.raw")
    if gpu:  # the spool still gets the GPU encoder's raw format
        assert c[-4:] == ["-y", "-f", "rawvideo", "g.raw"] and c[c.index("-pix_fmt") + 1] == "nv12"
    assert "libx264" not in c and "libx265" not in c


@pytest.mark.parametrize("raw", [None, "g.raw"])
def test_a_donor_with_another_matrix_or_range_is_converted_by_the_decode_output_options(raw):
    v = {"enc": "hevc_qsv", "w": 1280, "h": 720, "fps": Fraction(24), "pix_fmt": "yuv420p10le", "space": "bt2020nc", "range": "tv"}
    c = lambda donor: m4._dec_cmd(SimpleNamespace(gpu=True, v=dict(v, donor=donor), repl="r.mkv"), 12.0, 48, raw=raw)  # noqa: E731
    for donor in ({"space": "bt709", "range": "tv"}, {"space": "bt2020nc", "range": "pc"}, {"space": None, "range": "pc"}):
        o = c(donor)
        assert o[o.index("-colorspace") + 1] == "bt2020nc" and o[o.index("-color_range") + 1] == "tv"
        assert o.index("-colorspace") < o.index("-f") and "scale_vaapi" not in o[o.index("-vf") + 1]
    for donor in ({"space": "bt2020nc", "range": "tv"}, {"space": None, "range": None}, None):
        assert "-colorspace" not in c(donor) and "-color_range" not in c(donor)


def test_plan_hands_the_donors_tags_to_the_encoders_settings():
    import ast
    import inspect
    fn = next(n for n in ast.walk(ast.parse(inspect.getsource(m4))) if isinstance(n, ast.FunctionDef) and n.name == "_plan")
    sites = [n for n in ast.walk(fn) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "dict" and {"enc", "trc", "hdr"} <= {k.arg for k in n.keywords}]
    assert sites
    for n in sites:
        d = [k.value for k in n.keywords if k.arg == "donor"]
        assert d and d[0].func.attr == "donor_tags"


def test_spool_decode_must_fill_the_file_with_whole_pictures(tmp_path):
    raw = tmp_path / "r"
    cmd = lambda n: ["python3", "-c", "open(%r, 'wb').write(b'x' * %d)" % (str(raw), n)]  # noqa: E731
    m4._spool(cmd(12), str(raw), 2, 6, str(tmp_path / "e"))
    with pytest.raises(st.ToolError, match="gave 9 bytes, not the 12"):
        m4._spool(cmd(9), str(raw), 2, 6, str(tmp_path / "e"))
    with pytest.raises(st.ToolError, match="exited 1"):
        m4._run_one(["python3", "-c", "import sys; sys.stderr.write('boom'); sys.exit(1)"], str(tmp_path / "e"))


def test_quick_sync_takes_only_donors_it_decodes():
    assert m4._donor_gpu_why({"codec_name": "hevc", "pix_fmt": "yuv420p10le"}) is None
    assert m4._donor_gpu_why({"codec_name": "h264", "pix_fmt": "yuv420p"}) is None
    for rv in ({"codec_name": "h264", "pix_fmt": "yuv420p10le"}, {"codec_name": "mpeg4", "pix_fmt": "yuv420p"},
               {"codec_name": "vc1", "pix_fmt": "yuv420p"}, {"codec_name": "hevc", "pix_fmt": "yuv444p"}):
        assert "cannot decode" in m4._donor_gpu_why(rv)


def test_a_type_qp_is_the_highest_of_its_live_frames_and_b_joins_the_plain_b():
    ty = {0: "I", 1: "b", 2: "B", 3: "P", 4: "P"}
    qp = {0: 20, 1: 30, 2: 28, 3: 25, 4: 27}
    assert m4._sync_type_qp(qp, ty, {4: 3}) == {"I": 20, "P": 25, "B": 30}  # the frozen P no longer counts
    assert qp == {0: 20, 1: 30, 2: 30, 3: 25, 4: 27}


def test_quick_sync_pictures_are_checked_by_their_slice_types():
    sc = b"\x00\x00\x00\x01"
    nal = {"I": b"\x65\x88", "P": b"\x41\xc0", "B": b"\x01\xa0"}
    mk = lambda ks: m4._split_aus(sc.join([b""] + [nal[k] for k in ks]), m4.AVC)  # noqa: E731
    assert m4._gpu_aus_why(mk("IPBB"), m4.AVC, ["I", "P", "B", "b"]) is None
    assert "access unit 2" in m4._gpu_aus_why(mk("IPPB"), m4.AVC, ["I", "P", "B", "b"])
    assert "IDR" in m4._gpu_aus_why(mk("PPBB"), m4.AVC, ["I", "P", "B", "b"])


def test_a_gpu_gop_is_fitted_with_one_qp_per_type_and_its_pictures_are_the_slots_sizes(tmp_path, monkeypatch):
    ranks = [0, 4, 2, 1, 3, 8, 6, 5, 7]
    kind = {0: "I", 4: "P", 8: "P", 2: "B", 6: "B"}
    hdr = {"I": b"\x65\x88", "P": b"\x41\xc0", "B": b"\x01\xa0"}
    lay = SimpleNamespace(cts=[r * 1000 for r in ranks], syncset={0}, sizes=[300, 220, 160, 100, 100, 220, 160, 100, 100], timescale=24000)
    S = SimpleNamespace(ivs=[{"s": 0, "e": 9}], orig=lay, vt={"codec": m4.AVC}, lock=threading.Lock(), qp_seed={}, clk=0, voff=0, fr_r=24,
                        vfr=False, work=str(tmp_path), v={"pix_fmt": "yuv420p"}, orig_ps=[], pid=None, share_x=[], keep_ps=b"", gpu=True)
    seen = []
    monkeypatch.setattr(m4, "_dec_cmd", lambda *a, **k: [])
    monkeypatch.setattr(m4, "_enc_cmd_gpu", lambda S, tq, es, bf, pyr: [dict(tq), es, bf, pyr])
    monkeypatch.setattr(m4, "_display_seq", lambda *a: pytest.fail("a GPU encode is never decoded on the CPU"))

    def run_pair(dec, enc, n, frozen, grey, bps, err, pick=None, pre=0):
        tq = enc[0]
        seen.append((tq, enc[2], enc[3]))
        with open(enc[1], "wb") as f:
            for r in ranks:
                k = kind.get(r, "B")
                f.write(b"\0\0\0\1" + hdr[k] + b"\x11" * round(400 * 2 ** (-(tq[k] - 26) / 6)))
    monkeypatch.setattr(m4, "_run_pair", run_pair)
    out, rep = m4._encode_gop(S, 0)
    assert [len(b) for b in out] == lay.sizes and rep["frozen"] == 0
    assert seen[0][1:] == (3, True) and rep["passes"] > 1 and seen[-1][0]["P"] > seen[0][0]["P"]
    assert all(set(t) == {"I", "P", "B"} for t, _b, _p in seen)


# ---- qsvenc (oneVPL in encoded order): every picture's type, place and QP forced, so irregular GOPs too

def test_qsvenc_frame_list_is_the_decode_order_with_each_frames_own_qp():
    ranks = [0, 4, 2, 1, 3, 6, 5]  # a mini-GOP of 2 after one of 4
    D = list(range(7))
    rank, ty = m4.frame_types(_lay(ranks), D)
    assert m4._qsv_list(D, rank, ty, {r: 20 + r for r in range(7)}, [0, 1, 1, 3, -1, 5, 6]) == [
        "0 I 20 0\n", "4 P 24 -1\n", "2 B 22 1\n", "1 b 21 1\n", "3 b 23 3\n", "6 P 26 6\n", "5 B 25 5\n"]
    assert (m4._reorder(ranks), m4._reorder([0, 3, 1, 2]), m4._reorder([0, 1, 2]), m4._reorder([])) == (2, 1, 0, 0)


def test_with_qsvenc_the_gpu_gate_takes_irregular_gops_and_leading_pictures(monkeypatch):
    def lay(cts):
        return SimpleNamespace(cts=cts, offs=cts, sync=[0], syncset={0})
    monkeypatch.setattr(m4.shutil, "which", lambda name: None)  # the image without it: the regular-GOP rule stays
    assert "Quick Sync cannot make" in m4._gpu_gop_why(lay([0, 4, 2, 1, 3, 6, 5]), 0)
    assert m4._gpu_gop_why(lay([0, 4, 2, 1, 3, 8, 6, 5, 7]), 0) is None
    monkeypatch.setattr(m4.shutil, "which", lambda name: "/usr/local/bin/" + name)
    assert m4._gpu_gop_why(lay([0, 4, 2, 1, 3, 6, 5]), 0) is None
    assert m4._gpu_gop_why(lay([0, 4, 2, 1, 3, 8, 6, 5, 7]), 0) is None
    assert m4._gpu_gop_why(lay([2, 0, 1, 5, 3, 4]), 0) is None


def test_qsvenc_open_gop_list_has_a_grey_idr_ahead_and_ranks_shifted_by_it():
    D = list(range(4))
    rank, ty = m4.frame_types(_lay([2, 0, 1, 3]), D)  # IDR shown third, two leading pictures decoded after it
    assert m4._qsv_list(D, rank, ty, {r: 20 for r in range(4)}, list(range(4)), 1) == [
        "0 I 26 -1\n", "3 I 20 2\n", "1 B 20 0\n", "2 b 20 1\n", "4 P 20 3\n"]


def test_radl_fix_makes_the_idr_an_idr_w_radl_and_the_leading_pictures_radl():
    nal = lambda t: bytes([t << 1, 1, 0xAA])  # noqa: E731
    aus = [(b"ps", [nal(20)], 0), (b"", [nal(35), nal(1)], 0), (b"", [nal(8)], 0), (b"", [nal(1)], 0)]
    got = m4._radl_fix(aus, [2, 0, 1, 3], 2)
    assert [[(x[0] >> 1) & 63 for x in a[1]] for a in got] == [[19], [35, 7], [6], [1]]
    assert got[1][1][0][1:] == b"\x01\xaa"  # only the type moves
    with pytest.raises(m4.sx.ToolError):
        m4._radl_fix([aus[0], (b"", [nal(2)], 0)], [1, 0], 1)


def test_src_map_names_the_decoded_picture_each_rank_shows():
    # rank 1 grey, ranks 2 and 3 frozen to it (and 4 to 0); a pick list repeats frame 0 and skips frame 1
    assert m4._src_map(5, None, {2: 1, 3: 1, 4: 0}, {1}) == [0, -1, -1, -1, 0]
    assert m4._src_map(5, [0, 0, 2, 3, 4], {3: 2}, {4}) == [0, 0, 2, 2, -1]
    assert m4._src_map(3, [0, 0, 0], {1: 0}, {0}) == [-1, -1, 0]  # the same rules as _relay's tests


def test_qsvenc_command_names_the_codec_the_node_the_structure_and_colour_code_points(monkeypatch):
    monkeypatch.setattr(st, "intel_node", lambda: "/dev/dri/renderD129")
    S = SimpleNamespace(v={"pix_fmt": "yuv420p10le", "w": 3840, "h": 2160, "fps": Fraction(24000, 1001), "sar": "1:1", "primaries": "bt2020",
                           "trc": "smpte2084", "space": "unknown", "range": "tv"}, vt={"codec": m4.HEVC})
    assert m4._qsvenc_cmd(S, "g0.qp", "g0.hevc", 3, 2, "g0.raw", None) == [
        "qsvenc", "g0.qp", "g0.hevc", "src=g0.raw", "w=3840", "h=2160", "depth=10", "fps=24000:1001", "codec=hevc", "dev=/dev/dri/renderD129",
        "bf=3", "reorder=2", "sar=1:1", "prim=9", "trc=16", "range=0"]
    S = SimpleNamespace(v={"pix_fmt": "yuv420p", "w": 640, "h": 360, "fps": Fraction(25), "sar": "N/A"}, vt={"codec": m4.AVC})
    assert m4._qsvenc_cmd(S, "l", "o", 0, 0, "r", Fraction(30))[3:] == [
        "src=r", "w=640", "h=360", "depth=8", "fps=30:1", "codec=avc", "dev=/dev/dri/renderD129", "bf=0", "reorder=0"]


def test_a_qsvenc_gop_takes_an_irregular_order_and_fits_each_frame_at_its_own_qp(tmp_path, monkeypatch):
    ranks = [0, 4, 2, 1, 3, 6, 5]  # ffmpeg's Quick Sync encoder cannot order this
    lay = SimpleNamespace(cts=[r * 1000 for r in ranks], syncset={0}, sizes=[300, 220, 160, 100, 80, 220, 160], timescale=24000)
    S = SimpleNamespace(ivs=[{"s": 0, "e": 7}], orig=lay, vt={"codec": m4.AVC}, lock=threading.Lock(), qp_seed={}, clk=0, voff=0, fr_r=24,
                        vfr=False, work=str(tmp_path), v={"pix_fmt": "yuv420p", "w": 2, "h": 2}, orig_ps=[], pid=None, share_x=[], keep_ps=b"", gpu=True,
                        qsv=(3, 2))
    seen, checked, decodes = [], [], []
    monkeypatch.setattr(m4, "_dec_cmd", lambda S, ss, n, fps, pad, raw: decodes.append(raw) or raw)
    monkeypatch.setattr(m4, "_spool", lambda dec, raw, nf, fsz, err: (decodes.append(("spool", nf, fsz)), open(raw, "wb").write(b"x")))
    monkeypatch.setattr(m4, "_qsvenc_cmd", lambda S, lst, es, bf, reorder, raw, fps: [lst, es, bf, reorder])
    monkeypatch.setattr(m4, "_enc_cmd_gpu", lambda *a: pytest.fail("ffmpeg's encoder is not run when qsvenc is there"))
    monkeypatch.setattr(m4, "_gpu_aus_why", lambda aus, codec, kinds, *a: checked.append((kinds, a)))
    monkeypatch.setattr(m4, "_display_seq", lambda *a: pytest.fail("a GPU encode is never decoded on the CPU"))

    def run_one(enc, err):
        rows = [x.split() for x in open(enc[0])]
        seen.append((rows, enc[2:]))
        with open(enc[1], "wb") as f:
            for _r, t, q, _s in rows:
                f.write(b"\0\0\0\1" + (b"\x65\x88" if t == "I" else b"\x41\xc0") + b"\x11" * round(400 * 2 ** (-(int(q) - 26) / 6)))
    monkeypatch.setattr(m4, "_run_one", run_one)
    monkeypatch.setattr(m4, "_run_pair", lambda *a, **k: pytest.fail("qsvenc reads the spool, no pipe"))
    out, _rep = m4._encode_gop(S, 0)
    assert [len(b) for b in out] == lay.sizes
    assert len(seen) > 1 and sum(1 for d in decodes if isinstance(d, tuple)) == 1  # decoded once, every pass reads the file
    assert not [f for f in os.listdir(tmp_path) if f.startswith("spool-")]
    assert [int(s) for _r, _t, _q, s in seen[0][0]] == [0, 4, 2, 1, 3, 6, 5]  # each rank shows its own decoded picture
    assert [(int(r), t) for r, t, _q, _s in seen[0][0]] == list(zip(ranks, "IPBbbPB")) and seen[0][1] == [3, 2]
    q = {int(r): int(x) for r, _t, x, _s in seen[-1][0]}
    assert q[3] > q[1]  # two b frames of one mini-GOP, each at its own QP: no QP shared by a type
    assert checked == [(list("IPBbbPB"), (ranks, 2))]
    for why, kind in (("the encode's SPS holds back 1 frames, the order needs 2", st.OrigRefuse), ("access unit 1 is a B picture", st.ToolError)):
        monkeypatch.setattr(m4, "_gpu_aus_why", lambda *a: why)
        with pytest.raises(kind, match=why):  # an SPS says the same on every try: not a fault to wait an hour on
            m4._encode_gop(S, 0)
    S.qsv = None
    with pytest.raises(st.ToolError, match="Quick Sync cannot make"):
        m4._encode_gop(S, 0)


def test_a_qsvenc_gop_starts_each_frame_at_the_qp_its_slot_gets_from_the_learnt_model(tmp_path, monkeypatch):
    ranks = [0, 4, 2, 1, 3, 6, 5]
    lay = SimpleNamespace(cts=[r * 1000 for r in ranks], syncset={0}, sizes=[300, 220, 160, 100, 80, 220, 160], timescale=24000)
    S = SimpleNamespace(ivs=[{"s": 0, "e": 7}], orig=lay, vt={"codec": m4.AVC}, lock=threading.Lock(), qp_seed={}, clk=0, voff=0, fr_r=24,
                        vfr=False, work=str(tmp_path), v={"pix_fmt": "yuv420p", "w": 2, "h": 2}, orig_ps=[], pid=None, share_x=[], keep_ps=b"", gpu=True,
                        qsv=(3, 2), qp_model={"P": (50.0, 2.0), "b": (60.0, 4.0)})
    seen = []
    monkeypatch.setattr(m4, "_dec_cmd", lambda S, ss, n, fps, pad, raw: raw)
    monkeypatch.setattr(m4, "_spool", lambda dec, raw, nf, fsz, err: open(raw, "wb").write(b"x"))
    monkeypatch.setattr(m4, "_qsvenc_cmd", lambda S, lst, es, bf, reorder, raw, fps: [lst, es])
    monkeypatch.setattr(m4, "_gpu_aus_why", lambda *a: None)

    def run_one(enc, err):
        rows = [x.split() for x in open(enc[0])]
        seen.append({t + r: int(q) for r, t, q, _s in rows})
        with open(enc[1], "wb") as f:
            for _r, t, _q, _s in rows:
                f.write(b"\0\0\0\1" + (b"\x65\x88" if t == "I" else b"\x41\xc0") + b"\x11" * 20)  # everything fits at once
    monkeypatch.setattr(m4, "_run_one", run_one)
    m4._encode_gop(S, 0)
    q = seen[0]
    assert q["P4"] == q["P6"] == 34  # 50 - 2 log2(220), a type with a model
    assert (q["b1"], q["b3"]) == (33, 35)  # the smaller slot starts higher
    assert q["I0"] == q["B2"] == 24  # no model for these: the AVC default


def _refine_gop(tmp_path, monkeypatch, size_at, x=1e-6, side=None):
    """a GOP of seven frames whose encoded size at a QP is size_at(qp); returns (out, report, the QPs each pass was given)"""
    ranks = [0, 4, 2, 1, 3, 6, 5]
    lay = SimpleNamespace(cts=[r * 1000 for r in ranks], syncset={0}, sizes=[300, 220, 160, 100, 80, 220, 160], timescale=24000)
    S = SimpleNamespace(ivs=[{"s": 0, "e": 7}], orig=lay, vt={"codec": m4.AVC}, lock=threading.Lock(), qp_seed={}, clk=0, voff=0, fr_r=24,
                        vfr=False, work=str(tmp_path), v={"pix_fmt": "yuv420p", "w": 2, "h": 2}, orig_ps=[], pid=None, share_x=[],
                        keep_ps=b"", gpu=True, qsv=(3, 2))
    seen = []
    monkeypatch.setattr(m4, "REFINE_X", x)  # a loaded runner must not decide how many passes a test sees
    monkeypatch.setattr(m4, "_dec_cmd", lambda S, ss, n, fps, pad, raw: raw)
    monkeypatch.setattr(m4, "_spool", lambda dec, raw, nf, fsz, err: open(raw, "wb").write(b"x"))
    monkeypatch.setattr(m4, "_qsvenc_cmd", lambda S, lst, es, bf, reorder, raw, fps: [lst, es])
    monkeypatch.setattr(m4, "_gpu_aus_why", lambda *a: None)

    def run_one(enc, err):
        rows = [x.split() for x in open(enc[0])]
        seen.append({int(r): int(q) for r, _t, q, _s in rows})
        with open(enc[1], "wb") as f:
            for _r, t, q, _s in rows:
                f.write(b"\0\0\0\1" + (b"\x65\x88" if t == "I" else b"\x41\xc0") + b"\x11" * size_at(int(q)))
    monkeypatch.setattr(m4, "_run_one", run_one)
    out, rep = m4._encode_gop(S, 0, **({} if side is None else {"side": side}))
    assert [len(b) for b in out] == lay.sizes
    return out, rep, seen


def test_a_gop_that_fits_far_under_its_slots_is_encoded_again_at_lower_qps(tmp_path, monkeypatch):
    # 20 bytes at the default QP 24 (slots 80 to 300), 6 QP lower doubles it: two refinements stay inside the slots
    out, rep, seen = _refine_gop(tmp_path, monkeypatch, lambda q: round(20 * 2 ** ((24 - q) / 6)))
    assert rep["passes"] == 3 and rep["refined"] == 2
    assert all(seen[2][r] < seen[1][r] < seen[0][r] for r in seen[0])  # every frame was far under its slot
    assert max(seen[2].values()) >= 10


def test_a_refinement_that_puts_a_frame_over_its_slot_is_dropped_for_the_pass_before_it(tmp_path, monkeypatch):
    # below QP 24 every frame is 500 bytes: bigger than any slot, so the first pass's pictures are the ones kept
    out, rep, seen = _refine_gop(tmp_path, monkeypatch, lambda q: 20 if q >= 24 else 500)
    assert rep["passes"] == 2 and rep["refined"] == 0
    assert rep["qp"] == [24, 24] and rep["fill"] < 0.3
    assert all(b[4:6] in (b"\x65\x88", b"\x41\xc0") for b in out)


def test_a_refinement_pass_whose_encode_fails_keeps_the_pass_before_it(tmp_path, monkeypatch):
    def size_at(q):
        if q < 24:
            raise st.ToolError("qsvenc exited 1")
        return 20
    out, rep, seen = _refine_gop(tmp_path, monkeypatch, size_at)
    assert rep["passes"] == 2 and rep["refined"] == 0 and rep["qp"] == [24, 24]
    assert all(b[4:6] in (b"\x65\x88", b"\x41\xc0") for b in out)


def test_refinement_is_off_when_the_gop_is_too_slow_for_the_real_time_floor(tmp_path, monkeypatch):
    _out, rep, seen = _refine_gop(tmp_path, monkeypatch, lambda q: 20, x=1e9)
    assert rep["passes"] == 1 and rep["refined"] == 0


def test_refinement_budget_counts_only_the_runs_actually_side_by_side(tmp_path, monkeypatch):
    # clock: t0 = 0, then 1 s: one pass took 1 s of a 7/24 s GOP; at x=0.2 three GOPs side by side may spend that, a lone one may not
    ticks = iter([0.0])
    monkeypatch.setattr(m4, "time", SimpleNamespace(monotonic=lambda: next(ticks, 1.0)))
    monkeypatch.setattr(m4, "JOBS", 3)
    _o, rep, _s = _refine_gop(tmp_path, monkeypatch, lambda q: 20, x=0.2, side=3)
    assert rep["passes"] > 1
    ticks = iter([0.0])
    _o, rep, _s = _refine_gop(tmp_path, monkeypatch, lambda q: 20, x=0.2, side=1)
    assert rep["passes"] == 1 and rep["refined"] == 0


GOLDEN_CABAC, GOLDEN_CAVLC = "019e41420c2fab80", "019e414516"


def _ue(k):
    return format(k + 1, "b").rjust(2 * (k + 1).bit_length() - 1, "0")


def _nal(head, bits):
    b = bits + "1"
    return bytes([head]) + int(b + "0" * (-len(b) % 8), 2).to_bytes((len(b) + 7) // 8, "big")


def _h264_sets(cabac, wm=1, hm=1):
    """an SPS (Main, 4-bit frame_num, 6-bit order counts) and a PPS (QP 26) as Quick Sync writes them, wm+1 x hm+1 macroblocks"""
    sps = _nal(0x67, "010011010000000000011110" + _ue(0) * 3 + _ue(2) * 2 + "0" + _ue(wm) + _ue(hm) + "1100")
    pps = _nal(0x68, _ue(0) * 2 + str(cabac) + "0" + _ue(0) * 3 + "000" + _ue(0) * 3 + "100")
    return sps, pps


def _h264_b_slice(cabac, idc=0, qpd=0, junk=b"\x11" * 300):
    """a non-reference B slice (frame_num 2, order count 2) whose data is junk"""
    bits = _ue(0) + _ue(6) + _ue(0) + "0010" + "000010" + "1" + "0" + "0" + "0" + (_ue(idc) if cabac else "") + (_ue(2 * qpd - 1) if qpd > 0 else _ue(-2 * qpd)) + _ue(1)
    bits += "1" * (-len(bits) % 8) if cabac else ""
    return bytes([0x01]) + int(bits.ljust(-(-len(bits) // 8) * 8, "0"), 2).to_bytes(-(-len(bits) // 8), "big") + junk


def test_an_all_skip_b_slice_is_a_few_bytes_whatever_the_picture_was():
    for cabac, n in ((0, 4), (1, 4), (1, 8160)):
        sps, pps = _h264_sets(cabac)
        out = st.h264_skip_slice(_h264_b_slice(cabac), st.h264_sps_info(sps), st.fake_il_pps(pps), n)
        assert out[0] == 0x01 and len(out) < (12 if not cabac else 20 if n < 9 else 80)
    # decoded by ffmpeg on the sandbox (4 and 8160 macroblocks, both entropy coders, cabac_init_idc 0-2, QP deltas -20..12): every picture is the
    # reference's, no error; the bytes of one are pinned here
    sps, pps = _h264_sets(1)
    assert st.h264_skip_slice(_h264_b_slice(1, 1, 12), st.h264_sps_info(sps), st.fake_il_pps(pps), 4).hex() == GOLDEN_CABAC
    sps, pps = _h264_sets(0)
    assert st.h264_skip_slice(_h264_b_slice(0), st.h264_sps_info(sps), st.fake_il_pps(pps), 4).hex() == GOLDEN_CAVLC
    with pytest.raises(st.ToolError):
        st.h264_skip_slice(b"\x65" + b"\x88" * 20, st.h264_sps_info(sps), st.fake_il_pps(pps), 4)  # an IDR is no P or B


def test_a_plain_b_that_never_fits_is_an_all_skip_picture_in_its_slot_and_the_frame_count_holds(tmp_path, monkeypatch):
    ranks = [0, 3, 1, 2]
    lay = SimpleNamespace(cts=[r * 1000 for r in ranks], syncset={0}, sizes=[400, 300, 200, 150], timescale=24000)
    S = SimpleNamespace(ivs=[{"s": 0, "e": 4}], orig=lay, vt={"codec": m4.AVC}, lock=threading.Lock(), qp_seed={}, clk=0, voff=0, fr_r=24,
                        vfr=False, work=str(tmp_path), v={"pix_fmt": "yuv420p", "w": 32, "h": 32}, orig_ps=[], pid=None, share_x=[], keep_ps=b"", gpu=True,
                        qsv=(2, 1))
    sps, pps = _h264_sets(1)
    monkeypatch.setattr(m4, "REFINE_PASSES", 0)
    monkeypatch.setattr(m4, "_dec_cmd", lambda S, ss, n, fps, pad, raw: raw)
    monkeypatch.setattr(m4, "_spool", lambda dec, raw, nf, fsz, err: open(raw, "wb").write(b"x"))
    monkeypatch.setattr(m4, "_qsvenc_cmd", lambda S, lst, es, bf, reorder, raw, fps: [lst, es])
    monkeypatch.setattr(m4, "_gpu_aus_why", lambda *a: None)

    def run_one(enc, err):
        rows = [x.split() for x in open(enc[0])]
        with open(enc[1], "wb") as f:
            f.write(b"\0\0\0\1" + sps + b"\0\0\0\1" + pps)
            for _r, t, _q, _s in rows:  # the b is always 300 bytes, the others fit at once
                f.write(b"\0\0\0\1" + (b"\x65\x88" + b"\x11" * 100 if t == "I" else _h264_b_slice(1, junk=b"\x11" * (300 if t == "b" else 100))))
    monkeypatch.setattr(m4, "_run_one", run_one)
    out, rep = m4._encode_gop(S, 0)
    assert [len(b) for b in out] == lay.sizes and rep["skipped"] == 1 and rep["dropped"] == 0 and m4.MAX_PASSES <= rep["passes"] < m4.HARD_PASSES
    ln = int.from_bytes(out[3][:4], "big")  # then the filler
    assert out[3][4] == 0x01 and ln < 70 and out[3][8 + ln] == 0x0c  # after its own 4-byte length


def test_a_picture_1_to_5_bytes_short_of_its_slot_is_closed_in_its_slice():
    # job 4044: P pictures of 22 bytes in slots of 26, a filler NAL is 6 or more: the GOP failed at QP 51 whatever was tried
    sps, pps = _h264_sets(1)
    si, used = st.h264_sps_info(sps), {}
    for qpd in (25, 0, -7):
        for idc in (0, 1, 2):  # headers ending at different bits
            for junk in (b"\x11" * 9, b"\x11\0\0\3\1\x80"):
                nal = _h264_b_slice(1, idc, qpd, junk)
                for gap in range(1, 6):
                    out = st.h264_pad(nal, gap, si, pps, used, {0})
                    assert len(out) == len(nal) + gap and out[0] == nal[0]
                    rb = st._unesc(out[1:])
                    r = st.Bits(rb)
                    r.ue()
                    r.ue()
                    i = r.ue()
                    p = used[i][1] if i else pps  # the set it names, with that set's QP: the slice's own QP is what it was
                    assert st.ps_ids(m4.AVC, [p])[2] == {i}
                    f = st.fake_il_pps(p)
                    h = st.slice_head(rb, False, 0, si, f)
                    assert (f["qp"] + h["qpd"], h["kind"], h["idc"]) == (st.fake_il_pps(pps)["qp"] + qpd, 1, idc)
                    assert rb[(h["end"] + 7) // 8:].rstrip(b"\0") == st._unesc(junk)  # the picture's data
    assert all(q in range(52) and i for i, (q, _n) in used.items())
    nal, before = _h264_b_slice(1, 0, 3), dict(used)
    assert len(st.h264_pad(nal, 3, si, pps, {})) == len(nal) + 3 and st.h264_pad(nal, 1, si, pps, {}) is None  # no ids to give: zero words only
    assert used == before
    sps, pps = _h264_sets(0)
    assert st.h264_pad(_h264_b_slice(0), 3, st.h264_sps_info(sps), pps, {}, {0}) is None  # CAVLC has no zero words


def _fixed_gop(tmp_path, monkeypatch, ranks, slots, es, tail=lambda q: b""):
    """a GOP whose every encode gives the pictures es, shown at ranks, for slots of these sizes; tail(QP): more bytes of the first one"""
    sps, pps = _h264_sets(1)
    lay = SimpleNamespace(cts=[r * 1000 for r in ranks], syncset={0}, sizes=slots, timescale=24000)
    S = SimpleNamespace(ivs=[{"s": 0, "e": len(ranks)}], orig=lay, vt={"codec": m4.AVC}, lock=threading.Lock(), qp_seed={}, clk=0, voff=0, fr_r=24,
                        vfr=False, work=str(tmp_path), v={"pix_fmt": "yuv420p", "w": 32, "h": 32}, orig_ps=_h264_sets(0), pid={"sps": 1, "pps": 20}, share_x=[],
                        keep_ps=b"", gpu=True, qsv=(5, 1))
    monkeypatch.setattr(m4, "REFINE_PASSES", 0)
    monkeypatch.setattr(m4, "_dec_cmd", lambda S, ss, n, fps, pad, raw: raw)
    monkeypatch.setattr(m4, "_spool", lambda dec, raw, nf, fsz, err: open(raw, "wb").write(b"x"))
    monkeypatch.setattr(m4, "_qsvenc_cmd", lambda S, lst, es, bf, reorder, raw, fps: [lst, es])
    monkeypatch.setattr(m4, "_gpu_aus_why", lambda *a: None)
    idr = _nal(0x65, _ue(0) + _ue(7) + _ue(0) + "0000" + _ue(0) + "000000" + "00" + _ue(0) + _ue(1))

    def run_one(enc, err):
        with open(enc[0]) as f:
            more = tail(int(f.readline().split()[2]))
        with open(enc[1], "wb") as f:
            f.write(b"".join(b"\0\0\0\1" + x for x in [sps, pps, idr + more] + es))
    monkeypatch.setattr(m4, "_run_one", run_one)
    return S


def _in_ours(x):
    """a picture's bytes under our sets' ids"""
    return len(m4.sx.set_ids(m4.AVC, m4.sx.length_prefixed([x], 4), 4, {"sps": 1, "pps": 20}))


def test_a_gop_whose_pictures_all_miss_their_slots_by_a_few_bytes_fits_at_once(tmp_path, monkeypatch):
    b = [_h264_b_slice(1, junk=b"\x11" * (20 + i)) for i in range(5)]
    slots = [400, 300] + [_in_ours(x) + 1 + i for i, x in enumerate(b)]
    S = _fixed_gop(tmp_path, monkeypatch, [0, 6, 1, 2, 3, 4, 5], slots, [_h264_b_slice(1, junk=b"\x11" * 100)] + b)
    out, rep = m4._encode_gop(S, 0)
    assert [len(x) for x in out] == slots and rep["passes"] == 1 and rep["skipped"] == rep["frozen"] == 0
    first = [x for x in m4.sx.split_nals(out[0], 4) if x[0] & 0x1F == 8]
    have = st.ps_ids(m4.AVC, first)[2]
    assert 20 in have and 1 < len(have) < 5 and 0 not in have  # ours and the copies, none with the original's id
    for x in out[2:]:
        nals = list(m4.sx.split_nals(x, 4))
        r = st.Bits(nals[0][1:])
        r.ue()
        r.ue()
        assert len(nals) == 1 and r.ue() in have


@pytest.mark.parametrize("more", range(0, 41))
def test_a_small_gap_never_costs_the_gop_its_first_picture(tmp_path, monkeypatch, more):
    # the copy of our PPS that closes the b's gap has to fit the first picture's slot: where it does not, the b is skipped and the GOP is kept
    es = [_h264_b_slice(1, junk=b"\x11" * n) for n in (100, 60, 30)]
    slots = [2000, 300, 200, _in_ours(es[2]) + 1]
    S = _fixed_gop(tmp_path, monkeypatch, [0, 3, 1, 2], slots, es)
    raw = []
    monkeypatch.setattr(m4, "_close_gap", lambda body, slot, *a: raw.append((slot, len(body))) or body)
    with contextlib.suppress(m4.sx.ToolError):
        m4._encode_gop(S, 0)
    monkeypatch.undo()
    first = min(n for slot, n in raw if slot == 2000)  # the first picture's bytes without copies
    slots[0] = first + m4.FILL_MIN[m4.AVC] + more
    out, rep = m4._encode_gop(_fixed_gop(tmp_path, monkeypatch, [0, 3, 1, 2], slots, es), 0)
    assert [len(x) for x in out] == slots and rep["frozen"] == 0
    assert rep["skipped"] == (more == 0) or 0 < more < 20  # no room at all, room for sure; between them the copy's own length decides


def test_a_p_that_lands_in_a_small_gap_late_still_gets_its_copy_of_our_pps(tmp_path, monkeypatch):
    # too big for four passes, then a byte short with nothing left to try but the copy: the full first picture is raised to make room
    far, near = (_h264_b_slice(1, junk=b"\x11" * n) for n in (100, 60))

    def gop(first):
        es, qps = [far], []

        def tail(q):
            qps.append(q)
            es[0] = near if len(qps) >= m4.MAX_PASSES else far
            return b"\x22" * (60 if q == qps[0] else 0)
        return _fixed_gop(tmp_path, monkeypatch, [0, 1], [first, _in_ours(near) + 1], es, tail), qps
    raw = []
    monkeypatch.setattr(m4, "_close_gap", lambda body, slot, *a: raw.append((slot, len(body))) or body)
    with contextlib.suppress(m4.sx.ToolError):
        m4._encode_gop(gop(2000)[0], 0)
    monkeypatch.undo()
    first = max(n for slot, n in raw if slot == 2000) + m4.FILL_MIN[m4.AVC] + 1  # no room for a copy
    S, qps = gop(first)
    out, rep = m4._encode_gop(S, 0)
    assert [len(x) for x in out] == S.orig.sizes and m4.MAX_PASSES < len(qps) < m4.HARD_PASSES


def _two_gop_state(tmp_path, gap=0):
    """a no-B stream of 6 frames a GOP at 24 fps, two GOPs (the second starts `gap` frames late), as qsvenc rebuilds them"""
    lay = SimpleNamespace(cts=[i * 1000 + (gap * 1000 if i >= 6 else 0) for i in range(12)], syncset={0, 6}, sizes=[300] + [100] * 5 + [300] + [100] * 5,
                          timescale=24000)
    return SimpleNamespace(ivs=[{"s": 0, "e": 6}, {"s": 6, "e": 12}], orig=lay, vt={"codec": m4.AVC}, lock=threading.Lock(), qp_seed={}, clk=0, voff=0,
                           fr_r=24, vfr=False, work=str(tmp_path), v={"pix_fmt": "yuv420p", "w": 2, "h": 2, "fps": Fraction(24)}, orig_ps=[], pid=None,
                           share_x=[], keep_ps=b"", gpu=True, qsv=(0, 0))


def test_gops_that_follow_one_another_share_one_decode_and_read_it_at_their_own_offset(tmp_path, monkeypatch):
    S = _two_gop_state(tmp_path)
    assert m4._runs(S, [0, 1]) == [[0, 1]]
    assert m4._runs(_two_gop_state(tmp_path, gap=1), [0, 1]) == [[0], [1]]  # a missing frame between them: each its own decode
    S.vfr = True
    assert m4._runs(S, [0, 1]) == [[0], [1]]
    S.vfr, S.qsv = False, None
    assert m4._runs(S, [0, 1]) == [[0], [1]]
    S.qsv = (0, 0)
    monkeypatch.setattr(m4, "RUN_BYTES", 6 * 6)  # room for one GOP's pictures only
    assert m4._runs(S, [0, 1]) == [[0], [1]]
    monkeypatch.setattr(m4, "RUN_BYTES", 12 * 6)
    assert m4._runs(S, [0, 1]) == [[0, 1]]
    decodes, seen = [], []
    monkeypatch.setattr(m4, "_dec_cmd", lambda S, ss, n, fps, pad, raw: decodes.append(("dec", ss, n)) or raw)
    monkeypatch.setattr(m4, "_spool", lambda dec, raw, nf, fsz, err: (decodes.append(("spool", nf)), open(raw, "wb").write(b"x")))
    monkeypatch.setattr(m4, "_qsvenc_cmd", lambda S, lst, es, bf, reorder, raw, fps: [lst, es, raw])
    monkeypatch.setattr(m4, "_gpu_aus_why", lambda *a: None)

    def run_one(enc, err):
        rows = [x.split() for x in open(enc[0])]
        seen.append(([int(r[3]) for r in rows], enc[2]))
        with open(enc[1], "wb") as f:
            for _r, t, _q, _s in rows:
                f.write(b"\0\0\0\1" + (b"\x65\x88" if t == "I" else b"\x41\xc0") + b"\x11" * (294 if t == "I" else 94))
    monkeypatch.setattr(m4, "_run_one", run_one)
    got = m4._encode_run(S, [0, 1])
    assert [len(b) for pay, _r in got for b in pay] == S.orig.sizes
    assert decodes == [("dec", -0.3 / 24, 12), ("spool", 12)]  # once, for both
    assert [s for s, _raw in seen] == [list(range(6)), list(range(6, 12))] and len({raw for _s, raw in seen}) == 1
    assert not [f for f in os.listdir(tmp_path) if f.startswith(("spool-", "r0"))]


@pytest.mark.parametrize("codec,enc", [
    (m4.AVC, ["-c:v", "libx264", "-bf", "3", "-b-pyramid", "normal", "-sc_threshold", "0", "-g", "1000", "-f", "h264"]),
    (m4.HEVC, ["-c:v", "libx265", "-x265-params", "bframes=3:b-pyramid=1:scenecut=0:keyint=1000:log-level=none", "-f", "hevc"])])
def test_the_display_order_is_read_back_from_a_real_streams_order_counts(tmp_path, codec, enc):
    es = str(tmp_path / "a.es")
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=24:d=13", "-pix_fmt", "yuv420p"]
                       + enc + [es], capture_output=True)
    if r.returncode:
        pytest.skip("encoder missing: %s" % r.stderr[-100:])
    aus = m4._split_aus(open(es, "rb").read(), codec)
    seq = m4._display_seq(es, aus)  # ffmpeg's decode: the access unit shown at each place
    n = len(aus)
    assert sorted(seq) == list(range(n)) and n > 300  # long enough for the order counts' low bits to wrap
    ranks = [seq.index(j) for j in range(n)]
    D = list(range(n))
    rank, ty = m4.frame_types(_lay(ranks), D)
    kinds = [ty[rank[i]] for i in D]
    depth = m4._reorder(ranks)
    assert depth == 2 and m4._order_why(aus, codec, kinds, ranks, depth) is None
    assert "holds back" in m4._order_why(aus, codec, kinds, ranks, 9)
    swapped = ranks[:8] + [ranks[9], ranks[8]] + ranks[10:]
    assert "display order" in m4._order_why(aus, codec, kinds, swapped, depth)
    assert "access unit 0 is a reference picture" in m4._order_why(aus, codec, ["b"] * n, ranks, depth)
    assert "cannot be read" in m4._order_why([([], a[1], a[2]) for a in aus], codec, kinds, ranks, depth)


def test_first_key_is_the_first_sync_sample_or_the_last_one_before_a_position():
    lay = object.__new__(m4.Mp4Layout)
    lay.sync, lay.offs, lay.sizes = [0, 2], [100, 110, 200], [4, 4, 4]
    lay._read = lambda pos, n: b"%d" % pos
    assert lay.first_key() == b"100" and lay.first_key(150) == b"100" and lay.first_key(250) == b"200"
    assert lay.first_key(50) == b""


# ---- Dolby Vision RPU and HDR10+ SEI carried from the donor, by display time

_RPU = lambda i: bytes([62 << 1, 1, 0x19, i])  # noqa: E731


def _mkv_donor(n=12, hp=False):
    blocks = []
    for i in range(n):
        nals = [bytes([1 << 1, 1, i])] + ([bytes([39 << 1, 1, 4, 0x20, 0xB5, 0, 0x3C, 0, 1, i])] if hp else []) + [_RPU(i)]
        blocks.append((1, i * 0.04, True, st.length_prefixed(nals, 4), 0))
    cp = bytes(21) + b"\x03\x00" + b"\x00"
    return SimpleNamespace(tracks={1: {"codec": "V_MPEGH/ISO/HEVC", "private": cp}}, vtrack=1, scale=st.NS, end=999, f=SimpleNamespace(close=lambda: None),
                           vcues=lambda: [(0, 0)], clusters=lambda a, b, strict=False: [(0, 0, 0, blocks)])


def _dv_stretch(dv, **v):
    last = (1, 0, True, st.length_prefixed([bytes([1 << 1, 1, 0]), _RPU(99)], 4), 0)  # the original's last picture before the stretch
    orig = SimpleNamespace(cts=[i * 1000 for i in range(10)], timescale=25000, vtrack=1, vcues=lambda: [(0, 0)], end=10**9,
                           clusters=lambda a, b, strict=False: [(0, 0, 0, [last])])
    vt = dict(codec=m4.HEVC, dv=dv, w=3840, h=2160)
    rv = {"side_data_list": [{"dv_profile": 8, "dv_bl_signal_compatibility_id": 1}], "width": 3840, "height": 2160, "pix_fmt": "yuv420p10le"}
    return orig, vt, dict(pix_fmt="yuv420p10le", hdr=dict(hdr10plus=False), **v), rv


def test_mp4_dolby_vision_profile_5_is_no_longer_refused_but_av1_style_ones_are():
    assert st.dv_blocker(m4.HEVC, (5, 0), carry=True) is None and st.dv_blocker(m4.AVC, (5, 0)) is not None


@pytest.mark.parametrize("dv", [(5, 0), (8, 1)])
def test_each_sample_of_the_stretch_takes_the_donors_rpu_of_its_display_time(monkeypatch, dv):
    monkeypatch.setattr(st, "MkvLayout", lambda p: _mkv_donor())
    orig, vt, v, rv = _dv_stretch(dv)
    got = m4._donor_meta(orig, vt, v, rv, "r.mkv", 2, 8, 0.0, 0.0, 100)[1]
    assert sorted(got) == list(range(2, 8))
    assert [x[-1] for x in (got[i] for i in range(2, 8))] == [_RPU(i) for i in range(2, 8)]  # 0.04 s a picture, 25 fps


def test_a_profile_5_stretch_refuses_when_the_donor_has_no_rpu_or_cannot_be_read(monkeypatch):
    orig, vt, v, rv = _dv_stretch((5, 0))
    monkeypatch.setattr(st, "MkvLayout", lambda p: _mkv_donor(n=4))  # pictures only to 0.12 s: none for the rest
    with pytest.raises(st.Refuse):
        m4._donor_meta(orig, vt, v, rv, "r.mkv", 2, 8, 0.0, 0.0, 100)
    monkeypatch.setattr(st, "MkvLayout", lambda p: (_ for _ in ()).throw(st.Unsupported("mp4")))
    with pytest.raises(st.Refuse):
        m4._donor_meta(orig, vt, v, rv, "r.mp4", 2, 8, 0.0, 0.0, 100)
    with pytest.raises(st.Refuse, match="no filter"):
        monkeypatch.setattr(st, "MkvLayout", lambda p: _mkv_donor())
        m4._donor_meta(orig, vt, dict(v, fit="x"), rv, "r.mkv", 2, 8, 0.0, 0.0, 100)


def test_a_profile_8_stretch_without_donor_rpus_repeats_the_originals_last_rpu_on_every_picture(monkeypatch):
    monkeypatch.setattr(st, "MkvLayout", lambda p: (_ for _ in ()).throw(st.Unsupported("mp4")))
    orig, vt, v, rv = _dv_stretch((8, 1))
    assert m4._donor_meta(orig, vt, v, rv, "r.mp4", 2, 8, 0.0, 0.0, 100) == ([_RPU(99)], None)


def test_rebuilt_hevc_pictures_carry_their_samples_rpu_last_and_still_fit_their_slots(tmp_path, monkeypatch):
    n = 4
    slots = [200, 120, 120, 120]
    lay = SimpleNamespace(cts=[i * 1000 for i in range(n)], syncset={0}, sizes=slots, timescale=24000)
    S = SimpleNamespace(ivs=[{"s": 0, "e": n}], orig=lay, vt={"codec": m4.HEVC}, lock=threading.Lock(), qp_seed={}, clk=0, voff=0, fr_r=24,
                        vfr=False, work=str(tmp_path), v={"pix_fmt": "yuv420p10le"}, orig_ps=[], pid=None, share_x=[], keep_ps=b"", gpu=False, sps_shared=None,
                        rpus={i: [_RPU(i)] for i in range(n)})
    monkeypatch.setattr(m4, "_dec_cmd", lambda *a, **k: [])
    monkeypatch.setattr(m4, "_enc_cmd", lambda S, qpf, es, bf, lead=0, keyint=-1, tight=False: [qpf, es])
    monkeypatch.setattr(m4, "_display_seq", lambda es, aus: list(range(n)))

    def run_pair(dec, enc, n_, frozen, grey, bps, err, pick=None, pre=0):
        with open(enc[1], "wb") as f:
            for r in range(n):
                f.write(b"\0\0\0\1" + bytes([19 << 1 if r == 0 else 1 << 1, 1, 0x80]) + b"\x11" * 60)
    monkeypatch.setattr(m4, "_run_pair", run_pair)
    out, _rep = m4._encode_gop(S, 0)
    assert [len(b) for b in out] == slots
    for i, b in enumerate(out):
        nals = [x for x in st.split_nals(b, 4)]
        assert _RPU(i) in nals and nals.index(_RPU(i)) == max(j for j, x in enumerate(nals) if (x[0] >> 1) & 0x3F != 38)  # RPU before filler only


def _mp4_donor(tmp_path, n=12, shift=0):
    """a donor Mp4Layout over a real file: n samples 0.04 s apart (25 fps, timescale 25000), each a slice and its RPU"""
    data, offs, sizes = b"", [], []
    for i in range(n):
        smp = st.length_prefixed([bytes([1 << 1, 1, i]), _RPU(i)], 4)
        offs.append(len(data))
        sizes.append(len(smp))
        data += smp
    p = tmp_path / "d.bin"
    p.write_bytes(data)
    lay = m4.Mp4Layout.__new__(m4.Mp4Layout)
    lay.f, lay.size = open(p, "rb"), len(data)
    cp = bytes(21) + b"\x03\x00" + b"\x00"
    lay.tracks, lay.vtrack, lay.timescale = {1: {"codec": m4.HEVC, "private": cp}}, 1, 25000
    lay.scale, lay.end, lay.offs, lay.sizes = st.NS / 25000, len(data), offs, sizes
    lay.cts, lay.sync, lay.syncset, lay.shift = [i * 1000 for i in range(n)], [0], {0}, shift
    return lay


@pytest.mark.parametrize("dv", [(5, 0), (8, 1)])
def test_an_mp4_donors_samples_give_their_rpus_by_display_time_at_its_clock(monkeypatch, tmp_path, dv):
    lay = _mp4_donor(tmp_path, shift=round(0.5 * 25000))  # ffmpeg shows the donor's first picture at 0.5 s
    monkeypatch.setattr(st, "MkvLayout", lambda p: (_ for _ in ()).throw(st.Unsupported("mp4")))
    monkeypatch.setattr(m4, "Mp4Layout", lambda p: lay)
    monkeypatch.setattr(m4, "_clock", lambda path, lay_, i: 0.5)
    orig, vt, v, rv = _dv_stretch(dv)
    got = m4._donor_meta(orig, vt, v, rv, "r.mp4", 2, 8, 0.5, 0.0, 100)[1]  # the original's pictures shown from 0.5 s as well
    assert [got[i][-1] for i in range(2, 8)] == [_RPU(i) for i in range(2, 8)]


def _lost_before_stretch():
    """a profile 8 original whose intervals before byte A (100) carry no RPU (lost with the stretch); the first after B (200) has RPU 77"""
    pic = (1, 0, True, st.length_prefixed([bytes([1 << 1, 1, 0])], 4), 0)
    after = (1, 0, True, st.length_prefixed([bytes([1 << 1, 1, 0]), _RPU(77)], 4), 0)
    orig, vt, v, rv = _dv_stretch((8, 1))
    orig.vcues = lambda: [(0, 0), (1, 50), (2, 200), (3, 250)]
    orig.clusters = lambda a, b, strict=False: [(0, 0, 0, [after if a >= 200 else pic])]
    return orig, vt, v, rv


def test_a_profile_8_stretch_whose_preceding_rpus_are_lost_still_takes_the_donors_and_else_the_first_after_b(monkeypatch):
    orig, vt, v, rv = _lost_before_stretch()
    monkeypatch.setattr(st, "MkvLayout", lambda p: _mkv_donor())
    meta, got = m4._donor_meta(orig, vt, v, rv, "r.mkv", 2, 8, 0.0, 0.0, 100, 200)
    assert meta == [] and [x[-1] for x in (got[i] for i in range(2, 8))] == [_RPU(i) for i in range(2, 8)]
    monkeypatch.setattr(st, "MkvLayout", lambda p: (_ for _ in ()).throw(st.Unsupported("mp4")))  # no readable donor
    assert m4._donor_meta(orig, vt, v, rv, "r.mp4", 2, 8, 0.0, 0.0, 100, 200) == ([_RPU(77)], None)


def test_own_meta_falls_back_to_the_files_head_without_b():
    pic = (1, 0, True, st.length_prefixed([bytes([1 << 1, 1, 0])], 4), 0)
    head = (1, 0, True, st.length_prefixed([bytes([1 << 1, 1, 0]), _RPU(5)], 4), 0)
    orig = SimpleNamespace(end=10**9, clusters=lambda a, b, strict=False: [(0, 0, 0, [head if a == 0 and b < 100 else pic])])
    assert st.own_meta(orig, [(0, 0), (1, 50), (2, 60)], 1, 100, 4, back=2) == [_RPU(5)]


def test_own_meta_reads_nothing_past_a_once_one_kind_is_found_before_it():
    """a profile 8 file without HDR10+: its RPU before A is enough; no read after B or of the head"""
    pic = (1, 0, True, st.length_prefixed([bytes([1 << 1, 1, 0]), _RPU(9)], 4), 0)
    reads = []
    orig = SimpleNamespace(end=10**9, clusters=lambda a, b, strict=False: reads.append((a, b)) or [(0, 0, 0, [pic])])
    assert st.own_meta(orig, [(0, 0), (1, 50), (2, 200), (3, 250)], 1, 100, 4, back=2, B=200) == [_RPU(9)]
    assert reads == [(0, 100)]


# ---- the speed of an MP4 live rebuild (12-22 F3: 0.15x real time, passes of whole UHD GOPs)

def test_a_gop_starts_at_the_qp_its_slot_size_asks_for():
    # the last GOP's P frames: the smaller the slot the higher the QP they ended at, 3 QP a halving of the slot
    pts = [(z, round(40 - 0.5 * 6 * (z.bit_length() - 12))) for z in (4096, 8192, 16384, 32768, 65536, 131072, 4096, 16384)]
    a, s = m4._fit_qp(pts, passes=3)
    assert 2.5 < s < 3.5
    got = [m4._seed_qp((a, s), z, 26) for z, _q in pts]
    assert all(g >= q - 1 for g, (_z, q) in zip(got, pts))  # the line covers the frames it was fitted on
    assert m4._seed_qp((a, s), 4096, 26) > m4._seed_qp((a, s), 131072, 26)
    assert m4._seed_qp(None, 5, 26) == 26 and m4._seed_qp((70, 0), 5, 26) == 51 and m4._seed_qp((-9, 0), 5, 26) == 10


def test_a_type_with_few_frames_starts_at_a_flat_qp_over_nine_in_ten():
    a, s = m4._fit_qp([(100, 30), (900, 31), (50, 36)], passes=2)
    assert s == 0 and 30 <= a <= 36
    assert m4._fit_qp([], 2) is None


def test_a_gop_that_fit_at_once_with_room_to_spare_starts_the_next_one_lower():
    pts = [(1000 * (i + 1), 30) for i in range(10)]
    assert m4._fit_qp(pts, 1, 0.7)[0] == m4._fit_qp(pts, 2, 0.7)[0] - 1
    assert m4._fit_qp(pts, 1, 0.99)[0] == m4._fit_qp(pts, 2, 0.99)[0]  # a frame near its slot: no room to give back


def _pool_S(ngop, qp_model):
    offs = [i * 100 for i in range(ngop + 1)]
    return SimpleNamespace(
        chunks=[dict(i0=0, i1=ngop)], qsv=(2, 2), qp_model=qp_model, pilot=False, vfr=True, kept=SimpleNamespace(hashes={}, read=lambda a, b, aud=None: b"k" * (b - a)),
        ivs=[dict(s=i, e=i + 1, pos=offs[i], end_pos=offs[i + 1]) for i in range(ngop)], orig=SimpleNamespace(offs=offs))


def _fake_run(S, live, seen, hold=0.05, done=None):
    def run(S_, gs, side=1):
        live.append(1)
        seen.append(len(live))
        if done is not None:
            seen[-1] = (len(live), len(done))  # how many runs had returned when this one started
        time.sleep(hold)
        live.pop()
        if done is not None:
            done.append(1)
        S_.qp_model["P"] = (30, 0)
        return [([b"x" * 100], {"gop": g, "passes": 1, "wall_s": hold}) for g in gs]
    return run


def test_gops_encode_side_by_side_but_never_more_than_jobs(monkeypatch):
    live, seen = [], []
    S = _pool_S(9, {"P": (30, 0)})
    monkeypatch.setattr(m4, "JOBS", 3)
    monkeypatch.setattr(m4, "_encode_run", _fake_run(S, live, seen))
    lo, blob, rep = m4.build_chunk(S, 0)
    assert (lo, len(blob), len(rep)) == (0, 900, 9) and max(seen) == 3


def test_the_first_gop_of_a_rebuild_goes_alone_so_the_rest_start_near_their_qps(monkeypatch):
    live, seen, done = [], [], []
    S = _pool_S(6, {})
    monkeypatch.setattr(m4, "JOBS", 3)
    monkeypatch.setattr(m4, "_encode_run", _fake_run(S, live, seen, done=done))
    _lo, _blob, rep = m4.build_chunk(S, 0)
    assert seen[0] == (1, 0) and all(d >= 1 for _l, d in seen[1:])  # no run started before the first returned
    assert max(lv for lv, _d in seen) > 1 and [r["gop"] for r in rep] == list(range(6))  # in order, however they ran


def test_a_first_gop_that_leaves_no_model_does_not_make_every_chunk_go_alone(monkeypatch):
    live, seen, done = [], [], []
    S = _pool_S(6, {})
    monkeypatch.setattr(m4, "JOBS", 3)
    run = _fake_run(S, live, seen, done=done)
    monkeypatch.setattr(m4, "_encode_run", lambda S_, gs, side=1: (lambda r: (S_.qp_model.clear(), r)[1])(run(S_, gs)))  # a model never comes
    m4.build_chunk(S, 0)
    seen.clear()
    done.clear()
    m4.build_chunk(S, 0)
    assert max(lv for lv, _d in seen) > 1 and seen[1][1] == 0  # the second chunk's runs overlap from the start


def test_spools_in_memory_are_counted_before_they_are_written(tmp_path, monkeypatch):
    S = SimpleNamespace(work=str(tmp_path))
    monkeypatch.setattr(m4, "_free", lambda p: 5000)
    held0 = m4._SPOOL["held"]
    a, ha = m4._spool_open(S, 2000)  # 4000 + 0 < 5000: in memory
    b, hb = m4._spool_open(S, 2000)  # 4000 + 2000 held: all three together would not fit
    assert (ha, hb) == (2000, 0) and os.path.dirname(b) == str(tmp_path) and os.path.dirname(a) == "/dev/shm"
    c, hc = m4._spool_open(S, 10, shm_ok=False)
    assert hc == 0 and os.path.dirname(c) == str(tmp_path)
    for p, h in ((a, ha), (b, hb), (c, hc)):
        m4._spool_close(p, h)
    assert m4._SPOOL["held"] == held0 and not os.path.exists(a)


def test_spools_left_by_a_process_that_is_gone_are_removed_before_the_first_spool(tmp_path, monkeypatch):
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    gone, live = "/dev/shm/spool-%d-gone0000" % p.pid, "/dev/shm/spool-%d-live0000" % os.getppid()
    for f in (gone, live):
        open(f, "wb").close()
    monkeypatch.setitem(m4._SPOOL, "swept", False)
    try:
        a, _h = m4._spool_open(SimpleNamespace(work=str(tmp_path)), 10, shm_ok=False)
        m4._spool_close(a, 0)
        # a hard stop runs no finally, so its spools held RAM for good; a living maker's spool is its own
        assert not os.path.exists(gone) and os.path.exists(live) and os.path.basename(a).startswith("spool-%d-" % os.getpid())
    finally:
        for f in (gone, live):
            st._rm_quiet(f)


def test_a_spool_that_cannot_be_made_holds_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(m4, "_free", lambda p: 10 ** 9)
    monkeypatch.setattr(m4.tempfile, "mkstemp", lambda **kw: (_ for _ in ()).throw(OSError("no inodes")))
    held0 = m4._SPOOL["held"]
    with pytest.raises(OSError):
        m4._spool_open(SimpleNamespace(work=str(tmp_path)), 2000)
    assert m4._SPOOL["held"] == held0


def test_the_progress_line_gives_seconds_and_passes_a_gop():
    from tiering.offload import livestitch as ls
    assert ls._gop_text({"gops": 0}, 24) == ""
    t = ls._gop_text({"gops": 4, "passes": 6, "gop_s": 40.0, "dec_s": 12.0, "enc_s": 24.0, "frames": 320}, Fraction(24))
    assert "10.0 s each" in t and "1.5 passes" in t and "0.3x" in t


# ---- ExtBRC (qsvenc extbrc=1: one pass fits each frame to the budget in the list's 5th column) and the frozen-frame rules

SLOTS = (300, 220, 160, 100, 80, 220, 160)  # decode order; types I P B b b P B, ranks 0 4 2 1 3 6 5


def _xb_gop(tmp_path, monkeypatch, au_at, sizes=SLOTS, extbrc=True, nal=None, fail=None, model=None, cap=lambda k: 51, calls=None, spool_fail=False, spools=None, why=None):
    """a GOP of seven frames through a fake qsvenc; au_at(qp, j, type) is the access unit it would code (None: exactly the budget). With
    extbrc the fake raises a frame's QP until it fits the 5th column, to cap(call number) at most. Returns (out, report, calls, S)"""
    ranks = [0, 4, 2, 1, 3, 6, 5]
    lay = SimpleNamespace(cts=[r * 1000 for r in ranks], syncset={0}, sizes=list(sizes), timescale=24000)
    S = SimpleNamespace(ivs=[{"s": 0, "e": 7}], orig=lay, vt={"codec": m4.AVC}, lock=threading.Lock(), qp_seed={}, clk=0, voff=0, fr_r=24,
                        vfr=False, work=str(tmp_path), v={"pix_fmt": "yuv420p", "w": 2, "h": 2}, orig_ps=[], pid=None, share_x=[],
                        keep_ps=b"", gpu=True, qsv=(3, 2), extbrc=extbrc, nal=nal, qp_model=model or {})
    calls = [] if calls is None else calls
    monkeypatch.setattr(m4, "REFINE_X", 1e-6)
    monkeypatch.setattr(m4, "_dec_cmd", lambda S, ss, n, fps, pad, raw: raw)
    monkeypatch.setattr(m4, "_spool", lambda dec, raw, nf, fsz, err: open(raw, "wb").write(b"x") if fsz else pytest.fail("a spool of pictures of size 0"))
    monkeypatch.setattr(m4, "_qsvenc_cmd", lambda S, lst, es, bf, reorder, raw, fps: [lst, es, "src=" + raw])
    monkeypatch.setattr(m4, "_gpu_aus_why", lambda *a: None)
    if spool_fail:
        def bad_spool(*a):
            raise st.ToolError("ffmpeg exited 1")
        monkeypatch.setattr(m4, "_spool", bad_spool)

    def run_one(enc, err):
        rows = [x.split() for x in open(enc[0])]
        x = len(rows[0]) == 5
        calls.append((rows, enc[2:]))
        if spools is not None:  # the spool's size at the moment qsvenc runs
            src = next((a[4:] for a in enc if a.startswith("src=")), None)  # none on a nal= pass
            spools.append(None if src is None else os.path.getsize(src) if src != "-" else -1)
        if x and fail and fail(len(calls)):
            raise st.ToolError("qsvenc exited 1" + (why if why is not None else ": qsvenc: nal= decode" if any(a.startswith("nal=") for a in enc) else ""))
        fr = []
        with open(enc[1], "wb") as f:
            for j, row in enumerate(rows):
                t, q = row[1], int(row[2])
                size = au_at(q, j, t)
                if size is None:
                    size = int(row[4])
                while x and size > int(row[4]) and q < cap(len(calls)):
                    q += 1
                    size = au_at(q, j, t)
                f.write(b"\0\0\0\1" + (b"\x65\x88" if t == "I" else b"\x41\xc0") + b"\x11" * (size - 6))
                fr.append("%d %d %d 0 %d\n" % (j, size, q, int(x and size > int(row[4]))))
        if x:
            open(enc[1] + ".fr", "w").writelines(fr)
    monkeypatch.setattr(m4, "_run_one", run_one)
    try:
        out, rep = m4._encode_gop(S, 0)
    except st.ToolError as e:
        e.S = S
        raise
    assert [len(b) for b in out] == list(sizes)
    return out, rep, calls, S


def _au(base):
    return lambda q, j, t: max(70, round(base * 2 ** ((26 - q) / 6)))


def test_qsvenc_x_adds_extbrc_and_nal_in_place_of_src(monkeypatch):
    monkeypatch.setattr(m4, "XB_FILL", 0.9)
    S = SimpleNamespace(v={"w": 2, "h": 2})
    cmd = m4._qsvenc_x(S, ["l", "o", "src=raw", "w=2"])
    assert cmd[:4] == ["l", "o", "src=raw", "w=2"] and "extbrc=1" in cmd and "fill=0.9" in cmd and "trellis=0" in cmd and "tu=4" in cmd
    cmd = m4._qsvenc_x(S, ["l", "o", "src=raw", "w=2"], "x.nal", 61)
    assert "src=raw" not in cmd and cmd[-2:] == ["nal=x.nal", "npic=61"] and "extbrc=1" in cmd


def test_extbrc_gop_codes_the_budget_in_one_call_and_the_budget_leaves_room_for_the_sample(tmp_path, monkeypatch):
    # the fake codes exactly the budget it is given: the sample (length prefix, PPS id byte, the first one's sets) must still fit its slot
    out, rep, calls, S = _xb_gop(tmp_path, monkeypatch, lambda q, j, t: None)
    assert len(calls) == 1 and rep["passes"] == 1 and rep["extbrc"] == 1
    assert all(len(r) == 5 for r in calls[0][0]) and "extbrc=1" in calls[0][1]
    for j, r in enumerate(calls[0][0]):
        assert int(r[4]) == SLOTS[j] - m4.FILL_MIN[m4.AVC] - 3 - (2 + m4.PPS_ROOM if j == 0 else 0)


def test_extbrc_gop_in_one_call_when_every_frame_fits(tmp_path, monkeypatch):
    out, rep, calls, S = _xb_gop(tmp_path, monkeypatch, _au(60))
    assert len(calls) == 1 and rep["frozen"] == 0 and S.extbrc


def test_a_frame_over_at_qp_51_goes_to_the_freeze_rules(tmp_path, monkeypatch):
    # the P frame in slot 220 cannot be coded under 400 bytes at any QP; the rest fit
    calls = []  # the frame's picture is the anchor's once frozen: small again after the passes the freeze rules take
    out, rep, calls, S = _xb_gop(tmp_path, monkeypatch, lambda q, j, t: 400 if j == 1 and len(calls) < 4 else 70, calls=calls)
    assert rep["passes"] > 1 and rep["frozen"] >= 1


def test_a_failing_extbrc_call_takes_the_gop_on_at_plain_qp_and_three_fails_turn_it_off(tmp_path, monkeypatch):
    out, rep, calls, S = _xb_gop(tmp_path, monkeypatch, _au(60), fail=lambda k: True)
    assert rep["extbrc"] == 0 and S.extbrc and S.xb_fail == 1 and "exited 1" in S.extbrc_why
    assert len(calls[-1][0][0]) == 4  # the pass that fitted it had no budget column
    S.xb_fail = m4.XB_FAILS - 1
    m4._encode_gop(S, 0)
    assert S.xb_fail == m4.XB_FAILS and not S.extbrc


def test_extbrc_off_runs_plain_cqp(tmp_path, monkeypatch):
    out, rep, calls, S = _xb_gop(tmp_path, monkeypatch, _au(60), extbrc=False)
    assert rep["extbrc"] == 0 and all(len(c[0][0]) == 4 for c in calls)


def test_continuation_passes_seed_with_the_qps_extbrc_ended_on_and_keep_fitting_frames(tmp_path, monkeypatch):
    # call 1 stops raising at QP 30 and leaves the P frame over; call 2 goes on from the QPs call 1 ended on
    out, rep, calls, S = _xb_gop(tmp_path, monkeypatch, lambda q, j, t: 70 if q >= 51 or j != 1 else 400, cap=lambda k: 30 if k == 1 else 51)
    assert len(calls) == 2 and rep["extbrc"] == 1 and rep["frozen"] == 0
    assert int(calls[1][0][1][2]) >= 30 and int(calls[1][0][0][2]) <= 30 + 1 and len(calls[1][0][0]) == 5


def test_read_fr_refuses_a_short_or_misnumbered_sidecar(tmp_path):
    p = str(tmp_path / "a.fr")
    open(p, "w").write("# header\n0 100 30 0 0\n1 90 31 2 0\n")
    assert m4._read_fr(p, 2) == [(100, 30, 0, 0), (90, 31, 2, 0)]
    for body in ("0 100 30 0 0\n", "1 100 30 0 0\n0 1 1 1 1\n", "0 100 30 0\n1 1 1 1\n", "x\n"):
        open(p, "w").write(body)
        with pytest.raises(st.ToolError):
            m4._read_fr(p, 2)
    with pytest.raises(st.ToolError):
        m4._read_fr(str(tmp_path / "none.fr"), 2)


def _floor_au(q, j, t):
    return round(10 * 2 ** ((51 - q) / 6))  # 10 bytes at QP 51, doubling every 6 QP lower


def test_a_tiny_slot_is_seeded_at_qp_51_and_no_other_slot_is(tmp_path, monkeypatch):
    # the 28 and 29 byte slots (ranks 3 and 5 here: j 3 and 4) leave 22 and 23 bytes: under three floors of 8
    out, rep, calls, S = _xb_gop(tmp_path, monkeypatch, _floor_au, sizes=(300, 220, 160, 28, 29, 220, 160), extbrc=False)
    q = {int(r[0]): int(r[2]) for r in calls[0][0]}
    assert q[1] == q[3] == 51 and q[0] < 51 and q[4] < 51 and q[2] < 51


def test_an_over_tiny_frame_jumps_to_qp_51_in_one_step(tmp_path, monkeypatch):
    # rank 3's slot (33) is no tiny one next to the default floor, but the 51 pass of rank 1 (slot 28) shows the floor is 15 bytes: the next
    # pass has rank 3 at 51, not a step up
    out, rep, calls, S = _xb_gop(tmp_path, monkeypatch, _floor_au, sizes=(300, 220, 160, 28, 33, 220, 160), extbrc=False)
    assert {int(r[0]): int(r[2]) for r in calls[0][0]}[3] < 51
    assert {int(r[0]): int(r[2]) for r in calls[1][0]}[3] == 51 and rep["frozen"] == 0


def test_a_frame_is_never_frozen_before_it_was_tried_at_qp_51(tmp_path, monkeypatch):
    # the P frame fits at 51 only; the old passes ran out below it and froze the frame
    out, rep, calls, S = _xb_gop(tmp_path, monkeypatch, lambda q, j, t: 70 if q >= 51 or j != 1 else 1000, extbrc=False)
    assert rep["frozen"] == 0 and {int(r[0]): int(r[2]) for r in calls[-1][0]}[4] == 51


def test_the_spool_path_runs_extbrc_with_src_and_no_nal(tmp_path, monkeypatch):
    out, rep, calls, S = _xb_gop(tmp_path, monkeypatch, _au(60))
    args = calls[0][1]
    assert args[0].startswith("src=") and not any(a.startswith("nal=") for a in args) and rep["nal"] == 0 and rep["extbrc"] == 1


def test_a_nal_gop_asks_for_the_picture_count_and_a_failure_falls_back_to_the_spool(tmp_path, monkeypatch):
    cut = []
    monkeypatch.setattr(m4, "_cut_nal", lambda S, g, path: (cut.append(path), open(path, "wb").write(b"x"), (path, 1, 9))[2])
    out, rep, calls, S = _xb_gop(tmp_path, monkeypatch, _au(60), nal=SimpleNamespace(lock=threading.Lock()), fail=lambda k: k == 1)
    assert any(a == "nal=" + cut[0] for a in calls[0][1]) and "npic=9" in calls[0][1] and not any(a.startswith("src=") for a in calls[0][1])
    assert not any(a.startswith("nal=") for a in calls[-1][1]) and rep["nal"] == 0 and rep["extbrc"] == 1
    assert S.extbrc and getattr(S, "xb_fail", 0) == 0  # a nal= failure is not an ExtBRC failure


def test_a_device_failure_on_a_nal_pass_counts_as_an_extbrc_failure_at_once(tmp_path, monkeypatch):
    monkeypatch.setattr(m4, "_cut_nal", lambda S, g, path: (open(path, "wb").write(b"x"), (path, 1, 9))[1])
    out, rep, calls, S = _xb_gop(tmp_path, monkeypatch, _au(60), nal=SimpleNamespace(lock=threading.Lock()), fail=lambda k: k == 1, why=": MFX_ERR_DEVICE_FAILED")
    assert S.xb_fail == 1 and not any(len(c[0][0]) == 5 and not any(a.startswith("nal=") for a in c[1]) for c in calls)  # no spool retry with ExtBRC


def test_runs_are_singletons_with_a_nal_source():
    S = SimpleNamespace(qsv=(3, 2), vfr=False, nal=object())
    assert m4._runs(S, [0, 1, 2]) == [[0], [1], [2]]


# ---- the nal= source: what _nal_plan accepts and which bytes and picture counts _cut_nal hands qsvenc

SPS, PPS = b"\x67\x42\x00\x1e\xaa", b"\x68\xce\x3c\x80"


class _FakeRepl:
    """an in-memory replacement MP4 of one AVC track: decode-order samples (cts in ticks, IDR or not), 4-byte lengths"""
    def __init__(self, cts, idr, sync, step=1000, ts=24000):
        self.f = io.BytesIO()
        self.timescale, self.cts, self.sync, self.vtrack = ts, list(cts), list(sync), 0
        self.dts = [i * step for i in range(len(cts))]
        self.sizes, self.offs, self.data = [], [], b""
        for i in range(len(cts)):
            s = (2).to_bytes(4, "big") + bytes([0x65 if i in idr else 0x41, i])
            self.offs.append(len(self.data))
            self.sizes.append(len(s))
            self.data += s
        cp = bytes([1, 66, 0, 30, 0xFF, 0xE1]) + len(SPS).to_bytes(2, "big") + SPS + b"\x01" + len(PPS).to_bytes(2, "big") + PPS
        self.tracks = {0: {"codec": m4.AVC, "entries": 1, "private": cp}}

    def _read(self, pos, n):
        return self.data[pos:pos + n]

    def annexb(self, picks):
        return b"".join(b"\0\0\0\1" + x for x in [SPS, PPS] + [self.data[self.offs[i] + 4:self.offs[i] + self.sizes[i]] for i in picks])


def _plain(n=30, idr=(0, 10, 20)):
    return _FakeRepl([i * 1000 for i in range(n)], set(idr), idr)


def _nal_S(plan, orig_cts, tmp_path, w=2, h=2):
    return SimpleNamespace(nal=plan, ivs=[{"s": 0, "e": len(orig_cts)}], orig=SimpleNamespace(cts=list(orig_cts), timescale=24000), clk=0, voff=0, fr_r=24,
                           v={"fps": 24, "w": w, "h": h}, work=str(tmp_path), lock=threading.Lock())


def _plan_nal(monkeypatch, repl, rv=None, v=None, w=2, h=2, **kw):
    monkeypatch.setattr(m4, "Mp4Layout", lambda path: repl)
    monkeypatch.setattr(m4, "_clock", lambda path, lay, k: 0.0)
    rv = dict({"codec_name": "h264", "pix_fmt": "yuv420p", "width": w, "height": h}, **(rv or {}))
    return m4._nal_plan("r.mp4", rv, dict({"fps": 24, "pix_fmt": "yuv420p"}, **(v or {})), False, {"w": w, "h": h}, 0.0, 0.0, {})


def _cut(monkeypatch, tmp_path, repl, orig_cts):
    plan, why = _plan_nal(monkeypatch, repl)
    assert plan, why
    S = _nal_S(plan, orig_cts, tmp_path)
    got = m4._cut_nal(S, 0, str(tmp_path / "g.nal"))
    return got, open(got[0], "rb").read() if got else None


def test_nal_gop_aligned_with_the_replacements_idr_hands_qsvenc_exactly_its_samples(monkeypatch, tmp_path):
    r = _plain()
    got, blob = _cut(monkeypatch, tmp_path, r, [i * 1000 for i in range(10, 20)])
    assert got[1:] == (0, 10) and blob == r.annexb(range(10, 20))


def test_nal_gop_starting_after_the_replacements_idr_decodes_from_it_and_names_the_pictures_before(monkeypatch, tmp_path):
    r = _plain()
    got, blob = _cut(monkeypatch, tmp_path, r, [i * 1000 for i in range(14, 24)])
    assert got[1:] == (4, 14) and blob == r.annexb(range(10, 24))  # pre 4: qsvenc's pictures 0-3 are not ours


def test_nal_gop_after_a_non_idr_sync_with_leading_pictures_decodes_from_the_idr_before(monkeypatch, tmp_path):
    # decode order: IDR(0) P(3) B(1) B(2) I(6, not IDR) B(4) B(5) P(9) B(7) B(8): display 6-9 is picture 4, 8, 9, 7 in decode order
    r = _FakeRepl([0, 3000, 1000, 2000, 6000, 4000, 5000, 9000, 7000, 8000], {0}, [0, 4])
    got, blob = _cut(monkeypatch, tmp_path, r, [6000, 7000, 8000, 9000])
    assert got[1:] == (6, 10) and blob == r.annexb(range(10))  # all ten decoded, six shown before ours
    got, blob = _cut(monkeypatch, tmp_path, r, [4000, 5000, 6000, 7000])  # starting in the leading pictures
    assert got[1:] == (4, 9) and blob == r.annexb(range(9))  # the last picture shown (7) is the 9th decoded


def test_nal_gop_with_no_idr_to_decode_from_takes_the_spool(monkeypatch, tmp_path):
    r = _FakeRepl([0, 3000, 1000, 2000, 6000, 4000, 5000, 9000, 7000, 8000], set(), [0, 4])
    assert _cut(monkeypatch, tmp_path, r, [6000, 7000, 8000, 9000])[0] is None


@pytest.mark.parametrize("shift, want", [(-400, (0, 10)), (250, (0, 10)), (700, (1, 11)), (400, None)])
def test_nal_gop_pairs_each_picture_with_the_replacements_nearest_in_time_or_takes_the_spool(monkeypatch, tmp_path, shift, want):
    # 0.7 frame later: the nearest picture is the next one, so one is decoded ahead of ours; 0.4 later: the decode starts 0.3 frame early,
    # at the next picture, which is 0.6 frame off: refused, never fed the wrong picture
    got, _ = _cut(monkeypatch, tmp_path, _plain(), [i * 1000 + shift for i in range(10, 20)])
    assert (got[1:] if got else None) == want


def test_nal_gop_whose_pace_drifts_from_the_replacements_takes_the_spool(monkeypatch, tmp_path):
    assert _cut(monkeypatch, tmp_path, _plain(), [10000 + i * 1100 for i in range(10)])[0] is None  # 0.9 frame off by the last picture


def test_nal_gop_running_past_the_replacements_end_takes_the_spool(monkeypatch, tmp_path):
    assert _cut(monkeypatch, tmp_path, _plain(), [i * 1000 for i in range(25, 35)])[0] is None


@pytest.mark.parametrize("rv, v, w, why", [
    ({"codec_name": "hevc"}, None, 2, "hevc"),
    ({"pix_fmt": "yuv420p10le"}, None, 2, "yuv420p10le"),
    (None, {"pre_vf": "scale=4:4"}, 2, "filter"),
    (None, {"fit": True}, 2, "filter"),
    (None, {"fake_il": 1}, 2, "filter"),
    (None, {"space": "bt2020nc", "donor": {"space": "smpte170m", "range": None}}, 2, "filter"),  # another matrix: the converting decode
    (None, {"range": "tv", "donor": {"space": None, "range": "pc"}}, 2, "filter"),
    ({"width": 4}, None, 2, "size"),
])
def test_nal_plan_refuses_what_qsvenc_would_not_see_as_ffmpeg_does(monkeypatch, rv, v, w, why):
    r = _plain()
    plan, got = _plan_nal(monkeypatch, r, rv=rv, v=v)
    assert plan is None and why in got


def test_nal_plan_refuses_a_replacement_with_another_frame_rate_of_its_own(monkeypatch):
    r = _FakeRepl([i * 1000 for i in range(30)], {0}, [0], step=800)  # 30 fps against our 24
    plan, got = _plan_nal(monkeypatch, r)
    assert plan is None and "frame rate" in got and r.f.closed


def test_nal_plan_accepts_a_plain_replacement_and_keeps_its_layout_open(monkeypatch):
    r = _plain()
    plan, why = _plan_nal(monkeypatch, r)
    assert why is None and plan.lay is r and not r.f.closed and plan.ps == [SPS, PPS] and plan.nl == 4


def test_a_gop_nal_cannot_cut_takes_the_spool_with_no_nal_argument(tmp_path, monkeypatch):
    monkeypatch.setattr(m4, "_cut_nal", lambda S, g, path: None)
    out, rep, calls, S = _xb_gop(tmp_path, monkeypatch, _au(60), nal=SimpleNamespace(lock=threading.Lock()))
    assert calls[0][1][0].startswith("src=") and not any(a.startswith("nal=") for a in calls[0][1]) and rep["nal"] == 0


def test_a_nal_gop_needing_a_second_pass_without_extbrc_continuation_goes_on_from_the_spool(tmp_path, monkeypatch):
    monkeypatch.setattr(m4, "XB_CONT", 0)
    monkeypatch.setattr(m4, "_cut_nal", lambda S, g, path: (open(path, "wb").write(b"x"), (path, 1, 9))[1])
    spools = []
    out, rep, calls, S = _xb_gop(tmp_path, monkeypatch, lambda q, j, t: 70 if q >= 51 or j != 1 else 400, nal=SimpleNamespace(lock=threading.Lock()),
                                 cap=lambda k: 30 if k == 1 else 51, spools=spools)
    assert len(calls) >= 2 and "npic=9" in calls[0][1] and calls[1][1][0].startswith("src=") and not any(a.startswith("nal=") for a in calls[1][1])
    assert rep["frozen"] == 0 and getattr(S, "xb_fail", 0) == 0
    assert spools[1] > 0  # a spool was decoded for the pass, not src=-


def test_a_failed_spool_decode_of_a_plain_gop_raises_and_is_no_extbrc_failure(tmp_path, monkeypatch):
    with pytest.raises(st.ToolError) as e:
        _xb_gop(tmp_path, monkeypatch, _au(60), spool_fail=True)
    assert getattr(e.value.S, "xb_fail", 0) == 0 and e.value.S.extbrc


@NEED_FF
def test_a_plan_that_refuses_after_the_nal_plan_closes_the_replacements_file(tmp_path, monkeypatch):
    orig, repl = _fixture(tmp_path, AVC_OG)
    monkeypatch.setattr(st, "find_offset", lambda *a: 0.0)
    monkeypatch.setattr(st, "video_align", lambda *a, **k: (0.0, 1.0))
    data = orig.read_bytes()
    m = m4.Mp4Layout(str(orig))
    try:
        lo, hi = m.offs[m.sync[0]], m.offs[m.sync[-1]]
        a = SimpleNamespace(orig=str(orig), repl=str(repl), at=lo, to=hi, subs=_kept(tmp_path, data, m, lo, hi))
    finally:
        m.f.close()
    f = io.BytesIO()
    monkeypatch.setattr(st, "cpu_encode", lambda: False)  # the GPU path, with its gates and the encoder faked
    monkeypatch.setattr(st, "hw_dec", lambda: ["-hwaccel", "qsv"])
    monkeypatch.setattr(st, "_mkv_gpu_blocker", lambda vt, only_qsv=False: None)
    monkeypatch.setattr(st, "gpu_video_filter", lambda v, pf: None)
    monkeypatch.setattr(m4, "_gpu_gop_why", lambda *a, **k: None)
    monkeypatch.setattr(m4, "_gop_why", lambda *a, **k: None)  # the recorded clip is open-GOP; only the order of steps matters here
    monkeypatch.setattr(st, "junction_at_b", lambda *a: ([], [], [], None))
    monkeypatch.setattr(m4, "_held_why", lambda *a: None)
    monkeypatch.setattr(st, "donor_gpu_blocker", lambda rv: None)
    monkeypatch.setattr(m4, "_donor_gpu_why", lambda rv: None)
    monkeypatch.setattr(m4.shutil, "which", lambda n: "/usr/local/bin/qsvenc" if n == "qsvenc" else None)
    monkeypatch.setattr(m4, "EXTBRC", "auto")
    monkeypatch.setattr(m4, "_nal_plan", lambda *x: (SimpleNamespace(lay=SimpleNamespace(f=f)), None))

    def refuse(*x):
        raise st.Refuse("a later step refuses")
    monkeypatch.setattr(st, "pick_ps_ids", refuse)
    with pytest.raises(st.Refuse, match="a later step refuses"):
        m4.plan(a, {}, str(tmp_path / "w"))
    assert f.closed


def test_a_built_piece_leaves_its_timings_and_raises_the_encode_clock(monkeypatch):
    S = _pool_S(4, {"P": (30, 0)})
    monkeypatch.setattr(m4, "JOBS", 2)
    monkeypatch.setattr(m4, "_encode_run", _fake_run(S, [], [], hold=0.02))
    m4.build_chunk(S, 0)
    t = S.piece_times
    assert t["runs"] > 0 and t["slowest"]["wall_s"] == 0.02 and {"pilot", "audio", "join", "shm", "disk"} <= set(t)
    first = S.clock["enc_wall"]
    assert first >= t["runs"]
    m4.build_chunk(S, 0)
    assert S.clock["enc_wall"] > first


def test_spools_are_counted_by_where_they_went(tmp_path):
    S = SimpleNamespace(work=str(tmp_path))
    for _ in range(3):
        m4._spool_close(*m4._spool_open(S, 10, shm_ok=False))
    assert S.spools == {"shm": 0, "disk": 3}


def _atrack(first_s, n, ticks=1024, rate=48000, off0=0, step=100):
    return dict(timescale=rate, spf_ticks=ticks, dts=[round(first_s * rate) + i * ticks for i in range(n)],
                offs=[off0 + i * step for i in range(n)])


def test_seam_audio_reach_audio_stored_ahead_of_its_video():
    # 28 frames from the tail seam (100 s) on are stored inside the stretch [1000, 5000)
    t = _atrack(99.0, 300)
    t["offs"] = [9000] * 300
    first = round(1.0 * 48000 / 1024)
    for i in range(first, first + 28):
        t["offs"][i] = 2000
    ra, rb = m4.seam_audio_reach(SimpleNamespace(atracks={1: t}), 1000, 5000, 60.0, 100.0)
    assert ra == 0 and rb == pytest.approx((t["dts"][first + 27] + 1024) / 48000 - 100.0)
    assert 0.5 < rb < 0.7
    rep = {}
    pre, post = m4.seam_margins(ra, rb, rep)
    assert pre == 2.0 and post == pytest.approx(rb + 0.25) and rep["seam_audio"]["post_s"] == round(post, 3)


def test_seam_margins_default_grow_and_clamp():
    assert m4.seam_margins(0.0, 0.0, {}) == (2.0, 0.5)
    assert m4.seam_margins(3.0, 0.0, {}) == (3.25, 0.5)
    rep = {}
    assert m4.seam_margins(0.0, 9.0, rep) == (2.0, m4.SEAM_AUDIO_MAX_S)  # no refusal: the audio match decides
    assert "9.0 s" in rep["warnings"][0]
    assert m4.seam_margins(5.0, 0.0, {}) == (m4.SEAM_AUDIO_MAX_S, 0.5)


def test_seam_audio_reach_audio_stored_behind_its_video():
    t = _atrack(50.0, 600)
    t["offs"] = [10 + i * 10 for i in range(600)]  # all inside the stretch
    ta = 60.0
    ra, rb = m4.seam_audio_reach(SimpleNamespace(atracks={1: t}), 0, 10 ** 6, ta, 100.0)
    assert ra > 9.0  # frames from 10 s before the seam are stored in it
    t["offs"] = [10 + i * 10 if (t["dts"][i] / 48000) > 59.3 else 10 ** 7 for i in range(600)]
    ra, rb = m4.seam_audio_reach(SimpleNamespace(atracks={1: t}), 0, 10 ** 6, ta, 100.0)
    assert ra == pytest.approx(60.0 - t["dts"][next(i for i in range(600) if t["dts"][i] / 48000 > 59.3)] / 48000)


def test_seam_audio_reach_compares_on_ffmpegs_clock():
    t = _atrack(99.0, 300)
    t["offs"] = [9000] * 300
    first = round(1.0 * 48000 / 1024)
    for i in range(first, first + 28):
        t["offs"][i] = 2000
    ra0, rb0 = m4.seam_audio_reach(SimpleNamespace(atracks={1: t}), 1000, 5000, 60.0, 100.0)
    ra, rb = m4.seam_audio_reach(SimpleNamespace(atracks={1: t}), 1000, 5000, 60.0, 100.0, lambda _t, _i: 0.3)
    assert rb == pytest.approx(rb0 + 0.3) and ra == 0  # an audio clock 0.3 s later moves the zeroed frames 0.3 s further out
    t["offs"] = [10 + i * 10 for i in range(300)]
    assert m4.seam_audio_reach(SimpleNamespace(atracks={1: t}), 0, 10 ** 6, 100.0, 200.0, lambda _t, _i: -4.0)[0] > 0


def test_seam_audio_reach_counts_a_sound_track_mp4audio_cannot_make():
    t = _atrack(99.0, 300)
    t["offs"] = [2000] * 300
    assert m4.seam_audio_reach(SimpleNamespace(atracks={}, araw=t), 1000, 5000, 60.0, 100.0)[1] > 0.5


def test_seam_audio_reach_no_crossing_is_zero():
    t = _atrack(0.0, 5000)
    t["offs"] = [i for i in range(5000)]  # the stretch [10**6, 2*10**6) holds no sample
    assert m4.seam_audio_reach(SimpleNamespace(atracks={1: t}), 10 ** 6, 2 * 10 ** 6, 60.0, 100.0) == (0.0, 0.0)
