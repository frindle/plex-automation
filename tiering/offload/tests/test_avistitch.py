"""avistitch: the AVI layout, what the offload keeps, the VOP structure read back, display order, N-VOPs, filler. Pure Python."""
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
from collections import Counter
from fractions import Fraction
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from tiering.offload import avistitch as av  # noqa: E402
from tiering.offload import subkeep  # noqa: E402

TB = 5  # vop_time_increment bits of the synthetic VOL (resolution 25)


def test_with_cpu_encodes_off_an_avi_rebuild_refuses_before_any_encode(monkeypatch):
    # the offload gate keeps AVIs local with the switch off, but one offloaded before would still reach vopenc
    monkeypatch.setenv("TIERING_CPU_ENCODE", "0")
    orig = SimpleNamespace(tracks={1: {"codec": av.MPEG4}}, vtrack=1, timescale=1000)
    with pytest.raises(av.sx.OrigRefuse, match="TIERING_CPU_ENCODE"):
        av._plan(orig, SimpleNamespace(at=0), {}, "/nonexistent")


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


def make_avi(path, payloads, keys, absolute=False, rate=25, w=64, h=48, fourcc=b"XVID"):
    strh = b"vids" + fourcc + struct.pack("<IHHIIIIIIII", 0, 0, 0, 0, 1, rate, 0, len(payloads), 0, 0, 0) + b"\x00" * 8
    strf = struct.pack("<IiiHH4sIiiII", 40, w, h, 1, 24, fourcc, 0, 0, 0, 0, 0)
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


def make_odml(path, payloads, keys, split, rate=25, w=64, h=48, fourcc=b"XVID"):
    """an OpenDML AVI as ffmpeg writes a file over 1 GB (which ffmpeg cannot be made to write small): chunks 0..split-1 in
    the first RIFF with their standard index (ix00) and an idx1 of those chunks only, the rest in a RIFF AVIX with its own
    ix00; the video's stream header holds the super index (indx) of the two"""
    def hdrl(sup):
        strh = b"vids" + fourcc + struct.pack("<IHHIIIIIIII", 0, 0, 0, 0, 1, rate, 0, len(payloads), 0, 0, 0) + b"\x00" * 8
        strf = struct.pack("<IiiHH4sIiiII", 40, w, h, 1, 24, fourcc, 0, 0, 0, 0, 0)
        indx = struct.pack("<HBBI4s12x", 4, 0, 0, len(sup), b"00dc") + b"".join(struct.pack("<QII", *e) for e in sup)
        strl = b"strl" + chunk(b"strh", strh) + chunk(b"strf", strf) + chunk(b"indx", indx)
        return b"hdrl" + chunk(b"avih", b"\x00" * 56) + chunk(b"LIST", strl) + chunk(b"LIST", b"odml" + chunk(b"dmlh", b"\x00" * 4))

    def segment(pos, pls, ks):
        """(movi LIST, its chunks' (payload position, size, key) and the ix chunk's position) for a LIST at pos"""
        body, ents, p = b"", [], pos + 12
        for pl, k in zip(pls, ks):
            ents.append((p + 8, len(pl), k))
            body += chunk(b"00dc", pl)
            p += 8 + len(pl) + (len(pl) & 1)
        ix = struct.pack("<HBBI4sQI", 2, 0, 1, len(ents), b"00dc", pos + 8, 0) + b"".join(
            struct.pack("<II", o - (pos + 8), n | (0 if k else 1 << 31)) for o, n, k in ents)
        return b"LIST" + struct.pack("<I", 4 + len(body) + 8 + len(ix)) + b"movi" + body + chunk(b"ix00", ix), ents, p

    top = 12 + 8 + len(hdrl([(0, 0, 0)] * 2))  # the first movi LIST
    m1, e1, ixpos = segment(top, payloads[:split], keys[:split])
    idx1 = b"".join(struct.pack("<4sIII", b"00dc", 0x10 if k else 0, o - 8 - (top + 8), n) for o, n, k in e1)
    first = b"AVI " + chunk(b"LIST", hdrl([(ixpos, 0, split), (0, 0, 0)])) + m1 + chunk(b"idx1", idx1)
    ax = 8 + len(first)  # the AVIX RIFF
    m2, _e2, ixpos2 = segment(ax + 12, payloads[split:], keys[split:])
    first = b"AVI " + chunk(b"LIST", hdrl([(ixpos, 0, split), (ixpos2, 0, len(payloads) - split)])) + m1 + chunk(b"idx1", idx1)
    with open(path, "wb") as f:
        f.write(b"RIFF" + struct.pack("<I", len(first)) + first + b"RIFF" + struct.pack("<I", 4 + len(m2)) + b"AVIX" + m2)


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


