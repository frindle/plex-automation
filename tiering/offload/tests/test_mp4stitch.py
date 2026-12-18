"""mp4stitch: frame types and coded order, access-unit split, filler, the y4m relay. Pure Python, no ffmpeg."""
import io
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from tiering.offload import mp4stitch as m4  # noqa: E402
from tiering.offload import stitch as st  # noqa: E402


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


def test_an_encoder_hung_after_its_last_frame_fails_the_encode_and_does_not_stall(tmp_path, monkeypatch):
    monkeypatch.setattr(m4, "ENC_DRAIN_S", 1)
    dec = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'YUV4MPEG2 W2 H2 F25:1 C420\\nFRAME\\n' + bytes(6))"]
    enc = [sys.executable, "-c", "import sys, time; sys.stdin.buffer.read(); time.sleep(600)"]
    with pytest.raises(st.ToolError, match="still running 1 s after its last frame"):
        m4._run_pair(dec, enc, 1, {}, set(), 1, str(tmp_path / "err"))


def test_a_hung_tool_run_with_a_timeout_fails_instead_of_stalling():
    with pytest.raises(st.ToolError, match="still running after 1 s"):
        st.run([sys.executable, "-c", "import time; time.sleep(600)"], timeout=1)
