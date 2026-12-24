"""MPEG-2 video (V_MPEG2, as MakeMKV writes DVD remuxes) in a rebuilt stretch: header reads, the cadence of the
original's per-picture flags, and the byte patches that make Quick Sync's frame pictures the original's kind.

A block is one frame: [sequence header + extension] [GOP header] picture header, picture coding extension,
slices. The encoder (mpeg2_qsv, P pictures only) writes progressive frame pictures; the original may be a soft
telecine (stored 23.976 frames shown at 29.97 by repeat_first_field), or interlaced. Quick Sync cannot write either,
so the stretch is patched: progressive_sequence, aspect and profile/level in every sequence header, and
top_field_first / repeat_first_field / progressive_frame in every picture, taken from the original's own pictures
around the gap. All of them are fixed-size bit fields: no byte moves."""
from . import stitch as sx

SEQ, EXT, GOP, PIC, USER = 0xB3, 0xB5, 0xB8, 0x00, 0xB2
I_PIC, B_PIC = 1, 3
INTERLACED = False  # shortcut: truly interlaced originals refuse until a lab proves patched frame pictures play (lab 2790+)
PROVEN = False  # shortcut: no MPEG-2 encoder opens on Arrow Lake (mpeg2_qsv: "unsupported (-3)", mpeg2_vaapi: not implemented; lab 2748), so the rebuild is untested end to end; set True on a GPU that encodes it and has passed the lab
MAX_PERIOD = 8  # a cadence repeats within this many pictures (3:2 pulldown: 4)
HIST_N = 32  # pictures before the gap the cadence is read from


def _codes(d: bytes):
    i = d.find(b"\x00\x00\x01")
    while 0 <= i < len(d) - 3:
        yield i, d[i + 3]
        i = d.find(b"\x00\x00\x01", i + 3)


def _bits(d: bytes, at: int, n: int) -> int:
    lo = at & 7
    nb = (lo + n + 7) >> 3
    return (int.from_bytes(d[at >> 3:(at >> 3) + nb], "big") >> (nb * 8 - lo - n)) & ((1 << n) - 1)


def _put(d: bytearray, at: int, n: int, v: int) -> None:
    lo = at & 7
    nb = (lo + n + 7) >> 3
    sh = nb * 8 - lo - n
    old = int.from_bytes(d[at >> 3:(at >> 3) + nb], "big")
    d[at >> 3:(at >> 3) + nb] = ((old & ~(((1 << n) - 1) << sh)) | (v << sh)).to_bytes(nb, "big")


def seq_at(d: bytes, p: int) -> dict:
    """fields of the sequence header at p (its start code) and the extension that follows it; {} when cut short"""
    b = (p + 4) * 8
    if len(d) < p + 12:
        return {}
    f = {"p": p, "w": _bits(d, b, 12), "h": _bits(d, b + 12, 12), "aspect": _bits(d, b + 24, 4), "frc": _bits(d, b + 28, 4)}
    at, mats = b + 62, []
    for _ in range(2):  # load_intra_quantiser_matrix, load_non_intra_quantiser_matrix: 64 bytes each when set
        if _bits(d, at, 1):
            mats.append(bytes(_bits(d, at + 1 + 8 * i, 8) for i in range(64)))
            at += 513
        else:
            mats.append(None)
            at += 1
    f["mats"] = tuple(mats)
    for q, c in _codes(d[p + 4:]):
        if c == EXT and len(d) >= p + 4 + q + 10 and d[p + 4 + q + 4] >> 4 == 1:
            e = (p + 4 + q + 4) * 8
            f.update(ext=(e - 0) // 8, pl=_bits(d, e + 4, 8), prog=_bits(d, e + 12, 1), chroma=_bits(d, e + 13, 2),
                     frn=_bits(d, e + 41, 2), frd=_bits(d, e + 43, 5))
            f["w"] |= _bits(d, e + 15, 2) << 12
            f["h"] |= _bits(d, e + 17, 2) << 12
            break
        if c not in (EXT, USER):
            break
    return f


def seq_header(d: bytes) -> dict:
    return next((seq_at(d, p) for p, c in _codes(d) if c == SEQ), {})