def test_match_post_reads_the_sound_match_from_the_keyframe_after_the_gap(tmp_path):
    # 25 fps, keyframes at 0 s, 2 s (the gap's end, ib = 2) and 4 s: a seek into [2 s, 4 s) lands on the keyframe whose header is punched
    p = tmp_path / "a.avi"
    pl = (gop() * 80)[:300]  # 12 s: room for the check after the gap
    make_avi(p, pl, [1 if i in (0, 50, 100) else 0 for i in range(len(pl))])
    m = av.AviLayout(str(p))
    try:
        assert m.sync == [0, 50, 100] and m.timescale == 25
        assert av._match_post(m, 50, 0.1, 2.1, 0.5) == pytest.approx(2.5)  # next keyframe 4.1 s, plus 0.5 s: 2.5 s after cB
        assert av._match_post(m, 50, 0.1, 2.1, 3.0) == 3.0  # already beyond it
        assert av._match_post(m, 100, 0.1, 4.1, 0.5) == 0.5  # no later keyframe: unchanged
    finally:
        m.f.close()


def test_match_post_keeps_the_check_after_the_gap_near_the_end(tmp_path):
    # keyframes every 10 s, 22 s of picture, gap ends at 10 s: the next keyframe leaves under 5 s for the check after the gap
    p = tmp_path / "a.avi"
    pl = (gop() * 600)[:550]
    make_avi(p, pl, [1 if i % 250 == 0 else 0 for i in range(len(pl))])
    m = av.AviLayout(str(p))
    try:
        assert m.sync == [0, 250, 500]
        assert av._match_post(m, 250, 0.1, 10.1, 0.5) == 0.5
    finally:
        m.f.close()


def test_plan_matches_the_sound_from_the_keyframe_after_the_gap(tmp_path, monkeypatch):
    """_plan hands find_offset what _match_post gives, and the tail that leaves: with the plain `post` the read after the gap
    is stamped a zeroed chunk early again"""
    p = tmp_path / "a.avi"
    pl = (gop() * 80)[:300]
    make_avi(p, pl, [1 if i in (0, 50, 100) else 0 for i in range(len(pl))])
    m = av.AviLayout(str(p))

    class Seen(Exception):
        pass

    def find_offset(src, repl, cA, cB, tail, rep, pre, post):
        raise Seen(cA, cB, tail, pre, post)
    monkeypatch.setenv("TIERING_CPU_ENCODE", "1")
    monkeypatch.setattr(av, "_gop_struct", lambda S, g: (None, None, "vol"))
    for name in ("vol_why", "_time_why", "_vol_key"):
        monkeypatch.setattr(av, name, lambda *a: None)
    monkeypatch.setattr(av, "_clock", lambda src, orig: 0.1)
    monkeypatch.setattr(av.sx, "ffprobe_json", lambda *a, **k: {})
    monkeypatch.setattr(av.avaudio, "seam_reach", lambda *a: ())
    monkeypatch.setattr(av.m4, "seam_margins", lambda rep: (1.0, 0.5))
    monkeypatch.setattr(av.sx, "find_offset", find_offset)
    at, to = m.offs[0], m.offs[50]  # the gap ends on the keyframe at 2 s; the next one is at 4 s
    a = SimpleNamespace(at=at, to=to, subs=subkeep.Kept(str(p), at, to, []), orig=str(p), repl="donor")
    try:
        with pytest.raises(Seen) as e:
            av._plan(m, a, {}, str(tmp_path / "w"))
    finally:
        m.f.close()
    assert e.value.args == pytest.approx((0.1, 2.1, 7.0, 1.0, 2.5))  # post 2.5 s, not 0.5; tail 12.1 - 2.1 - 2.5 - 0.5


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


def test_a_b_vop_is_padded_in_front_so_nothing_follows_it():
    v = vop(2, 1, b"\x10\x20")
    b = av.pad_vop(v, 100, front=True)
    assert len(b) == 100 and b.startswith(av.SC_UDATA) and b.endswith(v) and b"\x00\x00\x01" not in b[4:-len(v)]
    assert av.pad_vop(v, len(v) + 2, front=True) == b"\x00\x00" + v


# ---------------------------------------------------------------- a real rebuild with ffmpeg and vopenc

