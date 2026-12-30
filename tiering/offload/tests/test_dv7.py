"""Dolby Vision profile 7 on the GPU rebuild: the RPU reader and rewriter (dvrpu), the EL scan, the donor's RPU per picture.
Pure Python, no ffmpeg."""
import os
import pathlib
import sys
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from tiering.offload import dvrpu, stitch as st  # noqa: E402
from tiering.offload.tests.test_stitch import _dv_track, _track, make_mkv, _dv, _stretch  # noqa: E402

# a real profile 7 MEL picture's RPU NAL (a 1984 UHD release): residual on, NLQ slopes all 0, one DM section with ext blocks
MEL = bytes.fromhex(
    "7c011908090840613650af003ff801ffc00ffc001fffa000001000000d0000030080000068000004000003000040000020000020000003000400000302000003020000"
    "030000400000200000200000344acc00006bd44acdf3f9d6384acc8994000003020000030010000003001000000300386c4486030c14bc611c0a28000003034c7cb5ff"
    "fe0000030000030000030000c0401f01c2a100300800474a6680c028215cf7e34e48008004000180564701d000f4b0010008000300b01e006001ffa002001000080830"
    "e21420140000030000030000030048301f4000080ea00648d739e55280")


def _fel(nal=MEL):
    """the same RPU with a nonzero NLQ slope in its first component: the residual of a full enhancement layer"""
    h = dvrpu.parse_rpu(nal)
    s = list(dvrpu.bits_of(h["rbsp"], 0, len(h["rbsp"]) * 8))
    s[h["nlq_data"][0] + 10 + 3 + 23 + 1 + 12] = "1"  # off 10 bits, in_max ue(1) + 23, slope ue(0) then its fraction
    body = int("".join(s), 2).to_bytes(len(s) // 8, "big")[:-5]
    return bytes(nal[:2]) + dvrpu.escape(b"\x19" + body + dvrpu.crc32_mpeg2(body).to_bytes(4, "big") + b"\x80")


def test_the_reader_finds_the_el_mapping_and_calls_a_flat_one_minimum():
    h = dvrpu.parse_rpu(MEL)
    assert (h["profile"], h["disable_residual"], h["bl_bits"], h["el_bits"]) == (1, 0, 10, 10)
    assert dvrpu.is_mel(h) and len(h["nlq"]) == 3
    assert dvrpu.crc32_mpeg2(h["rbsp"][:-1]) == 0  # its CRC32 covers everything before the terminator
    f = dvrpu.parse_rpu(_fel())
    assert f and not dvrpu.is_mel(f)
    assert dvrpu.parse_rpu(bytes([62 << 1, 1, 0x19, 1, 2, 3, 4, 5, 6])) is None and dvrpu.parse_rpu(b"\x40\x01abcdefgh") is None


@pytest.mark.parametrize("src", [MEL, "fel"])
def test_dropping_the_el_mapping_keeps_the_rest_and_redoes_the_crc(src):
    src = _fel() if src == "fel" else src
    a, out = dvrpu.parse_rpu(src), dvrpu.drop_el(src)
    h = dvrpu.parse_rpu(out)
    assert h["disable_residual"] == 1 and "nlq" not in h and len(out) < len(src)
    assert dvrpu.crc32_mpeg2(h["rbsp"][:-1]) == 0 and h["rbsp"][-1] == 0x80
    # the DM section and its extension blocks (byte aligned) are the original's, bit for bit
    assert h["rbsp"][-60:-5] == a["rbsp"][-60:-5]
    assert dvrpu.drop_el(out) == out                      # nothing to drop: the same bytes
    assert dvrpu.drop_el(b"\x7c\x01\x19" + bytes(30)) is None


def test_an_rpu_that_ends_inside_its_dm_section_cannot_be_rewritten():
    """drop_el raised ValueError there; None is what it promises and what its callers in stitch turn into a refusal."""
    h = dvrpu.parse_rpu(MEL)
    cut = h["rbsp"][:(h["dm_pos"] + 7) // 8 + 2]
    assert dvrpu.drop_el(MEL[:2] + dvrpu.escape(b"\x19" + cut)) is None


def test_escape_and_unescape_are_inverses():
    raw = b"\x01\x00\x00\x01\x00\x00\x00\x02\x00\x00\x04\x00\x00"
    assert dvrpu.unescape(dvrpu.escape(raw)) == raw and b"\0\0\1" not in dvrpu.escape(raw)


EL = bytes([63 << 1, 1, 35 << 1, 1, 0x50])
SLICE = bytes([1 << 1, 1, 9])


def _p7_file(tmp_path, *nals):
    p = str(tmp_path / "p7.mkv")
    make_mkv(p, tracks_body=_dv_track(1, "V_MPEGH/ISO/HEVC", 7, 6, b"dvcC") + _track(2, 2, "A_EAC3", ch=6),
             vdata=st.length_prefixed(list(nals), 4))
    return p


@pytest.mark.parametrize("nals,want", [
    ((SLICE, EL, MEL), (True, False)),          # MEL: the EL is in the track, the residual is flat
    ((SLICE, EL, "fel"), (True, True)),         # FEL
    ((SLICE, MEL), (False, False)),             # EL stripped from the track: only the RPU is left
    ((SLICE, EL, bytes([62 << 1, 1, 0x19, 1, 2, 3, 4, 5, 6])), (True, True)),   # an RPU this cannot read
])
def test_the_scan_tells_a_missing_el_from_a_minimum_and_a_full_one(tmp_path, nals, want):
    p = _p7_file(tmp_path, *[_fel() if n == "fel" else n for n in nals])
    m = st.MkvLayout(p)
    try:
        assert st.dv7_layers(m, m.tracks[1]) == want
    finally:
        m.f.close()


def test_rebuild_blockers_name_a_full_enhancement_layer_and_let_the_rest_through(tmp_path, monkeypatch):
    monkeypatch.setenv("TIERING_CPU_ENCODE", "1")
    assert st.rebuild_blockers(_p7_file(tmp_path, SLICE, EL, MEL)) is None
    assert st.rebuild_blockers(_p7_file(tmp_path, SLICE, MEL)) is None
    why = st.rebuild_blockers(_p7_file(tmp_path, SLICE, EL, _fel()))
    assert "profile 7" in why and "FEL" in why


def test_a_release_still_on_usenet_is_judged_whole_and_its_stub_without_the_middle(tmp_path, monkeypatch):
    monkeypatch.setenv("TIERING_CPU_ENCODE", "1")
    p = pathlib.Path(_p7_file(tmp_path, SLICE, EL, MEL))
    raw = p.read_bytes()
    assert st.rebuild_blockers(st.RangeFile(lambda lo, n: raw[lo:lo + n], len(raw))) is None
    fel = pathlib.Path(_p7_file(tmp_path, SLICE, EL, _fel())).read_bytes()
    assert "FEL" in st.rebuild_blockers(st.RangeFile(lambda lo, n: fel[lo:lo + n], len(fel)))
    m = st.MkvLayout(str(p))
    lo, hi = m.vcues()[1][1], m.vcues()[-1][1]
    m.f.close()
    p.write_bytes(raw[:lo] + bytes(hi - lo) + raw[hi:])
    with pytest.raises(ValueError, match="bad vint"):  # what refused the first Dolby Vision remux after its download
        st.rebuild_blockers(str(p))
    assert st.rebuild_blockers(str(p), middle=False) is None


def test_a_release_with_no_usable_index_is_refused_without_reading_it_through(tmp_path, monkeypatch):
    monkeypatch.setattr(st.RangeFile, "BLOCK", 64)
    p = _p7_file(tmp_path, SLICE + b"\x09" * 20000, EL, MEL)
    raw = pathlib.Path(p).read_bytes()
    m = st.MkvLayout(p)
    cues = m._cue_src[1]
    m.f.close()
    named = st.element(st.SEEKID, st.enc_id(st.CUES))
    assert raw.count(named) == 1
    for bad, why in ((raw[:cues] + b"\xbb\x88" + raw[cues + 2:], "damaged index"),  # cut off inside its first point
                     (raw.replace(named, st.element(st.SEEKID, st.enc_id(st.SEEKHEAD))), "index not named in the header")):
        got = []
        assert why in st.rebuild_blockers(st.RangeFile(lambda lo, n, b=bad, g=got: g.append(n) or b[lo:lo + n], len(bad)))
        assert sum(got) < len(raw) // 10


def test_own_meta_says_when_the_track_has_an_el(tmp_path):
    p = _p7_file(tmp_path, SLICE, EL, MEL)
    m = st.MkvLayout(p)
    try:
        el = []
        assert st.own_meta(m, m.vcues(), 1, 10 ** 9, 4, el=el) == [MEL] and el == [True]
    finally:
        m.f.close()


def _real_donor(n=12):
    rpus = [MEL, dvrpu.drop_el(MEL)]
    blocks = [(1, i * 0.04, True, st.length_prefixed([bytes([1 << 1, 1, i]), rpus[i % 2]], 4), 0) for i in range(n)]
    cp = bytes(21) + b"\x03\x00" + b"\x00"
    return SimpleNamespace(tracks={1: {"codec": "V_MPEGH/ISO/HEVC", "private": cp}}, vtrack=1, scale=st.NS, end=999,
                           vcues=lambda: [(0, 0)], clusters=lambda a, b, strict=False: [(0, 0, 0, blocks)]), rpus


def test_a_profile_7_stretch_takes_a_profile_7_or_8_donors_rpu_of_each_picture():
    vt, v, want = _stretch(vt_dv=(7, 6))
    donor, rpus = _real_donor()
    for prof in (7, 8):
        meta, per = st.donor_meta(vt, v, _dv(prof), donor, want, [MEL])
        assert meta == [] and per == {k: [rpus[k % 2]] for k in want}   # as the donor wrote them
    meta, per = st.donor_meta(vt, v, _dv(5, 0), donor, want, [MEL])     # a profile 5 donor maps IPT: the original's repeated
    assert meta == [MEL] and per is None


def test_a_stretch_whose_track_has_an_el_takes_the_donors_rpu_without_its_el_mapping():
    vt, v, want = _stretch(vt_dv=(7, 6))
    donor, rpus = _real_donor()
    meta, per = st.donor_meta(vt, v, _dv(7), donor, want, [MEL], drop_el=True)
    assert per == {k: [dvrpu.drop_el(MEL)] for k in want}
    assert all("nlq" not in dvrpu.parse_rpu(x[0]) for x in per.values())
    with pytest.raises(st.Refuse, match="enhancement layer mapping"):
        bad = SimpleNamespace(**{**vars(donor), "clusters": lambda a, b, strict=False: [
            (0, 0, 0, [(1, i * 0.04, True, st.length_prefixed([bytes([1 << 1, 1, i]), bytes([62 << 1, 1, 0x19, i, 2, 3, 4, 5, 6])], 4), 0)
                       for i in range(12)])]})
        st.donor_meta(vt, v, _dv(7), bad, want, [MEL], drop_el=True)


def test_the_originals_own_rpu_loses_its_el_mapping_and_a_full_el_refuses():
    assert dvrpu.parse_rpu(st.el_free_meta([MEL])[0])["disable_residual"] == 1
    with pytest.raises(st.OrigRefuse, match="full enhancement layer"):
        st.el_free_meta([_fel()])