def pictures(d: bytes) -> list:
    """[{"type", "ext" (byte offset of the picture coding extension or None), "tff", "rff", "pf", "struct"}] in a block"""
    out = []
    for p, c in _codes(d):
        if c == PIC and len(d) > p + 5:
            out.append({"type": (d[p + 5] >> 3) & 7, "ext": None})
        elif c == EXT and out and out[-1]["ext"] is None and len(d) > p + 8 and d[p + 4] >> 4 == 8:
            e = p + 4
            out[-1].update(ext=e, struct=d[e + 2] & 3, tff=d[e + 3] >> 7, rff=(d[e + 3] >> 1) & 1, pf=d[e + 4] >> 7)
    return out


def flags(d: bytes):
    """(top_field_first, repeat_first_field, progressive_frame) of a block's first picture, None when it has no extension"""
    p = next(iter(pictures(d)), None)
    return (p["tff"], p["rff"], p["pf"]) if p and p["ext"] is not None else None


def gop_closed(d: bytes):
    """True when the block's GOP header says closed_gop or broken_link (its leading B pictures need no earlier picture or
    are not shown); None with no GOP header"""
    g = next((p for p, c in _codes(d) if c == GOP), None)
    if g is None or len(d) < g + 8:
        return None
    return bool(_bits(d, (g + 4) * 8 + 25, 2))


def junction(after):
    """(dropped, kept, patch, why) of the end of a stretch (stitch.junction_at_b): after = [(time, block)] of the cue
    cluster at B in decode order. It starts at an I picture. Leading B pictures (shown before the I) of a closed GOP
    only refer to it and stay; those of an open GOP refer to the picture before it, which the rebuilt stretch
    replaces: they are voided and their slots come from the rebuilt pictures"""
    t0, d0 = after[0]
    pics = pictures(d0)
    if not pics or pics[0]["type"] != I_PIC:
        return [], [], [], "the picture at the end of the gap is not an I picture"
    lead = [(t, d) for t, d in after[1:] if t < t0]
    if any((pictures(d) or [{"type": 0}])[0]["type"] != B_PIC for _t, d in lead):
        return [], [], [], "a leading picture at the end of the gap is not a B picture"
    times = [t for t, _d in lead]
    return ([], times, [], None) if gop_closed(d0) else (times, [], [], None)


def cadence(hist, nxt, n):
    """[(tff, rff, pf)] for the n rebuilt pictures: the cycle of hist (flags of the pictures shown just before the
    gap, in display order) carried on, proved against nxt (those shown right after it). OrigRefuse when the original
    shows no cycle, or the cycle does not meet the pictures after the gap (a cadence change inside it cannot be seen)"""
    hist = hist[-HIST_N:]
    if None in hist or None in nxt:
        raise sx.OrigRefuse("MPEG-2 pictures without a picture coding extension")
    if len(hist) < 2:
        raise sx.OrigRefuse("too few MPEG-2 pictures before the gap to read their cadence")
    per = next((p for p in range(1, MAX_PERIOD + 1) if len(hist) >= 2 * p and all(
        hist[i] == hist[i - p] for i in range(p, len(hist)))), None)
    if per is None:
        raise sx.OrigRefuse("the MPEG-2 field flags before the gap do not repeat (no cadence to continue)")
    cyc = hist[len(hist) - per:]
    if any(x != cyc[(n + k) % per] for k, x in enumerate(nxt)):
        raise sx.JoinRefuse("the MPEG-2 field flags after the gap do not continue the cadence before it")
    return [cyc[i % per] for i in range(n)]