GOP, NFR, W, H = 25, 100, 128, 96


def _build_vopenc(tmp):
    exe = shutil.which("vopenc")
    if exe:
        return exe
    if not (shutil.which("cc") and shutil.which("pkg-config")):
        return None
    out = str(tmp / "vopenc")
    flags = subprocess.run(["pkg-config", "--cflags", "--libs", "libavcodec", "libavutil"], capture_output=True, text=True)
    if flags.returncode:
        return None
    r = subprocess.run(["cc", "-O1", "-o", out, os.path.join(HERE, "..", "vopenc.c")] + flags.stdout.split(), capture_output=True)
    if r.returncode:
        return None
    try:  # a noexec temp dir cannot run it
        subprocess.run([out], capture_output=True)
    except OSError:
        return None
    return out


@pytest.fixture(scope="module")
def vopenc_dir(tmp_path_factory):
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    d = tmp_path_factory.mktemp("bin")
    exe = _build_vopenc(d)
    if not exe:
        pytest.skip("vopenc cannot be built here")
    return os.path.dirname(exe)


def _es_vops(es):
    """[bytes] one per VOP in coded order; the headers before a VOP ride with it"""
    units = [(m.start(), es[m.start() + 3]) for m in re.finditer(b"\x00\x00\x01", es)]
    out, cur = [], None
    for i, (s, c) in enumerate(units):
        cur = s if cur is None else cur
        if c == 0xb6:
            out.append(es[cur:units[i + 1][0] if i + 1 < len(units) else len(es)])
            cur = None
    return out


def _pack(vops, tbits):
    """packed bitstream chunks: an anchor with the first B after it, the other Bs alone, then a not-coded VOP at the anchor's time"""
    ty = [av.vop_head(v[v.find(av.SC_VOP) + 4:v.find(av.SC_VOP) + 8], tbits) for v in vops]
    out, i = [], 0
    while i < len(vops):
        j = i + 1
        while j < len(vops) and ty[j][0] == 2:
            j += 1
        if j == i + 1:
            out.append(vops[i])
        else:
            out += [vops[i] + vops[i + 1]] + vops[i + 2:j] + [av.nvop(1, ty[i][1], ty[i][2], tbits)]
        i = j
    return out


def _src(seed=None):
    """the test picture, with noise of that seed"""
    return ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=%dx%d:rate=25:duration=%d%s" % (
        W, H, NFR // 25, ",noise=alls=8:allf=t:all_seed=%d" % seed if seed else "")]


STILL = (28, 32)  # tight: the original stands still from this anchor to the next one


