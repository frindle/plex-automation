"""stitch.py's AV1 path: OBUs, the sequence header and its match check, the key frames at a junction, and
real rebuilds with ffmpeg (an AV1 original, another codec's release as the donor) decoded by libdav1d and libaom."""
import json
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from tiering.offload import stitch as st
from tiering.offload.tests.test_stitch import _track, make_mkv

TOOLS = ("use_128x128_superblock", "enable_filter_intra", "enable_intra_edge_filter", "enable_interintra_compound",
         "enable_masked_compound", "enable_warped_motion", "enable_dual_filter")


def _bits(fields):
    """the bytes of [(value, width)], closed by a one bit and zeros"""
    s = "".join(format(v, "0%db" % n) for v, n in fields) + "1"
    return int(s + "0" * (-len(s) % 8), 2).to_bytes((len(s) + 7) // 8, "big")


def _seq(w=1920, h=1080, depth=10, level=8, timing=False, color=None, **kw):
    """a Main profile sequence header OBU's payload with the tools libsvtav1 preset 10 writes; kw sets others"""
    f = dict(enable_intra_edge_filter=1, enable_warped_motion=1, enable_order_hint=1, enable_ref_frame_mvs=1, enable_cdef=1)
    f.update(kw)
    g = lambda k: f.get(k, 0)  # noqa: E731
    b = [(0, 3), (g("still"), 1), (g("reduced"), 1), (timing, 1)]
    if timing:
        b += [(1001, 32), (24000, 32), (0, 1), (0, 1)]  # no equal_picture_interval, no decoder model
    b += [(0, 1), (g("ops"), 5), (0, 12), (level, 5)] + [(0, 1)] * (level > 7)
    b += [(15, 4), (15, 4), (w - 1, 16), (h - 1, 16), (g("frame_ids"), 1)]
    b += [(g(k), 1) for k in TOOLS] + [(g("enable_order_hint"), 1)]
    if g("enable_order_hint"):
        b += [(g("enable_jnt_comp"), 1), (g("enable_ref_frame_mvs"), 1)]
    b += [(1, 1), (1, 1)]  # every frame chooses its screen content tools and integer MVs
    if g("enable_order_hint"):
        b += [(6, 3)]
    b += [(g("enable_superres"), 1), (g("enable_cdef"), 1), (g("enable_restoration"), 1), (depth > 8, 1), (0, 1)]
    b += [(1, 1)] + [(c, 8) for c in color] if color else [(0, 1)]
    return _bits(b + [(0, 1), (0, 2), (0, 1), (g("film_grain_params_present"), 1)])


def _obu(t, payload, size=True, ext=None):
    return (bytes([t << 3 | (4 if ext is not None else 0) | (2 if size else 0)]) + (b"" if ext is None else bytes([ext]))
            + (st.leb128(len(payload)) if size else b"") + payload)


def _av1c(obus=b""):
    return b"\x81\x08\x0c\x00" + obus


KEY = _obu(6, b"\x10" + bytes(9))  # a key frame that shows itself


def test_split_obus_gives_every_obu_a_size_field():
    seq, big = _seq(), bytes(range(256)) * 2
    got = st.split_obus(_obu(1, seq) + _obu(5, big, ext=0x08) + _obu(6, b"\x10frame", size=False))
    assert [(t, p) for t, _o, p in got] == [(1, seq), (5, big), (6, b"\x10frame")]
    assert got[1][1] == _obu(5, big, ext=0x08) and got[2][1] == _obu(6, b"\x10frame")
    assert st.split_obus(b"".join(o for _t, o, _p in got)) == got
    assert (st.leb128(127), st.leb128(128), st.leb128(512)) == (b"\x7f", b"\x80\x01", b"\x80\x04")
    for bad in (b"k0", b"\x8a\x00", _obu(6, b"abc")[:-1], b"\x32\x80"):  # no OBU, forbidden bit, cut short twice
        with pytest.raises(ValueError):
            st.split_obus(bad)


def test_sequence_header_fields():
    f = st.av1_seq_fields(_seq(w=3840, h=2160, color=(9, 16, 9), timing=True, enable_restoration=1,
                               film_grain_params_present=1))
    assert (f["seq_profile"], f["bit_depth"], f["subsampling"], f["mono_chrome"]) == (0, 10, (1, 1), 0)
    assert (f["max_frame_width_minus_1"], f["max_frame_height_minus_1"]) == (3839, 2159)
    assert f["color"] == [9, 16, 9] and f["timing"][:2] == [1001, 24000]
    assert (f["screen_content_tools"], f["integer_mv"], f["order_hint_bits_minus_1"]) == (2, 2, 6)
    assert [f[k] for k in ("enable_cdef", "enable_restoration", "film_grain_params_present", "enable_filter_intra",
                           "enable_warped_motion", "enable_ref_frame_mvs", "enable_jnt_comp")] == [1, 1, 1, 0, 1, 1, 0]
    assert st.av1_seq_fields(_seq(depth=8))["bit_depth"] == 8
    for kw, stop in ((dict(reduced=1), "a still picture header"), (dict(ops=1), "more than one operating point"),
                     (dict(frame_ids=1), "frame id numbers")):
        assert st.av1_seq_fields(_seq(**kw))["stop"] == stop
    assert st.av1_seq_fields(_seq()[:5])["stop"] == "a sequence header that cannot be read"


def test_frames_decode_under_a_header_with_the_same_tools_only():
    of = st.av1_seq_fields(_seq())
    why = lambda **kw: st.av1_seq_why(of, st.av1_seq_fields(_seq(**kw)))  # noqa: E731
    assert why(level=13, timing=True, color=(9, 16, 9)) == []  # the level, timing and colour put no bit into a frame
    assert why(enable_restoration=1, enable_filter_intra=1) == ["enable_filter_intra", "enable_restoration"]
    assert why(depth=8) == ["bit_depth"]
    assert why(w=1280, h=720) == ["max_frame_width_minus_1", "max_frame_height_minus_1"]
    assert why(enable_order_hint=0) == ["enable_order_hint", "enable_ref_frame_mvs", "order_hint_bits_minus_1"]
    assert why(film_grain_params_present=1) == ["film_grain_params_present"]
    assert why(ops=1) == ["more than one operating point"]


def test_a_stretch_ends_only_at_a_key_frame_that_shows_itself():
    blk = lambda first: _obu(1, _seq()) + _obu(6, first + bytes(8), size=False)  # noqa: E731
    assert st.av1_key_why(blk(b"\x10")) is None and st.av1_key_why(_obu(3, b"\x10") + _obu(4, b"tiles")) is None
    assert st.junction_at_b("V_AV1", 4, [(0, blk(b"\x10"))]) == ([], [], [], None)
    assert st.junction_at_b("V_AV1", 4, []) == ([], [], [], None)
    # a hidden key frame, one shown again by show_existing_frame, a shown inter frame
    for first, why in ((b"\x00", "a forward key frame"), (b"\x80", "a forward key frame"), (b"\x30", "not a key frame")):
        assert st.av1_key_why(blk(first)) == why
        assert st.junction_at_b("V_AV1", 4, [(0, blk(first))]) == ([], [], [], "the picture at the end of the gap is " + why)
    assert st.av1_key_why(_obu(1, _seq())) == "unreadable" and st.av1_key_why(b"k0") == "unreadable"


def test_a_frame_with_its_own_size_is_seen():
    f = st.av1_seq_fields(_seq())
    # show_existing_frame, frame_type, show_frame, disable_cdf_update, allow_screen_content_tools, frame_size_override_flag
    assert st.av1_size_override(_bits([(0, 1), (0, 2), (1, 1), (0, 1), (0, 1), (0, 1)]), f) == 0
    assert st.av1_size_override(_bits([(0, 1), (0, 2), (1, 1), (0, 1), (0, 1), (1, 1)]), f) == 1
    # a hidden inter frame: showable_frame and error_resilient_mode too, and force_integer_mv after the tools bit
    assert st.av1_size_override(_bits([(0, 1), (1, 2), (0, 1), (1, 1), (0, 1), (0, 1), (1, 1), (0, 1), (1, 1)]), f) == 1
    assert st.av1_size_override(_bits([(0, 1), (1, 2), (0, 1), (1, 1), (0, 1), (0, 1), (1, 1), (1, 1), (0, 1)]), f) == 0
    assert st.av1_size_override(_bits([(1, 1), (3, 3)]), f) == 0  # show_existing_frame: no frame of its own
    assert st.av1_size_override(_bits([(0, 1), (3, 2), (1, 1), (0, 1), (0, 1)]), f) == 1  # a switch frame


def test_the_header_in_force_is_the_key_frames_own_then_codec_privates():
    cp, inband = _obu(1, _seq(enable_restoration=1)), _obu(1, _seq())
    cll, mdcv, plus = _obu(5, b"\x01\x03\xe8\x01\x90"), _obu(5, b"\x02" + bytes(24)), _obu(5, b"\x04\xb5\x00\x3c\x00\x01\x04")
    seq, meta, f = st.av1_orig(_av1c(cp), inband + cll + plus + mdcv + KEY)
    assert (seq, meta, f["enable_restoration"]) == (inband, cll + mdcv, 0)  # HDR10+ is per frame: not carried
    seq, meta, f = st.av1_orig(_av1c(cp + cll), KEY)
    assert (seq, meta, f["enable_restoration"]) == (cp, cll, 1)
    for private, block, why in ((_av1c(), KEY, "AV1 with no sequence header"), (b"", KEY, "AV1 with no sequence header"),
                                (_av1c(cp), b"k0", "AV1 key frame cannot be read"),
                                (_av1c(_obu(1, _seq(ops=1))), KEY, "AV1 with more than one operating point")):
        with pytest.raises(st.Unsupported, match=why):
            st.av1_orig(private, block)


def test_our_frames_are_checked_against_the_original_header():
    S = SimpleNamespace(v={"av1": st.av1_seq_fields(_seq())})
    assert st.av1_ours(S, _obu(2, b"") + _obu(1, _seq(level=9)) + KEY, True, b"") == KEY  # their header takes ours' place
    assert st.av1_ours(S, _obu(3, b"\x30\x00") + _obu(4, b"tiles", size=False), False, b"") == _obu(3, b"\x30\x00") + _obu(4, b"tiles")
    for data, key, why in ((_obu(1, _seq(enable_cdef=0)) + KEY, True, "enable_cdef"),
                           (_obu(1, _seq()) + _obu(6, bytes(9)), True, "a forward key frame"),
                           (KEY, True, "no sequence header"),
                           (_obu(6, b"\x31" + bytes(9)), False, "a frame with its own size"),
                           (b"k0", False, "not an OBU")):
        with pytest.raises(st.ToolError, match=why):
            st.av1_ours(S, data, key, b"")


def test_a_sequence_of_our_own_needs_the_originals_picture_format_not_its_tools():
    f = lambda **kw: st.av1_seq_fields(_seq(**kw))  # noqa: E731
    of = f(enable_filter_intra=1, enable_interintra_compound=1, enable_masked_compound=1, enable_jnt_comp=1)
    bare = f(enable_intra_edge_filter=0, level=12, timing=True)  # no tool of the census, another level and a frame rate
    assert st.av1_seq_why(of, bare, True) == ["enable_filter_intra", "enable_intra_edge_filter", "enable_interintra_compound",
                                              "enable_masked_compound", "enable_jnt_comp"]
    assert st.av1_own_why(of, bare) == []
    for nf, why in ((f(depth=8), ["bit_depth"]), (f(w=1280, h=720), ["max_frame_width_minus_1", "max_frame_height_minus_1"]),
                    (f(color=(9, 16, 9)), ["color"]), (dict(bare, color_range=1), ["color_range"]),
                    (dict(bare, chroma_sample_position=2), ["chroma_sample_position"]), (dict(bare, seq_profile=1), ["seq_profile"]),
                    (dict(bare, mono_chrome=1), ["mono_chrome"]), (dict(bare, subsampling=(0, 0)), ["subsampling"]),
                    (f(ops=1), ["more than one operating point"]), (f(reduced=1), ["a still picture header"]),
                    (f(film_grain_params_present=1), ["film_grain_params_present"])):  # ours adds no grain to an original without
        assert st.av1_own_why(of, nf) == why
    assert st.av1_own_why(f(film_grain_params_present=1), bare) == []  # ours goes without the original's grain


def test_a_sequence_of_our_own_ends_only_at_a_key_frame_with_the_originals_header_in_its_block():
    seq = _obu(1, _seq())
    assert st.av1_own_end_why(seq + KEY) is None
    # the header in CodecPrivate alone: no byte goes in at B (the rebuilt range ends there), so nothing brings it back
    assert st.av1_own_end_why(KEY) == "a key frame without a sequence header in its block (one of our own cannot end there)"
    assert st.av1_own_end_why(seq + _obu(6, b"\x30" + bytes(9))) == "not a key frame"
    assert st.av1_own_end_why(seq + _obu(6, bytes(9))) == "a forward key frame"
    # HDR10 metadata from CodecPrivate or an earlier key frame only: after our sequence dav1d would go without it
    cll, mdcv = _obu(5, b"\x01\x03\xe8\x01\x90"), _obu(5, b"\x02" + bytes(24))
    assert st.av1_own_end_why(seq + cll + mdcv + KEY, cll + mdcv) is None
    assert st.av1_own_end_why(seq + cll + KEY, cll + mdcv) == (
        "a key frame without the original's HDR10 metadata in its block (a player coming out of our own sequence drops it)")
    assert st.av1_own_end_why(seq + KEY, b"") is None


def test_a_key_frame_of_our_own_sequence_keeps_its_header_and_takes_the_originals_hdr10_metadata():
    ours, cll, inter = _obu(1, _seq(level=9)), _obu(5, b"\x01\x03\xe8\x01\x90"), _obu(3, b"\x30\x00") + _obu(4, b"tiles")
    S = SimpleNamespace(keep_ps=cll, v={"av1": st.av1_seq_fields(_seq(enable_filter_intra=1)),
                                        "av1_own": (ours, st.av1_seq_fields(_seq(level=9)))})
    # the temporal delimiter and the encoder's own metadata go, as under the original's header
    assert st.av1_ours(S, _obu(2, b"") + ours + _obu(5, b"\x02" + bytes(24)) + KEY, True, b"") == ours + cll + KEY
    assert st.av1_ours(S, KEY, True, _av1c(ours)) == ours + cll + KEY  # a header the encoder left in its CodecPrivate
    assert st.av1_ours(S, inter, False, b"") == inter
    for data, why in ((_obu(1, _seq(depth=8)) + KEY, "a sequence of its own in the original's picture format: bit_depth"),
                      (_obu(1, _seq(enable_cdef=0)) + KEY, "the sequence header changed"),  # not the probe's tools
                      (ours + _obu(6, bytes(9)), "a forward key frame"), (KEY, "no sequence header")):
        with pytest.raises(st.ToolError, match=why):
            st.av1_ours(S, data, True, b"")


def test_rebuild_blockers_of_av1(tmp_path, monkeypatch):
    seq = _obu(1, _seq(w=640, h=360))

    def why(block, cp=b""):
        p = str(tmp_path / "f.mkv")
        make_mkv(p, tracks_body=_track(1, 1, "V_AV1", w=640, h=360, cp=_av1c(cp)) + _track(2, 2, "A_OPUS", ch=2), vdata=block)
        return st.rebuild_blockers(p)
    tried = []
    monkeypatch.setattr(st, "av1_fit", lambda v, seq_, tries, tmp: tried.append((v["w"], v["h"], v["pix_fmt"], seq_, tries)))
    assert why(seq + KEY) is None and why(KEY, cp=seq) is None
    assert tried == [(640, 360, "yuv420p10le", seq, st.AV1_CPU)] * 2
    # the probe's picture is tagged with the header's colour description: a header of our own must say the same
    tags = []
    monkeypatch.setattr(st, "av1_fit", lambda v, *a: tags.append([v.get(k) for k in ("primaries", "trc", "space", "range")]))
    assert why(seq + KEY) is None and why(_obu(1, _seq(w=640, h=360, color=(9, 16, 9))) + KEY) is None
    assert tags == [[None, None, None, "tv"], ["9", "16", "9", "tv"]]
    monkeypatch.setattr(st, "av1_fit", lambda *a: "libsvtav1 preset 10: enable_cdef")
    assert why(seq + KEY) == "no AV1 encoder here writes its sequence header (libsvtav1 preset 10: enable_cdef)"
    assert why(seq + _obu(6, bytes(9))) == "AV1 cue point is a forward key frame"
    # its RPU OBUs are carried from the donor: past the Dolby Vision check, the (patched) encoder match is what answers
    assert why(seq + _obu(5, st.AV1_DV + bytes(8)) + KEY) == "no AV1 encoder here writes its sequence header (libsvtav1 preset 10: enable_cdef)"
    assert why(KEY) == "AV1 with no sequence header"
    assert why(_obu(1, _seq(reduced=1)) + KEY) == "AV1 with a still picture header"
    # a header of our own (av1_fit's fallback) ends at a key frame that has the original's in its block
    monkeypatch.setattr(st, "av1_fit", lambda v, seq_, tries, tmp: v.update(av1_own=(seq_, {})))
    assert why(seq + KEY) is None
    assert why(KEY, cp=seq) == "AV1 cue point is a key frame without a sequence header in its block (one of our own cannot end there)"


def test_gate_with_cpu_encodes_off_tries_the_gpus_av1_encoders_at_the_files_depth(tmp_path, monkeypatch):
    monkeypatch.setenv("TIERING_CPU_ENCODE", "0")
    monkeypatch.setenv("TIERING_QSV", "1")
    opened, tried = {("av1_qsv", "yuv420p10le"), ("av1_nvenc", "yuv420p")}, []
    monkeypatch.setattr(st, "gpu_opens", lambda e, pf: (e, pf) in opened)
    monkeypatch.setattr(st, "av1_fit", lambda v, seq_, tries, tmp: tried.append(tries))

    def why(depth):
        p = str(tmp_path / "f.mkv")
        seq = _obu(1, _seq(w=640, h=360, depth=depth))
        make_mkv(p, tracks_body=_track(1, 1, "V_AV1", w=640, h=360, cp=_av1c(seq)) + _track(2, 2, "A_OPUS", ch=2), vdata=seq + KEY)
        return st.rebuild_blockers(p)
    assert why(10) is None and tried == [[("av1_qsv", None)]]  # only the encoder that opens 10-bit
    assert why(8) == "no GPU encoder opens av1 yuv420p (%s)" % st.CPU_OFF and len(tried) == 1  # a card that opens 8-bit is never asked
    opened.clear()
    assert why(10) == "no GPU encoder opens av1 yuv420p10le (%s)" % st.CPU_OFF and len(tried) == 1
    opened.add(("av1_qsv", "yuv420p10le"))
    monkeypatch.setattr(st, "av1_fit", lambda *a: "av1_qsv: enable_cdef, film_grain_params_present")
    assert why(10) == "no AV1 encoder here writes its sequence header (av1_qsv: enable_cdef, film_grain_params_present)"


def test_av1_fit_takes_the_first_encoder_that_writes_the_header(tmp_path, monkeypatch):
    """the GPU cannot be opened, libsvtav1 writes a restoration filter the original lacks, libaom is told not to"""
    monkeypatch.setattr(st, "_AV1_FIT", {})
    seq, cmds = _obu(1, _seq(film_grain_params_present=1)), []

    def run(cmd):
        cmds.append(cmd)
        if "av1_qsv" in cmd:
            raise st.ToolError("ffmpeg failed: no capable devices found")

    def read_stream(path):
        ours = _seq(enable_restoration="libsvtav1" in cmds[-1], film_grain_params_present=1, level=4)
        m = SimpleNamespace(f=SimpleNamespace(close=lambda: None), vtrack=1, tracks={1: {"private": b""}})
        return m, [(1, 0.0, True, _obu(1, ours) + KEY, None)]
    monkeypatch.setattr(st, "read_stream", read_stream)
    tries = [("av1_qsv", None), ("libsvtav1", "10"), ("libaom-av1", None), ("libsvtav1", "8")]
    v = dict(enc="libsvtav1", preset=None, w=1920, h=1080, fps=24, pix_fmt="yuv420p10le", hdr={}, av1=st.av1_seq_fields(seq[2:]))
    tmp = lambda n: str(tmp_path / n)  # noqa: E731
    assert st.av1_fit(v, seq, tries, tmp, run=run) is None and (v["enc"], v["preset"]) == ("libaom-av1", None)
    assert [c[c.index("-c:v") + 1] for c in cmds] == ["av1_qsv", "libsvtav1", "libaom-av1"]
    assert all(c[c.index("-i") + 1] == "color=s=1920x1080:r=24" and c[c.index("-frames:v") + 1] == "3" for c in cmds)
    svt, aom = cmds[1], cmds[2]
    assert svt[svt.index("-preset") + 1] == "10" and "-b:v" not in svt and svt[svt.index("-crf") + 2] == "-maxrate"
    assert svt[svt.index("-svtav1-params") + 1] == (
        "mbr-overshoot-pct=0:enable-cdef=1:enable-restoration=0:film-grain=1:film-grain-denoise=0")
    assert aom[aom.index("-usage") + 1] == "realtime" and "-b:v" in aom and "-forced-idr" not in aom + svt
    p = aom[aom.index("-aom-params") + 1].split(":")
    assert p[0] == "sb-size=64" and "enable-warped-motion=1" in p and "enable-restoration=0" in p and "enable-dual-filter=0" in p
    assert p[-1] == "film-grain-table=" + tmp("av1_nograin.tbl") and open(tmp("av1_nograin.tbl")).read() == st.AV1_NO_GRAIN
    assert "-forced_idr" in cmds[0]
    del cmds[:]
    assert st.av1_fit(v, seq, tries, tmp, run=run) is None and len(cmds) == 1  # only the GPU is asked again
    # neither writes the header: libsvtav1's own, which has the original's picture format, makes the stretch
    assert st.av1_fit(v, seq, tries[:2], tmp, run=run) is None and (v["enc"], v["preset"], v["av1_ed"]) == ("libsvtav1", "10", {})
    ours = _seq(enable_restoration=1, film_grain_params_present=1, level=4)
    assert v["av1_own"] == (_obu(1, ours), st.av1_seq_fields(ours))
    assert st.av1_fit(v, seq, tries, tmp, run=run) is None and (v["enc"], v["av1_own"]) == ("libaom-av1", None)  # the original's first


def test_av1_fit_refuses_an_encoder_that_writes_another_picture_format(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "_AV1_FIT", {})
    seq, writes = _obu(1, _seq(enable_filter_intra=1)), {"av1_qsv": _seq(depth=8), "libaom-av1": _seq(color=(9, 16, 9), enable_cdef=0)}
    cmds = []
    monkeypatch.setattr(st, "read_stream", lambda path: (
        SimpleNamespace(f=SimpleNamespace(close=lambda: None), vtrack=1, tracks={1: {"private": b""}}),
        [(1, 0.0, True, _obu(1, writes[cmds[-1][cmds[-1].index("-c:v") + 1]]) + KEY, None)]))
    v = dict(enc="libsvtav1", preset=None, w=1920, h=1080, fps=24, pix_fmt="yuv420p10le", hdr={}, av1=st.av1_seq_fields(seq[2:]))
    assert st.av1_fit(v, seq, [("av1_qsv", None), ("libaom-av1", None)], lambda n: str(tmp_path / n), run=cmds.append) == (
        "av1_qsv: enable_filter_intra, bit_depth, nor one of its own: bit_depth; "
        "libaom-av1: enable_filter_intra, enable_cdef, nor one of its own: color")
    assert "av1_own" not in v and v["enc"] == "libsvtav1"


def test_av1_fit_probe_picture_carries_the_originals_color_tags(tmp_path, monkeypatch):
    """lab 2414: av1_qsv at 4K p010 wrote nothing while the blank picture was untagged and -colorspace said bt2020nc"""
    monkeypatch.setattr(st, "_AV1_FIT", {})
    seq, cmds = _obu(1, _seq()), []
    monkeypatch.setattr(st, "read_stream", lambda path: (SimpleNamespace(f=SimpleNamespace(close=lambda: None), vtrack=1,
                                                          tracks={1: {"private": b""}}), [(1, 0.0, True, _obu(1, _seq()) + KEY, None)]))
    v = dict(enc="libsvtav1", preset=None, w=3840, h=2160, fps="24000/1001", pix_fmt="yuv420p10le", hdr={}, av1=st.av1_seq_fields(seq[2:]),
             primaries="bt2020", trc="smpte2084", space="bt2020nc", range="tv")
    monkeypatch.setattr(st, "hw_dec", lambda: [])
    st.av1_fit(v, seq, [("av1_qsv", None)], lambda n: str(tmp_path / n), run=cmds.append)
    c = cmds[0]
    assert c[c.index("-i") + 1] == ("color=s=3840x2160:r=24000/1001,setparams=color_primaries=bt2020:color_trc=smpte2084:"
                                    "colorspace=bt2020nc:range=tv")
    assert c[c.index("-colorspace") + 1] == "bt2020nc"


def _hdr(fields):
    """a frame header's [(name, value, width)] as (bit string, the trace's {name: (bit, value)}, end bit)"""
    f, pos = {}, 0
    for n, v, w in fields:
        f.setdefault(n, (pos, v))
        pos += w
    return "".join(format(v, "0%db" % w) for _n, v, w in fields), f, pos


def test_a_quick_sync_frame_header_is_rewritten_to_the_originals_syntax_bit_for_bit():
    """ours: diff_uv_delta, allow_screen_content_tools, an 8 bit order_hint and no lr_params or apply_grain; the
    original's header (no tools bit, 7 bit order_hint, restoration off for 3 planes, film grain off) reads them the other way"""
    head = lambda sct, oh, uv, lr, grain: [  # noqa: E731
        ("show_existing_frame", 0, 1), ("frame_type", 1, 2), ("show_frame", 1, 1), ("error_resilient_mode", 0, 1),
        ("disable_cdf_update", 0, 1)] + sct + [("frame_size_override_flag", 0, 1), ("order_hint", 0xA5 & oh[0], oh[1]),
        ("base_q_idx", 100, 8), ("delta_q_y_dc.delta_coded", 0, 1)] + uv + [
        ("delta_q_u_dc.delta_coded", 0, 1), ("delta_q_u_ac.delta_coded", 0, 1)] + lr + [
        ("tx_mode", 1, 1), ("reduced_tx_set", 1, 1)] + grain
    ed = {"uv": -1, "sct": 1, "lr": 3, "oh": (7, 8), "grain": 1}
    ours = head([("allow_screen_content_tools", 0, 1)], (255, 8), [("diff_uv_delta", 0, 1)], [], [])
    want = head([], (127, 7), [], [("lr_type", 0, 2)] * 3, [("apply_grain", 0, 1)])
    tiles = b"\x12\x34\x56"
    for t in (6, 3):
        b, f, end = _hdr(ours)
        pad = lambda x: x + "0" * (-len(x) % 8)  # noqa: E731
        p = int(pad(b) if t == 6 else pad(b + "1"), 2).to_bytes(-(-(end + (t == 3)) // 8), "big") + (tiles if t == 6 else b"")
        w = _hdr(want)[0]
        q = int(pad(w) if t == 6 else pad(w + "1"), 2).to_bytes(-(-(len(w) + (t == 3)) // 8), "big") + (tiles if t == 6 else b"")
        assert st.av1_uv_edit(_obu(t, p), p, (t, f, end), ed) == _obu(t, q)
        for name in ("sct", "uv"):  # a frame that uses what the original lacks cannot be rewritten
            bad = [(n, 1 if n in ("allow_screen_content_tools", "diff_uv_delta") else v, w) for n, v, w in ours]
            b2, f2, e2 = _hdr(bad)
            p2 = int(pad(b2) if t == 6 else pad(b2 + "1"), 2).to_bytes(-(-(e2 + (t == 3)) // 8), "big")
            with pytest.raises(st.ToolError, match="a frame with"):
                st.av1_uv_edit(_obu(t, p2), p2, (t, f2, e2), {name: -1 if name == "uv" else 1})


def test_the_rewrites_a_header_needs_are_the_fields_that_only_change_frame_header_syntax():
    ours = st.av1_seq_fields(_seq())
    ours.update(separate_uv_delta_q=1, order_hint_bits_minus_1=7, integer_mv=0)
    orig = dict(ours, screen_content_tools=0, integer_mv=2, enable_restoration=1, film_grain_params_present=1,
                separate_uv_delta_q=0, order_hint_bits_minus_1=6)
    assert st.av1_seq_edits(orig, ours) == {"uv": -1, "sct": 1, "lr": 3, "oh": (7, 8), "grain": 1}
    assert st.av1_seq_why(orig, ours, True) == [] and len(st.av1_seq_why(orig, ours)) == 6
    # tools whose symbols are in the tile data cannot be rewritten: they stay the reason
    assert st.av1_seq_why(dict(orig, enable_filter_intra=1, enable_masked_compound=1), ours, True) == [
        "enable_filter_intra", "enable_masked_compound"]
    assert st.av1_seq_edits(dict(orig, order_hint_bits_minus_1=9), ours).get("oh") is None  # a wider order_hint is not ours to make
    # warped motion and reference MVs: the header only gives inter frames a switch, which ours then turn off
    bare = dict(ours, enable_warped_motion=0, enable_ref_frame_mvs=0)
    assert st.av1_seq_edits(ours, bare) == {"wm": 1, "rmv": 1} and st.av1_seq_why(ours, bare, True) == []
    assert st.av1_seq_edits(bare, ours) == {}  # ours has the switch and may have used it
    assert st.av1_seq_why(bare, ours, True) == ["enable_warped_motion", "enable_ref_frame_mvs"]


def test_an_inter_frame_gets_the_switches_of_warped_motion_and_reference_mvs_turned_off():
    """the original's header has both tools, ours neither: use_ref_frame_mvs 0 after is_motion_mode_switchable
    and allow_warped_motion 0 before reduced_tx_set, in inter frames that are not error resilient only"""
    head = lambda ft, er, rmv, wm: [  # noqa: E731
        ("show_existing_frame", 0, 1), ("frame_type", ft, 2), ("show_frame", 1, 1)] + er + [
        ("disable_cdf_update", 0, 1), ("frame_size_override_flag", 0, 1), ("order_hint", 0x25, 7)] + (
        [("is_motion_mode_switchable", 1, 1)] + rmv if ft == 1 else []) + [
        ("base_q_idx", 100, 8), ("tx_mode", 1, 1)] + wm + [("reduced_tx_set", 1, 1)]
    er0, er1 = [("error_resilient_mode", 0, 1)], [("error_resilient_mode", 1, 1)]
    off = lambda n: [(n, 0, 1)]  # noqa: E731
    pad = lambda x: int(x + "0" * (-len(x) % 8), 2).to_bytes(-(-len(x) // 8), "big")  # noqa: E731
    for ours, want in ((head(1, er0, [], []), head(1, er0, off("use_ref_frame_mvs"), off("allow_warped_motion"))),
                       (head(1, er1, [], []), head(1, er1, [], [])),  # error resilient: the original reads no switch either
                       (head(0, [], [], []), head(0, [], [], []))):  # a key frame: no motion
        (b, f, end), w = _hdr(ours), _hdr(want)[0]
        p, q = pad(b) + b"\x12\x34", pad(w) + b"\x12\x34"
        assert st.av1_uv_edit(_obu(6, p), p, (6, f, end), {"wm": 1, "rmv": 1}) == _obu(6, q)
    b, f, end = _hdr(head(1, er0, [], []))
    p, q = pad(b + "1"), pad(_hdr(head(1, er0, off("use_ref_frame_mvs"), []))[0] + "1")
    assert st.av1_uv_edit(_obu(3, p), p, (3, f, end), {"rmv": 1}) == _obu(3, q)


# ---------------------------------------------------------------- real rebuilds with ffmpeg

W, H, FPS, DUR, T0, LEN = 320, 180, 24, 18, 13, 3  # the donor is lined up by 10 s of sound before the gap
SRC = ["-f", "lavfi", "-i", "testsrc2=s=%dx%d:r=%d:d=%d" % (W, H, FPS, DUR), "-f", "lavfi", "-i",
       "anoisesrc=d=%d:c=white:r=48000:seed=7,volume='0.05+0.95*lt(mod(t*t,3),1)':eval=frame" % DUR]
PQ = "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc"
HDR10 = "mastering-display=G(0.265,0.69)B(0.15,0.06)R(0.68,0.32)WP(0.3127,0.329)L(1000,0.005):content-light=1000,400"
DONORS = {"sdr": ["-vf", "scale=480:270", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-crf", "16", "-g", "50"],
          "hdr": ["-vf", "scale=480:270," + PQ, "-pix_fmt", "yuv420p10le", "-c:v", "libx265", "-preset", "ultrafast", "-crf", "14",
                  "-x265-params", "log-level=error", "-color_primaries", "bt2020", "-color_trc", "smpte2084",
                  "-colorspace", "bt2020nc"]}
CASES = {  # the original's encode, its donor, stitch's own arguments, the encoder that has to write its header
    "10-bit": (["-pix_fmt", "yuv420p10le", "-c:v", "libsvtav1", "-preset", "8", "-crf", "30", "-g", "24"],
               "sdr", ["--synth-lost"], "libsvtav1 preset 8"),
    "hdr10": (["-vf", PQ, "-pix_fmt", "yuv420p10le", "-c:v", "libsvtav1", "-preset", "6", "-crf", "30", "-g", "24",
               "-svtav1-params", HDR10], "hdr", [], "libsvtav1 preset 6"),
    # the library's AV1 (diagnosis 1726): SVT preset 3 to 6 tools with separate_uv_delta_q (_uv_delta makes it)
    "svt p4 split chroma": (["-pix_fmt", "yuv420p10le", "-c:v", "libsvtav1", "-preset", "4", "-crf", "30", "-g", "24"],
                            "sdr", [], "libsvtav1 preset 6, frame headers rewritten: separate_uv_delta_q"),
    "8-bit libaom": (["-pix_fmt", "yuv420p", "-c:v", "libaom-av1", "-usage", "realtime", "-cpu-used", "8", "-lag-in-frames", "0",
                      "-crf", "30", "-b:v", "0", "-g", "24", "-keyint_min", "24"], "sdr", [], "libaom-av1"),
}


def _ff(*a):
    r = subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", *a], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]
    return r.stderr


@pytest.fixture(scope="module")
def av1_ffmpeg():
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    have = subprocess.run(["ffmpeg", "-hide_banner", "-codecs"], capture_output=True, text=True).stdout
    if any(x not in have for x in ("libsvtav1", "libaom-av1", "libdav1d", "libx264", "libx265")):
        pytest.skip("this ffmpeg lacks an AV1 encoder or decoder of the test")


def _video(path):
    m, pk = st.read_stream(path)
    m.f.close()
    return m.tracks[m.vtrack]["private"], [(round(t, 6), key, data) for tr, t, key, data, _d in pk if tr == m.vtrack]


def _ivf(path):
    d = open(path, "rb").read()
    i, out = 32, []
    while i < len(d):
        n = int.from_bytes(d[i:i + 4], "little")
        out.append((d[i:i + 12], d[i + 12:i + 12 + n]))
        i += 12 + n
    return d[:32], out


def _uv_delta(src, dst):
    """src's AV1 video as IVF dst, its sequence headers with separate_uv_delta_q and its frames with diff_uv_delta 0:
    the header of the library's SVT-AV1 files (SVT-AV1 2.3 writes none whose frames decode)"""
    ivf = dst + ".in.ivf"
    _ff("-i", src, "-map", "0:v", "-c", "copy", ivf)
    head, pk = _ivf(ivf)
    plans, out = st.av1_uv_plans(ivf), [head]
    assert len(plans) == len(pk)
    for (fh, data), (_n, plan) in zip(pk, plans):
        q = b""
        for (t, o, p), u in zip(st.split_obus(data), plan):
            if t == 1:
                i = u[1]["separate_uv_delta_q"][0]
                b = "".join(format(x, "08b") for x in p)
                p = int(b[:i] + "1" + b[i + 1:], 2).to_bytes(len(p), "big")
                o = o[:1] + st.leb128(len(p)) + p
            q += st.av1_uv_edit(o, p, u) if t in (3, 6, 7) else o
        out.append(len(q).to_bytes(4, "little") + fh[4:] + q)
    open(dst, "wb").write(b"".join(out))


def test_frames_given_diff_uv_delta_decode_to_the_same_picture(av1_ffmpeg, tmp_path):
    a, b = str(tmp_path / "a.ivf"), str(tmp_path / "b.ivf")
    _ff("-f", "lavfi", "-i", "testsrc2=s=%dx%d:r=%d:d=3" % (W, H, FPS), "-pix_fmt", "yuv420p10le", "-c:v", "libsvtav1",
        "-preset", "4", "-crf", "30", "-g", "24", a)
    _uv_delta(a, b)
    md5 = lambda p, d: subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-c:v", d, "-i", p, "-f", "framemd5", "-"],  # noqa: E731
                                      capture_output=True, text=True, check=True).stdout.split("\n#", 99)[-1]
    for dec in ("libdav1d", "libaom-av1"):
        assert md5(a, dec) == md5(b, dec) and md5(b, dec).count("\n0,") >= 3 * FPS - 1
    plans = st.av1_uv_plans(b)
    fh = [f for _n, pl in plans for t, f, _e in pl if t in (3, 6, 7) and f["show_existing_frame"][1] == 0]
    seqs = [f for _n, pl in plans for t, f, _e in pl if t == 1]
    assert seqs and all(f["separate_uv_delta_q"][1] == 1 for f in seqs)
    assert len(fh) >= 3 * FPS and all(f["diff_uv_delta"][1] == 0 for f in fh)


@pytest.mark.parametrize("case", list(CASES))
def test_a_dead_stretch_of_an_av1_file_is_rebuilt_from_another_release(av1_ffmpeg, tmp_path, monkeypatch, case):
    enc, donor_kind, args, by = CASES[case]
    orig, donor, out = str(tmp_path / "orig.mkv"), str(tmp_path / "donor.mkv"), str(tmp_path / "out")
    _ff(*SRC, *enc, "-c:a", "ac3", "-b:a", "96k", orig)
    if case == "svt p4 split chroma":
        _uv_delta(orig, str(tmp_path / "v.ivf"))
        _ff("-i", str(tmp_path / "v.ivf"), "-i", orig, "-map", "0:v", "-map", "1:a", "-c", "copy", str(tmp_path / "o2.mkv"))
        shutil.move(str(tmp_path / "o2.mkv"), orig)
        assert st.av1_seq_fields(st.split_obus(_video(orig)[0][4:])[0][2])["separate_uv_delta_q"] == 1
    _ff(*SRC, *DONORS[donor_kind], "-c:a", "ac3", "-b:a", "128k", donor)
    assert st.rebuild_blockers(orig) is None
    fit, cmd, seen = st.donor_fit, st.video_cmd, []  # donor_fit runs beside the plan's other steps: its answer must reach the encode
    monkeypatch.setattr(st, "donor_fit", lambda *a, **k: {**fit(*a, **k), "mark": 1})
    monkeypatch.setattr(st, "video_cmd", lambda v, *a, **k: seen.append(v.get("mark")) or cmd(v, *a, **k))
    code = st.main(["--orig", orig, "--repl", donor, "--t0", str(T0), "--len", str(LEN), "--out", out, *args])
    assert 1 in seen
    rep = json.load(open(out + "/report.json"))
    assert (code, rep["result"]) == (0, "ok"), rep
    stitched, A, B, ck = out + "/stitched.mkv", rep["A"], rep["B"], rep["checks"]
    vs = next(s for s in rep["strategy"] if s["codec"] == "V_AV1")
    assert vs["strategy"] == "encode" and vs["notes"] == ["the original's sequence header (%s)" % by]
    assert all(i["floor"] == 0 for i in rep["intervals"]) and len(rep["intervals"]) == LEN  # a picture in every second

    # 1. both decoders play the whole file without a complaint
    for dec in ("libdav1d", "libaom-av1"):
        assert _ff("-xerror", "-c:v", dec, "-i", stitched, "-map", "0:v", "-f", "null", "-") == ""
    assert ck["ffmpeg_errors"]["stitched"]["count"] == 0

    # 2. every frame is there, at the original's time
    (cp_o, vo), (cp_s, vn) = _video(orig), _video(stitched)
    assert len(vn) == DUR * FPS and [x[:2] for x in vn] == [x[:2] for x in vo]
    assert ck["junction_frames"]["A"]["same_times"] and ck["junction_frames"]["B"]["same_times"]
    assert all(s["ok"] for s in ck["seek"]) and ck["cluster_starts_match_cues"]

    # 3. outside the stretch only the Cues' offsets into it (and their CRC) changed
    o, s = open(orig, "rb").read(), open(stitched, "rb").read()
    diff = [i for i in range(len(o)) if o[i] != s[i] and not A <= i < B]
    assert len(o) == len(s) and ck["bytes_identical_outside_gap"] and o[A:B] != s[A:B]
    assert len(diff) <= rep["cues"]["patched_bytes"] + 4 and all(i >= B for i in diff)

    # 4. the sequence header: CodecPrivate as it was, and the original's own in front of every rebuilt key frame
    assert cp_s == cp_o
    seq, meta, _f = st.av1_orig(cp_o, next(d for t, _k, d in vo if abs(t - (T0 + LEN)) < 0.5 / FPS))
    keys = [d for t, k, d in vn if k and T0 <= t < T0 + LEN]
    assert len(keys) == LEN and all(d.startswith(seq + meta) and st.av1_key_why(d) is None for d in keys)
    assert all([t for t, _o, _p in st.split_obus(d)].count(1) == 1 for d in keys)
    assert [p[:1] for _t, _o, p in st.split_obus(meta)] == ([b"\x01", b"\x02"] if case == "hdr10" else [])
    if case == "hdr10":
        assert st.hdr_meta(stitched) == st.hdr_meta(orig) and st.hdr_meta(orig)["cll"] == "1000,400"
        assert vs["loses"] == ["encode: picture is re-compressed (not bit-identical)"]

    # 5. the original's frames decode to the same picture as before, the rebuilt ones to one close to it
    log = str(tmp_path / "psnr.log")
    _ff("-i", stitched, "-i", orig, "-lavfi", "[0:v][1:v]psnr=stats_file=" + log, "-f", "null", "-")
    psnr = [float(x) for x in re.findall(r"psnr_avg:(\S+)", open(log).read())]
    gap = psnr[T0 * FPS:(T0 + LEN) * FPS]
    assert len(psnr) == DUR * FPS and all(p == float("inf") for p in psnr[:T0 * FPS] + psnr[(T0 + LEN) * FPS:])
    # svt-av1's output differs run to run: one recording's split-chroma stretch dips to 24.7 dB on one frame (mean 31.9)
    assert sum(gap) / len(gap) >= 29 and min(gap) >= 24, (sum(gap) / len(gap), min(gap))


def test_an_av1_file_no_encoder_here_matches_stays_local(av1_ffmpeg, tmp_path, monkeypatch):
    monkeypatch.setattr(st, "av1_seq_edits", lambda *a: {})  # rav1e's header needs only rewrites, which libaom's frames now take
    monkeypatch.setattr(st, "av1_own_why", lambda *a: ["color"])  # and no encoder's own header is in its picture format
    monkeypatch.setattr(st, "_AV1_FIT", {})  # the patched answers stay out of the other tests' cache
    if "librav1e" not in subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout:
        pytest.skip("no librav1e")
    orig = str(tmp_path / "rav1e.mkv")
    _ff("-f", "lavfi", "-i", "testsrc2=s=%dx%d:r=%d:d=1" % (W, H, FPS), "-pix_fmt", "yuv420p10le", "-c:v", "librav1e",
        "-speed", "10", "-qp", "100", "-g", "12", orig)
    why = st.rebuild_blockers(orig)
    assert why.startswith("no AV1 encoder here writes its sequence header (libsvtav1 preset 10: ")
    assert "separate_uv_delta_q" in why and "libaom-av1: " in why and "libsvtav1 preset 2: " in why


def test_an_av1_original_no_encoder_here_matches_is_refused_for_every_release(av1_ffmpeg, tmp_path, monkeypatch):
    monkeypatch.setattr(st, "av1_seq_edits", lambda *a: {})  # rav1e's header needs only rewrites, which libaom's frames now take
    monkeypatch.setattr(st, "av1_own_why", lambda *a: ["color"])  # and no encoder's own header is in its picture format
    monkeypatch.setattr(st, "_AV1_FIT", {})  # the patched answers stay out of the other tests' cache
    # OrigRefuse: the live stitch does not retry it nor try the next release (no release changes the original's header)
    if "librav1e" not in subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout:
        pytest.skip("no librav1e")
    orig, donor, out = str(tmp_path / "rav1e.mkv"), str(tmp_path / "donor.mkv"), str(tmp_path / "out")
    _ff(*SRC, "-pix_fmt", "yuv420p10le", "-c:v", "librav1e", "-speed", "10", "-qp", "100", "-g", str(FPS), "-c:a", "ac3", orig)
    _ff(*SRC, *DONORS["sdr"], "-c:a", "ac3", donor)
    code = st.main(["--orig", orig, "--repl", donor, "--t0", str(T0), "--len", str(LEN), "--out", out])
    rep = json.load(open(out + "/report.json"))
    assert code == 4 and rep["result"].startswith("refused: no AV1 encoder here writes the original's sequence header ("), rep


def test_an_av1_original_no_encoder_here_matches_gets_a_stretch_under_a_header_of_our_own(av1_ffmpeg, tmp_path, monkeypatch):
    """rav1e's tools with the frame header rewrites off: libaom's frames stand between the original's as a coded video
    sequence of their own, and the original's header is in force again from the key frame at B"""
    monkeypatch.setattr(st, "av1_seq_edits", lambda *a: {})
    monkeypatch.setattr(st, "_AV1_FIT", {})  # the patched answer stays out of the other tests' cache, theirs out of this one
    monkeypatch.setattr(st, "donor_tags", lambda *a: {})  # the recorded encode is from before the untagged donor's tags were filled in
    if "librav1e" not in subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout:
        pytest.skip("no librav1e")
    orig, donor, out = str(tmp_path / "rav1e.mkv"), str(tmp_path / "donor.mkv"), str(tmp_path / "out")
    # the original's header has a colour description: the gate's probe and the rebuild's encode must write the same
    _ff(*SRC, "-pix_fmt", "yuv420p10le", "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
        "-c:v", "librav1e", "-speed", "10", "-qp", "100", "-g", str(FPS), "-c:a", "ac3", orig)
    _ff(*SRC, *DONORS["sdr"], "-c:a", "ac3", donor)
    assert st.rebuild_blockers(orig) is None
    code = st.main(["--orig", orig, "--repl", donor, "--t0", str(T0), "--len", str(LEN), "--out", out, "--video-encoder", "libaom-av1"])
    rep = json.load(open(out + "/report.json"))
    assert (code, rep["result"]) == (0, "ok"), rep
    stitched, A, B, ck = out + "/stitched.mkv", rep["A"], rep["B"], rep["checks"]
    vs = next(s for s in rep["strategy"] if s["codec"] == "V_AV1")
    assert vs["notes"][0].startswith("own sequence header (libaom-av1): its frames do not decode under the original's (")

    # both decoders play into our sequence and out of it without a complaint, every frame at the original's time
    for dec in ("libdav1d", "libaom-av1"):
        assert _ff("-xerror", "-c:v", dec, "-i", stitched, "-map", "0:v", "-f", "null", "-") == ""
    (cp_o, vo), (cp_s, vn) = _video(orig), _video(stitched)
    assert cp_s == cp_o and len(vn) == DUR * FPS and [x[:2] for x in vn] == [x[:2] for x in vo]
    assert all(s["ok"] for s in ck["seek"]) and ck["cluster_starts_match_cues"]

    # no byte went in at B: the file is as long as it was and the same outside the stretch (the Cues' offsets apart)
    o, s = open(orig, "rb").read(), open(stitched, "rb").read()
    assert len(o) == len(s) and ck["bytes_identical_outside_gap"] and o[A:B] != s[A:B]

    # the stretch is the frames we rebuilt, key frame to key frame: rav1e's scene cut puts its key frames off the
    # second (ffmpeg 8's 7.583 s), so the gap is not [T0, T0 + LEN) to the frame: it starts at the first key frame
    # at or after T0, as A does, and ends at a key frame at or after T0 + LEN
    new = [i for i, (x, y) in enumerate(zip(vo, vn)) if x[2] != y[2]]
    ia, ib = new[0], new[-1] + 1
    first = next(t for t, k, _d in vo if k and t >= T0 - 0.5 / FPS)
    assert vn[ia][1] and vn[ib][1] and abs(vn[ia][0] - first) < 0.5 / FPS and vn[ib][0] >= T0 + LEN - 0.5 / FPS
    # every rebuilt key frame starts with one header, ours; the key frame at B has the original's in its block
    at_b = vn[ib][2]
    seq, _meta, of = st.av1_orig(b"", at_b)
    keys = [d for _t, k, d in vn[ia:ib] if k]
    heads = [[(ob, pl) for t, ob, pl in st.split_obus(d) if t == 1] for d in keys]
    assert len(keys) == sum(k for _t, k, _d in vo[ia:ib]) and all(len(h) == 1 and d.startswith(h[0][0]) and h[0][0] != seq for h, d in zip(heads, keys))
    assert all(st.av1_seq_why(of, st.av1_seq_fields(h[0][1])) and not st.av1_own_why(of, st.av1_seq_fields(h[0][1])) for h in heads)
    # ubuntu's apt ffmpeg hands rav1e the matrix only ([2, 2, 1]), newer builds all three: either way the header has a colour description
    assert st.av1_own_end_why(at_b) is None and at_b.startswith(seq) and of["color"] in ([1, 1, 1], [2, 2, 1])

    # the original's frames on both sides decode to the same picture as before, ours to one close to it
    log = str(tmp_path / "psnr.log")
    _ff("-i", stitched, "-i", orig, "-lavfi", "[0:v][1:v]psnr=stats_file=" + log, "-f", "null", "-")
    psnr = [float(x) for x in re.findall(r"psnr_avg:(\S+)", open(log).read())]
    gap = psnr[ia:ib]
    assert len(psnr) == DUR * FPS and all(p == float("inf") for p in psnr[:ia] + psnr[ib:])
    assert sum(gap) / len(gap) >= 29 and min(gap) >= 25, (sum(gap) / len(gap), min(gap))


def test_the_header_trace_of_a_newer_ffmpeg_counts_bits_from_after_the_sizes_bytes(monkeypatch):
    """ffmpeg 5.1 and later trace obu_size's leb128 byte(s) as a field of their own, ahead of the payload's"""
    tr = "\n".join("[trace_headers @ 0x1] " + x for x in (
        "Packet: 24 bytes, pts 1", "OBU header",
        "0           obu_forbidden_bit                                           0 = 0",
        "1           obu_type                                                 0110 = 6",
        "5           obu_extension_flag                                          0 = 0",
        "6           obu_has_size_field                                          1 = 1",
        "7           obu_reserved_1bit                                           0 = 0",
        "8           leb128_byte[0]                                       00010100 = 20",
        "8           obu_size                                                      = 20",
        "Frame Header",
        "16          show_existing_frame                                         0 = 0",
        "17          frame_type                                                 01 = 1",
        "Tile Group", "19          tile_start_and_end_present_flag                             0 = 0"))
    monkeypatch.setattr(st, "run", lambda cmd: SimpleNamespace(stderr=tr.encode()))
    (n, [(t, f, end)]), = st.av1_uv_plans("x.mkv")
    assert (n, t, f["show_existing_frame"], f["frame_type"], end) == (24, 6, (0, 0), (1, 1), 3)


RPU1, RPU2 = _obu(5, st.AV1_DV + b"\x01" * 40), _obu(5, st.AV1_DV + b"\x02" * 200)  # 200 bytes: a two byte obu_size
PLUS = _obu(5, st.AV1_HDR10P + b"\x00\x01\x07")
FRAME = _obu(6, b"\x10" + bytes(9))


def test_add_av1_meta_puts_every_metadata_obu_in_front_of_the_frame_and_after_the_rest():
    cll = _obu(5, b"\x01\x03\xe8\x01\x90")
    # a temporal unit as we write it: frame (header) and tile group OBUs; the metadata goes first, in order
    tg = _obu(4, b"tiles", size=False)
    assert st.add_av1_meta(FRAME + tg, RPU1 + PLUS) == RPU1 + PLUS + FRAME + _obu(4, b"tiles")
    # an existing sequence header and HDR10 metadata stay in front; the last OBU gets a size field
    assert st.add_av1_meta(_obu(1, _seq()) + cll + FRAME, RPU2) == _obu(1, _seq()) + cll + RPU2 + FRAME
    got = st.split_obus(st.add_av1_meta(FRAME, RPU1 + RPU2))
    assert [(t, p[:4]) for t, _o, p in got] == [(5, st.AV1_DV), (5, st.AV1_DV), (6, b"\x10\x00\x00\x00")]
    assert got[1][1] == RPU2 and len(RPU2) == 1 + 2 + 204  # header, two size bytes, payload: obu_size read back right
    assert st.add_av1_meta(b"", RPU1) == RPU1


def test_vpackets_gives_each_av1_picture_the_donors_obus_for_its_time(monkeypatch):
    inter = _obu(3, b"\x30\x00")
    pk = [(1, 0.0, True, _obu(1, _seq()) + KEY, None), (1, 0.04, False, inter, None), (1, 0.08, False, inter, None)]
    m2 = SimpleNamespace(tracks={1: {"private": _av1c()}}, vtrack=1)
    monkeypatch.setattr(st, "read_stream", lambda path: (m2, pk))
    seq = _obu(1, _seq())
    S = SimpleNamespace(vt={"codec": "V_AV1"}, keep_ps=seq, v={"av1": st.av1_seq_fields(_seq())}, rpus={100: [RPU1], 140: [RPU2], 180: [RPU1 + PLUS]})
    out = st.vpackets(S, "x", [100, 140, 180])
    assert [(t, k) for t, k, _d in out] == [(100, True), (140, False), (180, False)]
    assert [d for _t, _k, d in out] == [seq + RPU1 + KEY, RPU2 + inter, RPU1 + PLUS + inter]
    S.rpus = None
    assert [d for _t, _k, d in st.vpackets(S, "x", [100, 140, 180])] == [seq + KEY, inter, inter]


def test_vpackets_starts_a_key_frame_of_our_own_sequence_with_our_header_not_the_originals(monkeypatch):
    ours, cll, inter = _obu(1, _seq(enable_cdef=0)), _obu(5, b"\x01\x03\xe8\x01\x90"), _obu(3, b"\x30\x00")
    pk = [(1, 0.0, True, _obu(2, b"") + ours + KEY, None), (1, 0.04, False, inter, None)]
    monkeypatch.setattr(st, "read_stream", lambda path: (SimpleNamespace(tracks={1: {"private": _av1c()}}, vtrack=1), pk))
    S = SimpleNamespace(vt={"codec": "V_AV1"}, keep_ps=cll, rpus={100: [RPU1], 140: [RPU2]},
                        v={"av1": st.av1_seq_fields(_seq(enable_filter_intra=1)), "av1_own": (ours, st.av1_seq_fields(_seq(enable_cdef=0)))})
    # our header, the original's HDR10 metadata (libdav1d drops what it held at a new header), the donor's RPU, the frame
    assert [d for _t, _k, d in st.vpackets(S, "x", [100, 140])] == [ours + cll + RPU1 + KEY, RPU2 + inter]


def test_donor_rpus_reads_an_av1_donors_metadata_obus_by_display_time(tmp_path):
    seq = _obu(1, _seq(w=640, h=360))
    p = str(tmp_path / "d.mkv")
    make_mkv(p, tracks_body=_track(1, 1, "V_AV1", w=640, h=360, cp=_av1c(seq)) + _track(2, 2, "A_OPUS", ch=2),
             vdata=RPU1 + PLUS + FRAME)
    m = st.MkvLayout(p)
    try:
        got = st.donor_rpus(m, {1500: 2.0, 3500: 4.0}, st._is_av1_dolby_or_plus, av1=True)
        assert got == {1500: RPU1 + PLUS, 3500: RPU1 + PLUS}
        with pytest.raises(st.Refuse, match="no Dolby Vision RPU for 1 of 2"):
            st.donor_rpus(m, {1: 2.0, 2: 3.0}, st._is_av1_dolby_or_plus, av1=True)
        with pytest.raises(st.Refuse, match="needs a HEVC donor"):
            st.donor_rpus(m, {1: 2.0})
        v = dict(pix_fmt="yuv420p10le")
        rv = dict(width=640, height=360, pix_fmt="yuv420p10le")
        assert st.donor_av1_meta({"w": 640, "h": 360}, v, rv, m, {1: 2.0}) == {1: [RPU1 + PLUS]}
        assert st.donor_av1_meta({"w": 640, "h": 360}, v, rv, m, {1: 3.0}) is None  # no picture at 3 s: lost, reported
        assert st.donor_av1_meta({"w": 1920, "h": 1080}, v, rv, m, {1: 2.0}) is None  # not our size
        assert st.donor_av1_meta({"w": 640, "h": 360}, dict(v, post_vf="x"), rv, m, {1: 2.0}) is None
    finally:
        m.f.close()


def test_an_untagged_donor_gets_the_originals_colour_tags_filled_in_by_the_encode(av1_ffmpeg, tmp_path, monkeypatch):
    """the recorded encode of the test above is from before this fill, so the decision is read off the plan's video settings
    and the command made from them; nothing is encoded"""
    monkeypatch.setattr(st, "av1_seq_edits", lambda *a: {})
    monkeypatch.setattr(st, "_AV1_FIT", {})
    if "librav1e" not in subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout:
        pytest.skip("no librav1e")
    orig, donor = str(tmp_path / "rav1e.mkv"), str(tmp_path / "donor.mkv")
    _ff(*SRC, "-pix_fmt", "yuv420p10le", "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
        "-c:v", "librav1e", "-speed", "10", "-qp", "100", "-g", str(FPS), "-c:a", "ac3", orig)
    _ff(*SRC, *DONORS["sdr"], "-c:a", "ac3", donor)
    assert st.rebuild_blockers(orig) is None  # the probe encode of the header, recorded: the plan finds its answer
    seen, real = [], st.plan

    def stop(a, rep, work):
        seen.append(real(a, rep, work).v)
        raise KeyboardInterrupt
    monkeypatch.setattr(st, "plan", stop)
    with pytest.raises(KeyboardInterrupt):
        st.main(["--orig", orig, "--repl", donor, "--t0", str(T0), "--len", str(LEN), "--out", str(tmp_path / "out"), "--video-encoder", "libaom-av1"])
    v = seen[0]
    assert v["space"] == "bt709" and v["donor"]["space"] is None  # ours is tagged, the donor's pictures are not
    c = st.video_cmd(v, donor, 0, 1.0, 1e6, 2e6, 2e6, [], str(tmp_path / "o.mkv"))
    assert c[c.index("-vf") + 1].startswith("setparams=colorspace=bt709,")