def stretch(orig, vcues, vtn, A, after, target, back=4):
    """{"flag_of": {slot time: flags}, "cc": bool, "bseq": bool} of the stretch [A, B): see cadence; after:
    [(time, block)] of the cluster at B in decode order, target: the stretch's slot times"""
    pos = [p for _t, p in vcues if p < A][-back:]
    hist = sorted((t, d) for _p, _e, _ts, bl in (orig.clusters(pos[0], A, strict=False) if pos else ())
                  for tr, t, _k, d, _du in bl if tr == vtn and t < target[0])
    nxt = sorted((t, d) for t, d in after if t > target[-1])
    fl = cadence([flags(d) for _t, d in hist], [flags(d) for _t, d in nxt[:12]], len(target))
    if not INTERLACED and any(x is not None and not x[2] for x in fl + [flags(d) for _t, d in hist]):  # None: older than cadence read
        raise sx.OrigRefuse("interlaced MPEG-2 (frames with progressive_frame 0): patched frame pictures are not proved to play")
    return {"flag_of": dict(zip(target, fl)), "bseq": bool(after) and bool(seq_header(after[0][1])),
            "cc": any(b"\x00\x00\x01\xb2GA94" in d for _t, d in hist)}


def fix(pk, slots, o, st):
    """[(slot time, key, block)] of the encoder's blocks pk = [(pts, key, block)] in decode order (P pictures only: the
    order is the display order) moved to slots (stitch.retime) with the original's sequence fields o (seq_header of its
    CodecPrivate) and st's flags patched in. ToolError / Refuse when the encoder's picture is not the original's"""
    new_t = sx.retime([round(x[0] * 1e6) for x in pk], slots)
    out = []
    for (_ts, key, data), t in zip(pk, new_t):
        d = bytearray(data)
        for p, c in list(_codes(bytes(d))):
            if c != SEQ:
                continue
            f = seq_at(bytes(d), p)
            if not f or "ext" not in f:
                raise sx.ToolError("the encoder's MPEG-2 sequence header has no extension")
            if (f["w"], f["h"], f["frc"], f["frn"], f["frd"], f["chroma"]) != (o["w"], o["h"], o["frc"], o["frn"], o["frd"], o["chroma"]):
                raise sx.Refuse("the encoder's MPEG-2 sequence is not the original's (size, frame rate or chroma)")
            if (f["pl"] >> 4) & 7 != (o["pl"] >> 4) & 7:
                raise sx.Refuse("the encoder's MPEG-2 profile is not the original's")
            if f["mats"] != o["mats"] and not st["bseq"]:
                raise sx.OrigRefuse("the encoder's quantiser matrices are not the original's and the picture at the end of the gap "
                                    "has no sequence header of its own to restore them")
            e = f["ext"] * 8
            b = (p + 4) * 8
            _put(d, b + 24, 4, o["aspect"])
            _put(d, e + 4, 8, o["pl"])
            _put(d, e + 12, 1, o["prog"])
        if key and not seq_header(bytes(d)):
            raise sx.ToolError("an encoder keyframe without a sequence header")
        tff, rff, pf = st["flag_of"][t]
        for pic in pictures(bytes(d)):
            if pic["ext"] is None or pic["struct"] != 3:
                raise sx.ToolError("the encoder wrote a picture that is not a frame picture")
            e = pic["ext"] * 8
            _put(d, e + 24, 1, tff)
            _put(d, e + 30, 1, rff)
            _put(d, e + 32, 1, pf)
        out.append((t, key, bytes(d)))
    return out


def blockers(vt):
    """why a lost stretch of this V_MPEG2 track cannot be rebuilt, from its CodecPrivate, or None"""
    if not PROVEN:
        return "MPEG-2 rebuild is not proved: this GPU has no MPEG-2 encoder (Quick Sync and VA-API refuse to open one) and CPU encodes are off"
    f = seq_header(vt.get("private") or b"")
    if "ext" not in f:
        return "MPEG-2 CodecPrivate has no sequence header and extension"
    if f["chroma"] != 1:
        return "MPEG-2 chroma format %d: Quick Sync encodes 4:2:0 only" % f["chroma"]
    if (f["pl"] >> 4) & 7 not in (4, 5):
        return "MPEG-2 profile %d: only Main and Simple are rebuilt" % ((f["pl"] >> 4) & 7)
    if not f["prog"] and -(-f["h"] // 16) != 2 * -(-f["h"] // 32):  # an interlaced sequence's rows come in pairs
        return "MPEG-2 interlaced sequence of height %d" % f["h"]
    return None