def _rebuild(tmp, bf, packed, args=(), tight=False, types=None, dx50=False, empty=(), odml=0):
    """(ffmpeg's error lines, lowest PSNR of a frame, blockers of the original, _encode_gop's reports) of the AVI with
    all GOPs but its first and last rebuilt by _encode_gop (types: the frame types, else GOP-long ones; dx50: _dx50_like). tight: B slots as small as ours come out (the top quantizer, and
    other noise in the replacement), and a still stretch whose VOPs are smaller than any of a moving picture"""
    types = types or ["I" if i % GOP == 0 else "P" if (i % GOP) % (bf + 1) == 0 or i % GOP == GOP - 1 else "B" for i in range(NFR)]
    (tmp / "c.ctl").write_text("".join("%d %s %d\n" % (i, t, {"I": 4, "P": 6, "B": 31 if tight else 10}[t]) for i, t in enumerate(types)))
    src = _src(1 if tight else None)
    y4m = subprocess.run(src + ["-pix_fmt", "yuv420p", "-f", "yuv4mpegpipe", "-"], capture_output=True, check=True).stdout
    if tight:
        y4m, h, fs = bytearray(y4m), y4m.index(b"\n") + 1, 6 + W * H * 3 // 2
        for i in range(STILL[0] + 1, STILL[1]):
            y4m[h + i * fs:h + (i + 1) * fs] = y4m[h + STILL[0] * fs:h + (STILL[0] + 1) * fs]
    r = subprocess.run(["vopenc", str(tmp / "c.ctl"), str(tmp / "c.pk"), "bf=%d" % bf, "tb=25/1", "flags=+bitexact"] + list(args),
                       input=y4m, capture_output=True)
    assert r.returncode == 0, r.stderr[-500:]
    b, p, es = (tmp / "c.pk").read_bytes(), 0, b""
    while p + 9 <= len(b):
        n = struct.unpack_from(">I", b, p)[0]
        es += b[p + 9:p + 9 + n]
        p += 9 + n
    tb = av.parse_vol(es)["tbits"]
    ch = _es_vops(es)
    if packed:
        ch = _pack(ch, tb)
    if dx50:  # what ffmpeg knows packed B-VOPs by
        ch = [c.replace(av.SC_VOP, b"\x00\x00\x01\xb2DivX503b1393p" + av.SC_VOP, 1) if b"\x00\x00\x01\x20" in c else c for c in ch]
    keys = [av.vop_head(c[c.find(av.SC_VOP) + 4:c.find(av.SC_VOP) + 8], tb)[0] == 0 for c in ch]
    for i in empty:  # an encoder's dropped frames: chunks of no bytes
        ch[i] = b""
    orig = tmp / "o.avi"
    if odml:
        make_odml(orig, ch, keys, odml, w=W, h=H)
    else:
        make_avi(tmp / "x.avi" if dx50 else orig, ch, keys, w=W, h=H)
    if dx50:
        _dx50_like(tmp / "x.avi", orig)
    why = av.blockers(str(orig))
    subprocess.run(_src(2 if tight else None) + ["-c:v", "ffv1", str(tmp / "r.mkv")], check=True)
    m = av.AviLayout(str(orig))
    try:
        sy = m.sync
        lo, hi = m.offs[sy[1]], m.offs[sy[-1]]
        sp = av.keep_spans(str(orig), lo, hi)
        data, runs, at, fo, kept_bytes = orig.read_bytes(), [], lo, 0, b""
        for o, n in sp + [(hi, 0)]:  # what KeepTap writes: every byte outside the VOP bodies, as runs
            if o > at:
                runs.append((at, o - at, fo))
                kept_bytes += data[at:o]
                fo += o - at
            at = o + n
        (tmp / "k").write_bytes(kept_bytes)
        kept = subkeep.Kept(str(tmp / "k"), lo, hi, runs)
        ivs = [dict(pos=m.offs[a], end_pos=m.offs[z], t=m.cts[a], end_t=m.cts[z], s=a, e=z) for a, z in zip(sy[1:-1], sy[2:])]
        first = av.parse_vol(m._read(m.offs[0], m.sizes[0]))
        enc = ["flags=+bitexact", "vtag=XVID"] + av.ENC_RD + [a for a in args if a.startswith("mpeg_quant")]
        S = SimpleNamespace(kept=kept, orig=m, ivs=ivs, work=str(tmp), repl=str(tmp / "r.mkv"), enc_args=enc, struct={}, qp_seed={},
                            lock=threading.Lock(), clk=0.0, bdelay=av._bdelay(str(orig), m, 0.0, 1.0), voff=0.0, fr_r=25.0, v=dict(fps=Fraction(25), w=W, h=H, pix_fmt="yuv420p"))
        assert first["quant_type"] == (1 if "mpeg_quant=1" in args else 0)
        out, reps = bytearray(data), []
        for g in range(len(ivs)):
            pay, rep = av._encode_gop(S, g)
            reps.append(rep)
            for k, d in zip(range(ivs[g]["s"], ivs[g]["e"]), pay):
                out[m.offs[k]:m.offs[k] + len(d)] = d
    finally:
        m.f.close()
    reb = tmp / "rebuilt.avi"
    reb.write_bytes(bytes(out))
    def dec(f):
        r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(f), "-f", "null", "-"], capture_output=True, text=True).stderr
        return Counter(re.sub(r" @ 0x[0-9a-f]+", "", x) for x in r.splitlines() if x.strip())

    base = dec(orig)
    assert not base or dx50  # a DX50 decode guesses low_delay on until its first B-VOP
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(orig), "-i", str(reb), "-filter_complex",
                    "[0:v:0][1:v:0]psnr=stats_file=" + str(tmp / "psnr.log"), "-f", "null", "-"], capture_output=True, check=True)
    v = [100.0 if x == "inf" else float(x) for x in re.findall(r"psnr_avg:(\S+)", (tmp / "psnr.log").read_text())]
    assert len(v) == len(ch) - len(empty) or packed
    return list((dec(reb) - base).elements()), min(v), why, reps


