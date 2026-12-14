"""avistitch: the AVI layout, what the offload keeps, the VOP structure read back, display order, N-VOPs, filler. Pure Python."""
import os
import struct
import sys
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from tiering.offload import avistitch as av  # noqa: E402
from tiering.offload import subkeep  # noqa: E402

TB = 5  # vop_time_increment bits of the synthetic VOL (resolution 25)


def _bits(s):
    s += "0" * (-len(s) % 8)
    return int(s, 2).to_bytes(len(s) // 8, "big")


def vol(res=25, w=64, h=48):
    s = ("0" + "00000001" + "0" + "0001" + "0" + "00" + "1" + format(res, "016b") + "1" + "0" + "1"
         + format(w, "013b") + "1" + format(h, "013b") + "1" + "0" + "1" + "0" + "0" + "0" + "1" + "1" + "0" + "0")
    return b"\x00\x00\x01\x20" + _bits(s)


def vop(ct, inc, body=b"", m=0, coded=1):
    s = format(ct, "02b") + "1" * m + "0" + "1" + format(inc, "0%db" % TB) + "1" + str(coded)
    return av.SC_VOP + _bits(s).ljust(4, b"\x00") + body


def chunk(cid, data):
    return cid + struct.pack("<I", len(data)) + data + (b"\x00" if len(data) & 1 else b"")


def make_avi(path, payloads, keys, absolute=False, rate=25):
    strh = b"vids" + b"XVID" + struct.pack("<IHHIIIIIIII", 0, 0, 0, 0, 1, rate, 0, len(payloads), 0, 0, 0) + b"\x00" * 8
    strf = struct.pack("<IiiHH4sIiiII", 40, 64, 48, 1, 24, b"XVID", 0, 0, 0, 0, 0)
    strl = b"strl" + chunk(b"strh", strh) + chunk(b"strf", strf)
    hdrl = b"hdrl" + chunk(b"avih", b"\x00" * 56) + chunk(b"LIST", strl)
    movi_body, ents, pos = b"", [], 4  # offsets count from the 'movi' fourcc
    for p, k in zip(payloads, keys):
        ents.append((b"00dc", 0x10 if k else 0, pos, len(p)))
        c = chunk(b"00dc", p)
        movi_body += c
        pos += len(c)
    head = 12 + 8 + len(hdrl) + (len(hdrl) & 1) + 8  # where the 'movi' fourcc sits
    base = head if absolute else 0
    idx = b"".join(struct.pack("<4sIII", c, f, o + base, n) for c, f, o, n in ents)
    body = b"AVI " + chunk(b"LIST", hdrl) + chunk(b"LIST", b"movi" + movi_body) + chunk(b"idx1", idx)
    with open(path, "wb") as f:
        f.write(b"RIFF" + struct.pack("<I", len(body)) + body)


def gop():
    key = vol() + vop(0, 0, b"\x11\x22\x33\x44\x55")
    return [key, vop(1, 1, b"\xaa" * 7), vop(1, 2, b"\xbb" * 4, coded=0)[:8], vop(2, 3, b"\xcc" * 6)]


@pytest.mark.parametrize("absolute", [False, True])
def test_layout_reads_idx1_relative_or_absolute(tmp_path, absolute):
    p = tmp_path / "a.avi"
    pl = gop()
    make_avi(p, pl, [1, 0, 0, 0], absolute)
    assert av.is_avi(str(p))
    m = av.AviLayout(str(p))
    try:
        assert m.sizes == [len(x) for x in pl] and m.sync == [0] and m.vtrack == 0
        assert [m._read(o, n) for o, n in zip(m.offs, m.sizes)] == pl
        assert m.timescale == 25 and m.cts[2] == 2
    finally:
        m.f.close()


def test_keep_spans_keeps_vop_heads_and_whole_nvops(tmp_path):
    p = tmp_path / "a.avi"
    pl = gop()
    make_avi(p, pl, [1, 0, 0, 0])
    m = av.AviLayout(str(p))
    offs = list(m.offs)
    m.f.close()
    sp = av.keep_spans(str(p), offs[0], offs[-1] + len(pl[-1]))
    vl = len(vol())
    assert sp == [(offs[0] + vl + 8, 5), (offs[1] + 8, 7), (offs[3] + 8, 6)]  # the N-VOP chunk has none


def test_structure_is_read_back_from_the_kept_bytes(tmp_path):
    p = tmp_path / "a.avi"
    pl = gop() + [vop(1, 4, b"\x01" * 9) + vop(2, 5, b"\x02" * 3)]  # a packed chunk
    make_avi(p, pl, [1, 0, 0, 0, 0])
    m = av.AviLayout(str(p))
    offs, sizes = list(m.offs), list(m.sizes)
    m.f.close()
    lo, hi = offs[0], offs[-1] + sizes[-1]
    sp = av.keep_spans(str(p), lo, hi)
    data = p.read_bytes()
    out, runs, at, fo = b"", [], lo, 0
    for o, n in sp + [(hi, 0)]:  # what KeepTap writes: every byte outside the spans, as runs
        if o > at:
            runs.append((at, o - at, fo))
            out += data[at:o]
            fo += o - at
        at = o + n
    kp = tmp_path / "k"
    kp.write_bytes(out)
    kept = subkeep.Kept(str(kp), lo, hi, runs)
    with open(kp, "rb") as f:
        pre, vs = av.struct_of_kept(f, kept, offs[0], sizes[0], TB)
        assert pre == vol() and [(v.t, v.ln) for v in vs] == [("I", 5 + 8)]
        _pre, vs = av.struct_of_kept(f, kept, offs[2], sizes[2], TB)
        assert [(v.t, v.coded) for v in vs] == [("P", False)]
        _pre, vs = av.struct_of_kept(f, kept, offs[4], sizes[4], TB)
        assert [(v.t, v.ln, v.inc) for v in vs] == [("P", 8 + 9, 4), ("B", 8 + 3, 5)]
    with pytest.raises(ValueError):
        kept.read(offs[1] + 8, offs[1] + 9)  # a VOP body is not kept


def _chs(*kinds):
    return [(b"", [av.Vop(t=t, m=0, inc=0, coded=c, off=0, ln=10) for t, c in k]) for k in kinds]


def test_display_order_one_vop_per_chunk():
    s = av.frame_plan(_chs([("I", 1)], [("P", 1)], [("B", 1)], [("B", 1)], [("P", 1)]))
    assert [x.t for x in s] == list("IBBPP")
    assert [x.ref[0] for x in s] == [0, 2, 3, 1, 4]
    assert av.coded_order(s) == [0, 3, 1, 2, 4]


def test_display_order_packed_with_placeholders():
    s = av.frame_plan(_chs([("I", 1)], [("P", 1), ("B", 1)], [("P", 0)], [("P", 1), ("B", 1)], [("P", 0)]))
    assert [x.t for x in s] == list("IBPBP")
    assert [x.ref for x in s] == [(0, 0), (1, 1), (1, 0), (3, 1), (3, 0)]
    assert [x.ph for x in s] == [None, None, 2, None, 4]
    with pytest.raises(ValueError):  # an anchor still waiting at the end of the GOP
        av.frame_plan(_chs([("I", 1)], [("P", 1), ("B", 1)]))


def test_gop_that_opens_on_a_b_or_has_an_inner_i_is_refused():
    with pytest.raises(ValueError):
        av.frame_plan(_chs([("I", 1)], [("B", 1)]))
    with pytest.raises(ValueError):
        av.frame_plan(_chs([("I", 1)], [("I", 1)]))


def test_not_coded_vop_writer_round_trips():
    for m, inc in ((0, 3), (2, 31)):
        n = av.nvop(1, m, inc, TB)
        assert n.startswith(av.SC_VOP) and b"\x00\x00\x01" not in n[4:]
        assert av.vop_head(n[4:8].ljust(4, b"\x00"), TB) == (1, m, inc, 0)
    assert len(av.nvop(1, 0, 3, TB)) == 6


def test_padding_never_forms_a_start_code():
    b = av.pad_vop(vop(1, 1, b"\x10\x20"), 400)
    assert len(b) == 400 and b"\x00\x00\x01" not in b[len(vop(1, 1, b"\x10\x20")) + 4:]
    assert av.pad_vop(b"ab", 4) == b"ab\x00\x00" and av.pad_vop(b"ab", 2) == b"ab"
    with pytest.raises(ValueError):
        av.pad_vop(b"abc", 2)


def test_vol_is_parsed_and_refusals_named():
    v = av.parse_vol(b"\xff" + vol(30000, 640, 352))
    assert (v["res"], v["tbits"], v["w"], v["h"], v["quant_type"]) == (30000, 15, 640, 352, 0)
    assert av.vol_why(v) is None and av.vol_why(dict(v, qpel=1)) == "quarter-pel motion"
    assert av.vol_why(dict(v, interlaced=1)) == "interlaced video"


def test_blockers_names_why(tmp_path):
    p = tmp_path / "a.avi"
    p.write_bytes(b"RIFF\x04\x00\x00\x00AVI ")
    assert av.blockers(str(p)).startswith("avi stitch cannot read")
    make_avi(p, gop(), [1, 0, 0, 0])
    assert av.blockers(str(p)) == "too few frames or keyframes"


def test_time_base_increment_and_refusals():
    m = SimpleNamespace(tracks={1: dict(rate=30000, tick=1001)}, vtrack=1)
    v = av.parse_vol(b"\xff" + vol(30000, 640, 352))
    assert v["fixed"] == 0 and av._vop_inc(m, v) == 1001 and av._time_why(m, v) is None
    assert av._vop_inc(m, dict(v, fixed=1, finc=500)) == 500
    assert av._time_why(m, dict(v, res=0)) and av._time_why(m, dict(v, fixed=1, finc=0))
    assert av._time_why(m, dict(v, res=70000))


def test_read_packets_divides_pts_by_the_frame_step(tmp_path):
    f = tmp_path / "o.vop"
    f.write_bytes(b"".join(struct.pack(">IcI", 2, t, pts) + b"xy" for t, pts in ((b"I", 0), (b"P", 3003), (b"B", 1001))))
    assert [(t, i) for t, i, _ in av._read_packets(str(f), 1001)] == [("I", 0), ("P", 3), ("B", 1)]
