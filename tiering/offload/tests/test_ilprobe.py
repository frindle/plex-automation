"""ilprobe and the scan flags stitch reads: VUI field_seq / frame_field_info, picture timing SEI, MBAFF. Pure Python."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

from tiering.offload import ilprobe  # noqa: E402
from tiering.offload import stitch as st  # noqa: E402
from tiering.offload.tests.test_fakeil import _rbsp  # noqa: E402


def _bits(s):
    return st.Bits(int(s + "0" * (-len(s) % 8), 2).to_bytes((len(s) + 7) // 8, "big"))


def test_the_vui_field_flags_follow_the_colour_description():
    # vui, no aspect, no overscan, signal type with colour 9 / 16 / 9, chroma location 1 (ue 0, ue 0), neutral 0, field_seq 1, frame_field_info 1
    r = _bits("1" "0" "0" "1" "0000" "1" + format(9, "08b") + format(16, "08b") + format(9, "08b") + "1" "1" "1" "0" "1" "1")
    assert st._vui_colour(r) == (9, 16) and r.scan == (1, 1)
    r = _bits("1" "0" "0" "0" "0" "0" "0" "1")  # no signal type, no chroma location, field_seq 0, frame_field_info 1
    assert st._vui_colour(r) is None and r.scan == (0, 1)


def test_a_vui_that_ends_early_keeps_the_colour_and_has_no_scan():
    r = _bits("1" "0" "0" "1" "0000" "1" + format(1, "08b") + format(1, "08b"))
    r.b = r.b[:4]
    r.scan = None
    assert st._vui_colour(r) == (1, 1) and r.scan is None


def test_the_h264_sps_says_mbaff():
    def sps(fmo, mbaff):
        b = st_ue(0) + st_ue(0) + st_ue(0) + st_ue(0) + st_ue(1) + "0"  # id, frame_num bits, poc type 0 and bits, 1 reference, no gaps
        b += st_ue(1) + st_ue(3) + str(fmo) + ("" if fmo else str(mbaff)) + "1" + "0" + "0"
        return bytes([0x67, 77, 0, 40]) + _rbsp(b)
    assert st.h264_sps_info(sps(1, 0))["mbaff"] == 0
    assert st.h264_sps_info(sps(0, 1))["mbaff"] == 1 and st.h264_sps_info(sps(0, 0))["frame_mbs_only"] == 0


def st_ue(k):
    v, n = st._ue(k)
    return format(v, "0%db" % n)


def test_the_picture_timing_sei_gives_pic_struct():
    sei = bytes([39 << 1, 1, 1, 1, 0x30 | 0x04, 0x80])  # payload type 1, size 1, pic_struct 3
    assert ilprobe.hevc_pic_struct(sei) == 3
    assert ilprobe.hevc_pic_struct(bytes([39 << 1, 1, 5, 1, 0, 0x80])) is None  # another message
    assert ilprobe.hevc_pic_struct(bytes([1 << 1, 1, 1, 1, 0x30, 0x80])) is None  # not an SEI NAL


def test_an_sei_nal_cut_short_says_nothing():
    """It raised IndexError, which the interlace gate takes for "no blocker": one such NAL in the sample let a file
    with interlaced pic_struct through unread."""
    assert ilprobe.hevc_pic_struct(bytes([39 << 1, 1, 0xFF, 0xFF, 0xFF])) is None  # ends inside the payload type
    assert ilprobe.hevc_pic_struct(bytes([39 << 1, 1, 1, 0xFF, 5])) is None  # picture timing, ends after its size


def _blocker(monkeypatch, vui, form="progressive"):
    from tiering.offload.tests.test_stitch import _hevc_sps_x265
    sps = _hevc_sps_x265(vui=vui)
    monkeypatch.setattr(st, "parse_cp", lambda codec, cp: {"nals": [sps]})
    monkeypatch.setattr(ilprobe, "packets", lambda m: [])
    monkeypatch.setattr(ilprobe, "hevc_form", lambda m, vt, pk: {"form": form})
    return st.hevc_il_blocker(None, {"codec": "V_MPEGH/ISO/HEVC", "private": b""})


def test_hevc_field_pictures_and_interlaced_pic_struct_are_named_blockers(monkeypatch):
    plain = "1" + "0" * 5 + "00"  # a VUI with neither field flag
    assert _blocker(monkeypatch, "0") is None and _blocker(monkeypatch, plain) is None
    assert "field_seq_flag 1" in _blocker(monkeypatch, "1" + "0" * 5 + "10")
    ffip = "1" + "0" * 5 + "01"
    assert _blocker(monkeypatch, ffip, "progressive") is None  # frame_field_info with pic_struct 0 is progressive
    assert "pic_struct SEI" in _blocker(monkeypatch, ffip, "frame pictures, pic_struct says interlaced")