@pytest.mark.parametrize("name,bf,packed,args,why", [
    ("no_b", 0, False, [], None),
    ("xvid_b_1vop", 2, False, [], None),
    ("xvid_packed", 2, True, [], None),
    ("xvid_mpegq", 2, False, ["mpeg_quant=1"], None),
])
def test_rebuilt_gops_decode_clean(tmp_path, monkeypatch, vopenc_dir, name, bf, packed, args, why):
    """B VOPs are padded in front: libavcodec cannot decode a B VOP followed by a user-data unit in its chunk.
    B-VOPs, packed or not, and MPEG quantization are rebuilt, not refused (real-file lab 14c, 12-18)."""
    monkeypatch.setenv("PATH", vopenc_dir + os.pathsep + os.environ["PATH"])
    errs, low, got, reps = _rebuild(tmp_path, bf, packed, args)
    assert errs == [] and low >= 20
    assert got == why
    assert not any(r["frozen"] or r["lam"] for r in reps)
    # real-file lab 5 (12-18): with B-VOPs ffmpeg stamps frames a frame late; the decode fed the encoder the frame before
    m = av.AviLayout(str(tmp_path / "o.avi"))
    try:
        assert av._bdelay(str(tmp_path / "o.avi"), m, 0.0, 1.0) == pytest.approx(0.04 if bf else 0.0)
    finally:
        m.f.close()


def test_b_less_gops_keep_the_decoders_delay(tmp_path, monkeypatch, vopenc_dir):
    """real-file lab 14b (12-18, DX50): GOPs without a B-VOP (keyframe runs, P-only GOPs) in a stream with them were
    encoded low_delay; ffmpeg then shows the frames from there to the next B-VOP a slot early"""
    monkeypatch.setenv("PATH", vopenc_dir + os.pathsep + os.environ["PATH"])

    def gop(n):
        return "".join("I" if i == 0 else "P" if i % 2 == 0 or i == n - 1 else "B" for i in range(n))
    errs, low, _why, _reps = _rebuild(tmp_path, 1, True, types=list(gop(25) + "IIIII" + "I" + "P" * 19 + gop(25) * 2), dx50=True)

    def types(f):
        return [x["pict_type"] for x in av.sx.ffprobe_json(str(tmp_path / f), "-show_entries", "frame=pict_type")["frames"]]
    assert types("rebuilt.avi") == types("o.avi")
    assert errs == [] and low >= 20
    m = av.AviLayout(str(tmp_path / "o.avi"))
    try:  # read off the keyframe run at 1 s: each but the last is stamped on the next one's time
        assert av._bdelay(str(tmp_path / "o.avi"), m, 0.0, 1.0) == pytest.approx(0.04)
    finally:
        m.f.close()


def test_tight_b_slots_fit_and_a_b_vop_never_freezes_its_gop(tmp_path, monkeypatch, vopenc_dir):
    """A packed chunk's B VOP takes the bytes its anchor leaves; one alone, at quantizer 31, gets the lambda. The
    original's still stretch has slots no moving picture fits: only it freezes, not the rest of the GOP."""
    monkeypatch.setenv("PATH", vopenc_dir + os.pathsep + os.environ["PATH"])
    lam = {}
    for packed in (False, True):
        d = tmp_path / str(packed)
        d.mkdir()
        errs, _low, _why, reps = _rebuild(d, 2, packed, tight=True)
        assert errs == [] and sum(r["frozen"] for r in reps) <= STILL[1] - STILL[0] - 1
        lam[packed] = sum(r["lam"] for r in reps)
    assert lam[True] < lam[False]


def test_vopenc_multiplies_one_frames_lambda(tmp_path, monkeypatch, vopenc_dir):
    """the 4th ctl column shrinks a B VOP at quantizer 31 and leaves the P VOPs coded after it alone (libavcodec
    would search their motion with the B VOP's lambda); refused off quantizer 31 and above 8"""
    monkeypatch.setenv("PATH", vopenc_dir + os.pathsep + os.environ["PATH"])
    y4m = subprocess.run(_src(1) + ["-frames:v", "25", "-pix_fmt", "yuv420p", "-f", "yuv4mpegpipe", "-"], capture_output=True, check=True).stdout

    def enc(k, q=31):
        (tmp_path / "c.ctl").write_text("".join(
            "%d %s\n" % (i, "I 4" if i == 0 else "P 8" if i % 2 == 0 else "B %d %g" % (q, k)) for i in range(25)))
        r = subprocess.run(["vopenc", str(tmp_path / "c.ctl"), str(tmp_path / "c.pk"), "bf=1", "tb=25/1", "flags=+bitexact"] + av.ENC_RD,
                           input=y4m, capture_output=True)
        return r.returncode or {t: sum(len(b) for x, _i, b in av._read_packets(str(tmp_path / "c.pk")) if x == t) for t in "PB"}

    one, top = enc(1), enc(8)
    assert top["B"] < 0.5 * one["B"] and abs(top["P"] - one["P"]) < 0.03 * one["P"]
    assert enc(9) == 1 and enc(2, q=30) == 1


