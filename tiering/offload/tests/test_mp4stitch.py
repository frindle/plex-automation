"""mp4stitch: frame types and coded order, access-unit split, filler, the y4m relay. Pure Python, no ffmpeg."""
import io
import os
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


def test_open_layout_sends_mp4_to_mp4stitch(tmp_path):
    p = tmp_path / "a.mp4"
    p.write_bytes(b"\0\0\0\x18ftypisom" + b"\0" * 64)
    with pytest.raises(st.Unsupported, match="moov"):
        st.open_layout(str(p))
    assert st.rebuild_blockers(str(p)).startswith("mp4 stitch cannot read")
