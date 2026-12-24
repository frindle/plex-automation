"""stitch.py's MPEG-2 path (mpeg2.py): headers read and patched bit by bit, the cadence of the field flags, the end of
the stretch, and the gate. All byte-level: no encodes."""
import pytest

from tiering.offload import mpeg2 as m2
from tiering.offload import stitch as st
from tiering.offload.tests.test_stitch import _track, make_mkv

SC = b"\x00\x00\x01"


def _b(fields):
    s = "".join(format(v, "0%db" % n) for v, n in fields)
    return int(s + "0" * (-len(s) % 8), 2).to_bytes((len(s) + 7) // 8, "big")


def seq(w=720, h=480, aspect=2, frc=4, pl=0x48, prog=1, chroma=1, intra=None, frn=0, frd=0):
    s = SC + b"\xb3" + _b([(w, 12), (h, 12), (aspect, 4), (frc, 4), (0x3ffff, 18), (1, 1), (112, 10), (0, 1), (intra is not None, 1)])
    s += intra if intra else b""
    s += b"\x00" if intra is None else b""  # the zero bits of load_non_intra and the padding
    return s + SC + b"\xb5" + _b([(1, 4), (pl, 8), (prog, 1), (chroma, 2), (0, 2), (0, 2), (0, 12), (1, 1), (0, 8), (0, 1), (frn, 2), (frd, 5)])


def pic(typ=2, tff=0, rff=0, pf=1, struct=3):
    return (SC + b"\x00" + _b([(0, 10), (typ, 3), (0xffff, 16)]) + SC + b"\xb5"
            + bytes([0x8f, 0xff, struct, tff << 7 | rff << 1 | 1, pf << 7]) + SC + b"\x01\xaa")


def gop(closed=1, broken=0):
    return SC + b"\xb8" + _b([(0, 25), (closed, 1), (broken, 1), (0, 5)])


def test_header_fields_and_picture_flags():
    f = m2.seq_header(b"\x00" + seq(w=720, h=576, aspect=3, frc=3, pl=0x48))
    assert (f["w"], f["h"], f["aspect"], f["frc"], f["pl"], f["prog"], f["chroma"]) == (720, 576, 3, 3, 0x48, 1, 1)
    assert m2.flags(pic(tff=1, rff=1, pf=1)) == (1, 1, 1) and m2.flags(pic(tff=0, rff=0, pf=0)) == (0, 0, 0)
    assert [p["type"] for p in m2.pictures(pic(1) + pic(3))] == [1, 3]
    assert m2.gop_closed(gop(1)) and not m2.gop_closed(gop(0)) and m2.gop_closed(gop(0, 1)) and m2.gop_closed(pic()) is None


def test_put_roundtrip():
    d = bytearray(b"\xff\x00\xff")
    m2._put(d, 5, 9, 0b101010101)
    assert m2._bits(bytes(d), 5, 9) == 0b101010101 and d[0] >> 3 == 0b11111 and d[2] & 0x3f == 0x3f


def test_junction_closed_and_open_gops():
    i = seq() + gop(1) + pic(1)
    b = pic(3)
    assert m2.junction([(10, i)]) == ([], [], [], None)
    assert m2.junction([(10, i), (8, b), (9, b)]) == ([], [8, 9], [], None)
    o = seq() + gop(0) + pic(1)
    assert m2.junction([(10, o), (8, b), (9, b)]) == ([8, 9], [], [], None)
    assert m2.junction([(10, pic(2))])[3]
    assert m2.junction([(10, i), (8, pic(2))])[3]


def test_cadence_carries_a_32_telecine_and_refuses_what_it_cannot_prove():
    cyc = [(1, 1, 1), (0, 0, 1), (0, 1, 1), (1, 0, 1)]
    hist = [cyc[i % 4] for i in range(32)]
    assert m2.cadence(hist, [cyc[(5 + k) % 4] for k in range(4)], 5) == [cyc[i % 4] for i in range(5)]
    assert m2.cadence([(0, 0, 1)] * 6, [(0, 0, 1)] * 3, 3) == [(0, 0, 1)] * 3
    with pytest.raises(st.JoinRefuse):
        m2.cadence(hist, [cyc[(6 + k) % 4] for k in range(4)], 5)  # the gap's length does not meet the cadence after it
    with pytest.raises(st.OrigRefuse, match="repeat"):
        m2.cadence([(0, 0, 1), (1, 1, 1), (0, 1, 1), (1, 0, 1), (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 0, 1), (0, 1, 1), (1, 1, 1)] * 1, [], 3)
    with pytest.raises(st.OrigRefuse):
        m2.cadence([None] * 8, [], 3)
    with pytest.raises(st.OrigRefuse, match="too few"):
        m2.cadence([(0, 0, 1)], [], 3)


class _Orig:
    def __init__(self, blocks):
        self.blocks = blocks

    def clusters(self, a, b, strict=False):
        yield (a, 0, 0, [(1, t, True, d, 0) for t, d in self.blocks])


def test_stretch_refuses_interlaced_frames():
    hist = [(i, pic(2, 0, 0, 0)) for i in range(8)]
    with pytest.raises(st.OrigRefuse, match="interlaced"):
        m2.stretch(_Orig(hist), [(0, 0)], 1, 100, [(20, seq() + gop(1) + pic(1, 0, 0, 0))], [10, 11])


def test_a_header_cut_at_its_extension_and_an_old_picture_without_flags_do_not_raise():
    assert "ext" not in m2.seq_header(seq()[:17])  # ends at the extension's start code
    bare = SC + b"\x00" + _b([(0, 10), (2, 3), (0xffff, 16)]) + SC + b"\x01\xaa"  # no picture coding extension
    hist = [(0, bare)] + [(i, pic(2, 0, 0, 1)) for i in range(1, 40)]
    s = m2.stretch(_Orig(hist), [(0, 0)], 1, 100, [(50, seq() + gop(1) + pic(1, 0, 0, 1))], [40, 41])
    assert s["flag_of"] == {40: (0, 0, 1), 41: (0, 0, 1)}


def test_stretch_flags_and_cc():
    hist = [(i, pic(2, 0, 0, 1) + (b"\x00\x00\x01\xb2GA94" if i == 3 else b"")) for i in range(8)]
    s = m2.stretch(_Orig(hist), [(0, 0)], 1, 100, [(20, seq() + gop(1) + pic(1, 0, 0, 1))], [10, 11])
    assert s["flag_of"] == {10: (0, 0, 1), 11: (0, 0, 1)} and s["bseq"] and s["cc"]


def test_fix_patches_headers_and_flags():
    o = m2.seq_header(seq(aspect=3, pl=0x48, prog=0))
    ours = seq(aspect=1, pl=0x4a, prog=1) + gop(1) + pic(1)
    st_ = {"flag_of": {100: (1, 1, 1), 140: (0, 0, 1)}, "bseq": True}
    (t0, k0, d0), (t1, k1, d1) = m2.fix([(0.0, True, ours), (0.04, False, pic(2))], [100, 140], o, st_)
    assert (t0, k0, t1, k1) == (100, True, 140, False)
    f = m2.seq_header(d0)
    assert (f["aspect"], f["pl"], f["prog"]) == (3, 0x48, 0) and m2.flags(d0) == (1, 1, 1) and m2.flags(d1) == (0, 0, 1)
    with pytest.raises(st.Refuse, match="not the original's"):
        m2.fix([(0.0, True, seq(w=704) + pic(1))], [100], o, st_)
    with pytest.raises(st.ToolError, match="without a sequence header"):
        m2.fix([(0.0, True, pic(1))], [100], o, st_)
    with pytest.raises(st.ToolError, match="frame picture"):
        m2.fix([(0.0, True, seq() + pic(1, struct=1))], [100], o, {"flag_of": {100: (0, 0, 1)}, "bseq": True})
    intra = bytes(range(64))
    with pytest.raises(st.OrigRefuse, match="matrices"):
        m2.fix([(0.0, True, seq(intra=intra) + pic(1))], [100], o, {"flag_of": {100: (0, 0, 1)}, "bseq": False})
    assert m2.fix([(0.0, True, seq(intra=intra) + pic(1))], [100], o, {"flag_of": {100: (0, 0, 1)}, "bseq": True})


def test_blockers(monkeypatch):
    assert "not proved" in m2.blockers({"private": seq()})
    monkeypatch.setattr(m2, "PROVEN", True)
    def vt(**kw):
        return {"private": seq(**kw)}
    assert m2.blockers(vt()) is None and m2.blockers(vt(prog=0, h=576)) is None
    assert "no sequence header" in m2.blockers({"private": b""})
    assert "chroma" in m2.blockers(vt(chroma=2)) and "profile" in m2.blockers(vt(pl=0x80))
    assert "interlaced" in m2.blockers(vt(prog=0, h=488))


def test_gate_needs_a_gpu_encoder_whatever_cpu_encodes_say(tmp_path, monkeypatch):
    monkeypatch.setenv("TIERING_QSV", "1")
    monkeypatch.setattr(m2, "PROVEN", True)
    p = str(tmp_path / "f.mkv")
    make_mkv(p, tracks_body=_track(1, 1, "V_MPEG2", w=720, h=480, cp=seq()) + _track(2, 2, "A_AC3", ch=2), vdata=seq() + gop() + pic(1))
    for cpu in ("0", "1"):
        monkeypatch.setenv("TIERING_CPU_ENCODE", cpu)
        monkeypatch.setattr(st, "gpu_opens", lambda e, pf: (e, pf) == ("mpeg2_qsv", "yuv420p"))
        assert st.rebuild_blockers(p) is None
        monkeypatch.setattr(st, "gpu_opens", lambda e, pf: False)
        assert "no GPU encoder opens mpeg2" in st.rebuild_blockers(p)