def test_a_soft_keyframe_keeps_its_size_and_shapes_and_loses_detail():
    import io
    w, h = 8, 4
    luma = bytes((255 if (x + y) % 2 else 0) for y in range(h) for x in range(w))  # finest detail there is
    pic = luma + bytes([100]) * (w // 2 * h // 2) + bytes([150]) * (w // 2 * h // 2)
    b = av.m4._blur(pic, w, h)
    assert len(b) == len(pic)
    assert max(b[:w * h]) - min(b[:w * h]) < 100  # the checkerboard is near flat grey now
    assert set(b[w * h:w * h + 8]) == {100} and set(b[-8:]) == {150}  # flat planes stay flat
    hdr = b"YUV4MPEG2 W%d H%d F25:1 C420jpeg\n" % (w, h)
    for soft, want in ((None, pic), ({0: 1}, b), ({0: 2}, av.m4._blur(b, w, h))):
        out = io.BytesIO()
        av.m4._relay(io.BytesIO(hdr + b"FRAME\n" + pic), out, 1, {}, set(), 1, soft=soft)
        assert out.getvalue() == hdr + b"FRAME\n" + want


def _dx50_like(src, dst):
    """src (an Xvid AVI with B-VOPs) with every VOL's vol_control_parameters taken out, as DivX 5 writes them;
    the freed bits become zero bytes before the next start code so no chunk changes size"""
    shutil.copyfile(src, dst)
    m = av.AviLayout(str(src))
    n = 0
    with open(dst, "r+b") as f:
        for o, sz in zip(m.offs, m.sizes):
            p = m._read(o, sz)
            h = re.search(b"\x00\x00\x01[\x20-\x2f]", p)
            if not h:
                continue
            nx = p.find(b"\x00\x00\x01", h.end())
            nx = len(p) if nx < 0 else nx
            s = "".join(format(x, "08b") for x in p[h.end():nx])
            i = 1 + 8 + (1 + 4 + 3 if s[9] == "1" else 1)  # random_accessible, type, is_object_layer_identifier, aspect
            i += 4 + (16 if int(s[i:i + 4], 2) == 15 else 0)
            assert s[i] == "1"  # vol_control_parameters present
            j = i + 1 + 3 + 1 + (79 if s[i + 4] == "1" else 0)  # chroma, low_delay, vbv flag (+ its 79 bits)
            core = s[:i] + "0" + s[j:]
            core = core.rstrip("1")[:-1] if core.rstrip("1").endswith("0") else core  # the old stuffing
            core += "0" + "1" * (-(len(core) + 1) % 8)
            new = bytes(int(core[k:k + 8], 2) for k in range(0, len(core), 8))
            new = new.ljust(nx - h.end(), b"\x00")
            assert len(new) == nx - h.end()
            f.seek(o + h.end())
            f.write(new)
            n += 1
    assert n


def _xvid_b(tmp, name):
    avi = tmp / (name + ".avi")
    subprocess.run(_src() + ["-t", "6", "-c:v", "libxvid", "-bf", "1", "-g", "25", "-q:v", "4", "-vtag", "XVID", str(avi)], check=True)
    return avi


def test_bdelay_of_a_stream_without_b_vops_takes_two_decodes_not_one_per_keyframe(monkeypatch):
    lay = SimpleNamespace(timescale=25, cts=list(range(2500)), sync=list(range(0, 2500, 25)), vtrack=0, tracks={0: dict(rate=25, tick=1)})
    calls = []

    def probe(_path, *args):
        a, b = (float(x) for x in args[args.index("-read_intervals") + 1].split("%"))
        calls.append(a)
        return {"frames": [{"key_frame": int(n % 25 == 0), "pict_type": "P" if n % 25 else "I", "best_effort_timestamp_time": "%.3f" % (n / 25)}
                           for n in range(round(a * 25), round(b * 25) + 1)]}
    monkeypatch.setattr(av.sx, "ffprobe_json", probe)
    assert av._bdelay("o.avi", lay, 0.0, 90.0) == 0.0
    assert calls == [89.0, 30.0]  # a keyframe a second: one round each was 60 decodes, up to a minute long


def test_bdelay_measures_after_a_b_vop_and_dx50_donors_are_refused(tmp_path):
    """DX50 streams are decoded with low_delay guessed on until the first B-VOP: a fresh decode stamps its first
    keyframe on time, a continuous one a frame late. Xvid has the one frame everywhere"""
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    xv = _xvid_b(tmp_path, "xv")
    dx = tmp_path / "dx.avi"
    _dx50_like(xv, dx)
    for f, shifts in ((xv, False), (dx, True)):
        m = av.AviLayout(str(f))
        try:
            assert av._decode_start_shifts(str(f)) is shifts
            assert av._bdelay(str(f), m, 0.0, 3.0) == pytest.approx(0.04)
            first = av.sx.ffprobe_json(str(f), "-select_streams", "v:0", "-read_intervals", "3.000%+#8",
                                       "-show_entries", "frame=key_frame,best_effort_timestamp_time")["frames"]
            at = next(float(x["best_effort_timestamp_time"]) for x in first if x.get("key_frame") == 1)
            assert at == pytest.approx(m.cts[m.sync[2]] / m.timescale + (0.0 if shifts else 0.04))  # the old reading
        finally:
            m.f.close()


def test_video_align_counts_from_each_files_start_time(tmp_path):
    """a donor whose first frame is stamped 0.2 s has frames 0.2 s later on its own clock than a plain -ss lands
    them: the offset the decodes seek by has to count from its start time (lab 14: Xvid rebuilt a frame late)"""
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    o, r = str(tmp_path / "o.mkv"), str(tmp_path / "r.mkv")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=8",
                    "-c:v", "mpeg4", "-q:v", "2", "-g", "25", o], check=True)
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", o, "-c", "copy", "-output_ts_offset", "0.2", r], check=True)
    assert float(av.sx.ffprobe_json(r, "-show_entries", "format=start_time")["format"]["start_time"]) == pytest.approx(0.2)
    voff, margin = av.sx.video_align(o, r, 6.0, 0.0)
    assert voff == pytest.approx(0.0, abs=1e-3) and margin > 0

    def first(p, ss):
        return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", "%.3f" % ss, "-i", p, "-frames:v", "1",
                               "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
    assert first(r, 5.0 + voff) == first(o, 5.0)


def _frames(f):
    return int(av.sx.ffprobe_json(str(f), "-select_streams", "v:0", "-count_frames", "-show_entries", "stream=nb_read_frames")["streams"][0]["nb_read_frames"])


def test_empty_chunks_are_kept_outside_the_stretch_and_rebuilt_empty_inside(tmp_path, monkeypatch, vopenc_dir):
    """real-file lab (12-19): dropped frames written as 0-byte chunks no longer refuse a file. They are not-coded
    frames that stay empty; every other chunk is rebuilt, the frame count and every byte outside the stretch hold"""
    monkeypatch.setenv("PATH", vopenc_dir + os.pathsep + os.environ["PATH"])
    empty = (10, 30, 31, 60, 90)  # 30, 31 and 60 lie in the rebuilt stretch (chunks 25..75), 10 and 90 outside
    errs, low, why, reps = _rebuild(tmp_path, 0, False, empty=empty)
    assert errs == [] and low >= 20 and why is None
    assert sum(r["dropped"] for r in reps) == 3
    m = av.AviLayout(str(tmp_path / "o.avi"))
    try:
        assert [i for i, n in enumerate(m.sizes) if not n] == list(empty)
        lo, hi = m.offs[m.sync[1]], m.offs[m.sync[-1]]
    finally:
        m.f.close()
    assert av.blockers(str(tmp_path / "o.avi"), lo, hi) is None
    a, b = (tmp_path / "o.avi").read_bytes(), (tmp_path / "rebuilt.avi").read_bytes()
    assert len(a) == len(b) and a[:lo] == b[:lo] and a[hi:] == b[hi:] and a[lo:hi] != b[lo:hi]
    assert _frames(tmp_path / "rebuilt.avi") == _frames(tmp_path / "o.avi") == NFR - len(empty)
    m = av.AviLayout(str(tmp_path / "rebuilt.avi"))
    try:
        assert [i for i, n in enumerate(m.sizes) if not n] == list(empty)
    finally:
        m.f.close()


def test_opendml_chunks_are_read_through_the_standard_indexes(tmp_path):
    pl = [vol() + vop(0, 0, b"\x11" * 5) if i % 25 == 0 else vop(1, i % 25, bytes([i]) * 7) for i in range(130)]
    keys = [i % 25 == 0 for i in range(len(pl))]
    one, two = tmp_path / "one.avi", tmp_path / "two.avi"
    make_avi(one, pl, keys)
    make_odml(two, pl, keys, 80)
    assert len(two.read_bytes()) > len(one.read_bytes()) and two.read_bytes().count(b"RIFF") == 2
    m = av.AviLayout(str(two))
    try:
        assert [m._read(o, n) for o, n in zip(m.offs, m.sizes)] == pl
        assert m.sync == [i for i in range(len(pl)) if keys[i]] and m.odml
        ix = m.ixstart
        assert m.moov[0] == ix < m.offs[80] and m.offs[79] < ix and [o for _t, o in m.vcues()] == [m.offs[i] for i in m.sync if i < 80]
    finally:
        m.f.close()
    assert av.blockers(str(two)) is None  # 130 frames, 6 keyframes
    assert av.blockers(str(two), m.offs[25], m.offs[75]) is None
    assert av.blockers(str(two), m.offs[25], m.offs[100]) == "the index lies inside the punched range"


@pytest.mark.parametrize("empty", [(), (30, 60)])
def test_opendml_gops_are_rebuilt_in_place(tmp_path, monkeypatch, vopenc_dir, empty):
    """real-file lab (12-19): a file over 1 GB (RIFF AVIX, indx/ix00) was refused. The stretch lies in its first RIFF, the
    indexes after it; the layout comes from them and every byte outside the stretch is the original's"""
    monkeypatch.setenv("PATH", vopenc_dir + os.pathsep + os.environ["PATH"])
    errs, low, why, _reps = _rebuild(tmp_path, 0, False, odml=80, empty=empty)
    assert errs == [] and low >= 20 and why is None
    m = av.AviLayout(str(tmp_path / "o.avi"))
    try:
        assert m.odml and len(m.offs) == NFR
        lo, hi = m.offs[m.sync[1]], m.offs[m.sync[-1]]
    finally:
        m.f.close()
    assert av.blockers(str(tmp_path / "o.avi"), lo, hi) is None
    a, b = (tmp_path / "o.avi").read_bytes(), (tmp_path / "rebuilt.avi").read_bytes()
    assert len(a) == len(b) and a[:lo] == b[:lo] and a[hi:] == b[hi:] and a[lo:hi] != b[lo:hi]
    assert _frames(tmp_path / "rebuilt.avi") == _frames(tmp_path / "o.avi") == NFR - len(empty)


def _frames(f):
    return int(av.sx.ffprobe_json(str(f), "-select_streams", "v:0", "-count_frames", "-show_entries", "stream=nb_read_frames")["streams"][0]["nb_read_frames"])


def test_a_punch_with_a_gop_the_rebuild_would_refuse_is_found_before_the_offload(tmp_path):
    pl = [vol() + vop(0, 0, b"\x11" * 5) if i % 25 == 0 else vop(2 if i == 40 else 1, i % 25, bytes([i]) * 7) for i in range(130)]
    pl[42] = b""  # an empty chunk in the GOP with a B VOP (25..49)
    keys = [i % 25 == 0 for i in range(len(pl))]
    p = tmp_path / "o.avi"
    make_avi(p, pl, keys)
    m = av.AviLayout(str(p))
    m.f.close()
    assert av.blockers(str(p)) is None  # rebuild_blockers' look: the layout and the first keyframe
    assert "B VOPs" in av.blockers(str(p), m.offs[25], m.offs[75])  # the offload's: every GOP of its punch
    assert av.blockers(str(p), m.offs[50], m.offs[100]) is None


def test_an_opendml_file_is_cut_inside_its_first_riff_however_short(tmp_path):
    from tiering.offload import ops
    pl = [vol() + vop(0, 0, b"\x11" * 5) if i % 25 == 0 else vop(1, i % 25, bytes([i]) * 7) for i in range(130)]
    keys = [i % 25 == 0 for i in range(len(pl))]
    p = tmp_path / "two.avi"
    make_odml(p, pl, keys, 80)
    size = p.stat().st_size
    m = av.AviLayout(str(p))
    m.f.close()
    head, tail = m.offs[10], size - m.offs[125]
    assert m.offs[75] - m.offs[25] < (size - tail - head) // 2  # less than half the middle
    assert ops.seam_cut(str(p), size, head, tail) == (m.offs[25], m.offs[75])
    assert av.blockers(str(p), m.offs[25], m.offs[75]) is None
