"""A lost stretch filled with another release's own pictures, without an encode (TIERING_COPY_PICTURES=1; off by default).

stitch copies pictures when the other release is the same encode. This is the other case: another encode of the same film,
of the same picture format. Its pictures are taken as they are, under parameter set ids of their own, into the original's
bytes. The film's clock is fixed, so they can begin and end only where BOTH files have a jump point at the same moment
(lab 5105 joined each file at its own nearest one and showed up to 6 s of film twice). The pictures themselves must show
the same offset before the stretch and behind it, and every moment of it gets exactly one picture, before a byte is
written; whatever does not fit is encoded as without this."""
from __future__ import annotations

import bisect
import os
import statistics

from . import stitch as sx

ENC = "copied pictures"  # the rebuild record's "encoder" for such a stretch
AVC, HEVC = "V_MPEG4/ISO/AVC", "V_MPEGH/ISO/HEVC"
MOVE_S = 30.0  # the stretch's ends move outwards to a common jump point at most this far
LOOK_S = 600.0  # jump points this far around the stretch must bear out, to the frame, the offset measured on sound and picture
EARLY_S = 5.0  # a picture is stored at most this long before its own cue interval
MAX_BYTES = 1 << 30  # shortcut: the pictures of a stretch are held in memory; a bigger stretch is encoded
WAIT_BYTES = 16 << 20  # no more than this is still read for one who comes to wait in the stretch meanwhile; for one who waits before, no try is made


class MoveEnds(Exception):
    """The stretch [A, B) cannot take the other release's pictures, but one that ends at these jump points can."""

    def __init__(self, A, B):
        super().__init__("both files have a jump point at %d and at %d" % (A, B))
        self.A, self.B = A, B


class NotCopied(Exception):
    """The pictures were chosen and then did not fit: the stretch is planned again, for an encode."""


def on() -> bool:
    return os.environ.get("TIERING_COPY_PICTURES", "0") == "1"


def _level(codec, nals):
    """(tier, level) the SPS asks a player for"""
    for x in nals:
        if codec == HEVC and sx.nal_type(codec, x) == 33:
            f = sx.hevc_sps_fields(x)
            return f["tier"], f["level_idc"]
        if codec == AVC and sx.nal_type(codec, x) == 7:
            return 0, x[3]
    raise sx.Refuse("no SPS in its header")


def blocker(vt, rt, ovs, rv, hdr, donor_hdr):
    """Why pictures of the track rt (ffprobe stream rv) cannot stand in the track vt (ovs, hdr_meta hdr), or None.
    donor_hdr() -> hdr_meta of the other file, asked last: it decodes a frame."""
    codec = vt["codec"]
    if codec not in (AVC, HEVC) or rt["codec"] != codec:
        return "another codec"
    if rt.get("enc"):
        return "its track is stored with a content encoding"
    if (rt["w"], rt["h"]) != (vt["w"], vt["h"]):
        return "another picture size"
    for k in ("pix_fmt", "color_transfer", "color_primaries", "color_space", "color_range", "field_order", "sample_aspect_ratio"):
        if rv.get(k) != ovs.get(k):
            return "another %s" % k
    if sx._cropping(rv) != sx._cropping(ovs):
        return "another picture area"
    ours, its = sx.parse_cp(codec, vt["private"])["nals"], sx.parse_cp(codec, rt["private"])["nals"]
    if codec == AVC and not all(sx.h264_sps_info(next(x for x in n if sx.nal_type(codec, x) == 7)).get("frame_mbs_only") for n in (ours, its)):
        return "coded interlaced"
    (tier, lv), (tier2, lv2) = _level(codec, ours), _level(codec, its)
    if tier2 > tier or lv2 > max(lv, 41 if codec == AVC else 153 if vt["w"] > 1920 else 123):  # what every player of that size takes
        return "a higher level than players of ours may take"
    if tuple(vt.get("dv") or ()) != tuple(rt.get("dv") or ()):
        return "another kind of Dolby Vision"
    if codec == HEVC:
        d = donor_hdr()
        for k, name in (("dv", "Dolby Vision"), ("hdr10plus", "HDR10+")):
            if bool(d[k]) != bool(hdr[k]):
                return "only one of the two has %s data" % name
    return None


def opening(m, pos, tick):
    """(class of the picture at the jump point `tick` in the cluster at pos, whether a picture shown before it is stored
    behind it: such a one is lost at a joint here)"""
    vt, near = m.tracks[m.vtrack], sx.NS * 0.002 / m.scale
    n, cls = sx.parse_cp(vt["codec"], vt["private"])["nal_len"], None
    for _p, _e, _ts, bl in m.clusters(pos, m.end, strict=False):
        for tr, t, _k, d, _du in bl:
            if tr != m.vtrack or cls is None and abs(t - tick) > near:
                continue
            if cls is not None:
                return cls, t < tick
            cls = sx.nal_class(vt["codec"], sx.first_picture_nal(vt["codec"], d, n))
    return cls, False


def looks(po, pr, cA, cB, tail, off, big=False):
    """([how much later the other file's pictures run, before the stretch], [behind it]) at the places where the pictures
    tell it beyond doubt: a still scene looks the same at any offset. tail: seconds of ours behind the stretch. Before it
    stitch's own look (video_align) is one more place."""
    def one(end):
        try:
            v, margin = sx.video_align(po, pr, end, off, big=big)
        except Exception:  # noqa: BLE001  # what cannot be read tells nothing
            return None
        return v if clear(v, margin, off) else None
    ends = [sx.clear_end(cA) - 10.0, *(cB + x for x in (3.5, 13.5) if x <= tail)]
    got = sx.side_by_side(*(lambda e=e: one(e) if e >= 3.0 else None for e in ends))
    return [v for v in got[:1] if v is not None], [v for v in got[1:] if v is not None]


def clear(v, margin, off):
    return v is not None and margin >= sx.PIC_MARGIN and abs(v - off) <= 0.25


def common(ours, theirs, later, period):
    """([(our jump point, its)] at the same moment, how much later the other file runs, to the frame). ours, theirs:
    [(seconds, position, ticks)]; later: the offset measured on the pictures, right to half a frame"""
    ts = [x[0] for x in theirs]

    def pairs(d, tol):
        out = []
        for c in ours:
            k = bisect.bisect_left(ts, c[0] + d - tol)
            if k < len(ts) and ts[k] <= c[0] + d + tol:
                out.append((c, theirs[k]))
        return out
    got = pairs(later, 0.6 * period)
    d = statistics.median(y[0] - x[0] for x, y in got) if got else later
    got = pairs(d, 0.45 * period)
    if len(got) < 3 or any(2 * len(pairs(d + k * period, 0.45 * period)) > len(got) for k in range(-12, 13) if k):
        raise sx.Refuse("too few jump points at the same moment to be sure of the offset (%d)" % len(got))
    return got, d


def ends(orig, rm, both, A, B, start_ours, end_ours, may_move):
    """((our, its) jump point the pictures start at, the one they end at) for the stretch [A, B), or Refuse. MoveEnds
    when only a longer stretch has them: may_move = (lowest, highest byte) it may reach, None where a reader may
    hold bytes beside the stretch. start_ours: no picture shown before A is lost behind it; end_ours: ours can go on at B.
    At the start the other file's leading pictures are dropped (ours before it show those moments); at the end it must have none."""
    avc = orig.tracks[orig.vtrack]["codec"] == AVC
    fits = lambda m, x: opening(m, x[1], x[2])[0] in (("IDR",) if avc else ("IDR", "CRA", "BLA"))  # noqa: E731
    at = {x[1]: (x, y) for x, y in both}
    first = at.get(A) if start_ours and A in at and fits(rm, at[A][1]) else None
    last = at.get(B) if end_ours and B in at and not opening(rm, at[B][1][1], at[B][1][2])[1] else None
    if first and last:
        return first, last
    if not may_move:
        raise sx.Refuse("no jump point of both files at the %s" % ("end" if first else "start"))
    ta, tb = next(c for c in cues(orig) if c[1] == A)[0], next(c for c in cues(orig) if c[1] == B)[0]
    for x, y in reversed(both):  # the nearest first
        if first or ta - x[0] > MOVE_S or x[1] < may_move[0]:
            break
        if x[1] < A and not opening(orig, x[1], x[2])[1] and fits(rm, y):
            first = x, y
    for x, y in both:
        if last or x[0] - tb > MOVE_S or x[1] > may_move[1]:
            break
        if x[1] > B and not opening(rm, y[1], y[2])[1] and not sx.join_why(orig, x[1]):
            last = x, y
    if not first or not last:
        raise sx.Refuse("no jump point of both files within %d s of the %s" % (MOVE_S, "end" if first else "start"))
    raise MoveEnds(first[0][1], last[0][1])


def cues(m):
    return [(t * m.scale / sx.NS, p, t) for t, p in m.vcues()]


def too_far(left, waits):
    """why `left` more bytes of the other file are not read before the first piece, or None. waits(): a viewer waits in the stretch now"""
    if left > (WAIT_BYTES if waits and waits() else MAX_BYTES):
        return "%d MB of it would be read before the first piece" % (left >> 20)


def span(m, lo, hi):
    """bytes between its jump points from lo to hi seconds, by its index"""
    at = [p for t, p, _k in cues(m) if lo <= t <= hi]
    return at[-1] - at[0] if at else 0


def read(m, first, last, waits=None):
    """[(ticks, is a jump point, data)] of m's pictures from the jump point `first` up to `last`, in decode order"""
    out, near = [], sx.NS * 0.002 / m.scale
    for p, _e, _ts, bl in m.clusters(first[1], m.end, strict=False):
        if p > last[1]:
            break
        if why := too_far(last[1] - p, waits):
            raise sx.Refuse(why)
        for tr, t, k, d, _du in bl:
            if tr != m.vtrack or not out and abs(t - first[2]) > near:
                continue
            if out and abs(t - last[2]) <= near:
                return out
            out.append((t, k, d))
    raise sx.Refuse("its index names a jump point it does not have")


def pictures(rm, pk, later, orig_scale, slots, period, pv, hdr):
    """[(slot, is a jump point, data)] in decode order: the other file's pictures pk as ours show them. Each of `slots` (our
    ticks) gets exactly one, or Refuse. Their parameter sets get ids no set of ours (pv) has, and stand behind ours at every
    jump point, as an encoded stretch's do; an HDR10 file's own mastering display and light level replace theirs."""
    vt = rm.tracks[rm.vtrack]
    codec, cp, n = vt["codec"], sx.parse_cp(vt["codec"], vt["private"]), pv["nal_len"]
    drop = 0  # leading pictures at the start: our own pictures before the stretch show those moments
    while drop + 1 < len(pk) and pk[drop + 1][0] < pk[0][0]:
        drop += 1
        if codec != HEVC or sx.first_picture_nal(codec, pk[drop][2], cp["nal_len"]) not in (8, 9):
            raise sx.Refuse("a picture shown before its first jump point that no player skips")
    pk = pk[:1] + pk[drop + 1:]
    t = [x[0] * rm.scale / sx.NS - later for x in pk]
    if len(t) != len(slots) or len(set(t)) != len(t):
        raise sx.Refuse("%d pictures for %d moments" % (len(set(t)), len(slots)))
    if max(abs(x - s * orig_scale / sx.NS) for x, s in zip(sorted(t), slots)) > 0.45 * period:
        raise sx.Refuse("its pictures are not shown at the moments of ours")
    sets = [sx.drop_hrd(codec, x) for x in cp["nals"]]
    ids = sx.pick_ps_ids(codec, pv["nals"])
    pre = sx.length_prefixed(pv["nals"], n) + sx.set_ids(codec, sx.length_prefixed(sets, n), n, ids)
    light = sx.static_sei(hdr) if codec == HEVC and (hdr["master"] or hdr["cll"]) else None
    aud = 35 if codec == HEVC else 9  # an access unit delimiter would stand behind the sets
    out = []
    for slot, (_t, key, data) in zip(sx.retime(t, slots), pk):
        data = sx.own_nals(codec, sx.convert_nal_length(data, cp["nal_len"], n), n, sets)
        data = sx.set_ids(codec, sx.length_prefixed([x for x in sx.split_nals(data, n) if x and sx.nal_type(codec, x) != aud], n), n, ids)
        if not out:  # a CRA: a player that decoded ours before it starts afresh here
            b = bytearray(data)
            for at, new in sx.bla_patches(data, n):
                b[at] = new
            key, data = True, bytes(b)
        if key:
            data = pre + (sx.add_meta(data, n, [light]) if light else data)
        out.append((slot, key, data))
    return out


def spread(ivs, vtn, pics, other, scale):
    """[the pictures stored in each cue interval], or None when they do not fit: each where its moment is, or up to EARLY_S
    earlier where that interval is full. other(i): the bytes interval i needs besides them"""
    ms = scale / 1e6
    out, i = [[] for _ in ivs], 0
    for p in pics:
        while i + 1 < len(ivs) and p[0] >= ivs[i + 1]["t"]:
            i += 1
        out[i].append(p)
    size = lambda p: 5 + len(sx.enc_size(vtn)) + len(sx.enc_size(len(p[2]) + 8)) + len(p[2])  # noqa: E731  # its SimpleBlock
    for i in range(len(ivs) - 1, -1, -1):
        over, k = sum(map(size, out[i])) + other(i) - (ivs[i]["end_pos"] - ivs[i]["pos"]), 0
        while over > 0:
            if not i or k == len(out[i]):
                return None
            p = out[i][k]
            if (p[0] - ivs[i - 1]["end_t"]) * ms > EARLY_S * 1000 or (p[0] - ivs[i - 1]["t"]) * ms > 32000:  # a block's time is 16 bits
                return None
            over, k = over - size(p), k + 1
        if k:
            out[i - 1] += out[i][:k]
            del out[i][:k]
    return out


def offset(before, behind, period):
    """how much later the other file runs, when the pictures on both sides of the stretch show the same: one picture more or
    less inside it, or another cut, shifts those behind it"""
    if not before or not behind:
        raise sx.Refuse("the pictures %s the stretch do not show the offset beyond doubt" % ("behind" if before else "before"))
    if max(before + behind) - min(before + behind) > 0.5 * period:
        raise sx.Refuse("its pictures run %.0f ms later before the stretch and %.0f ms behind it" % (1000 * before[0], 1000 * behind[0]))
    return statistics.median(before + behind)


def room(rm, at, pk, later, ivs, vtn, target, other, scale):
    """Refuse when the index already says that its pictures do not fit. at: its jump points of the stretch; pk: its pictures
    between the first two, which tell how much of its bytes is sound. Each picture counts as the mean of its group."""
    rest = (at[1][1] - at[0][1] - sum(len(x[2]) for x in pk)) / (at[1][0] - at[0][0])
    guess, when = [], [s * scale / sx.NS + later + 0.01 for s in target]
    for x, y in zip(at, at[1:]):
        mine = target[bisect.bisect_left(when, x[0]):bisect.bisect_left(when, y[0])]
        guess += [(s, False, range(int(max(0, y[1] - x[1] - rest * (y[0] - x[0])) / len(mine)))) for s in mine]
    if spread(ivs, vtn, guess, other, scale) is None:
        raise sx.Refuse("its pictures take more room than ours did, by its index")


def choose(a, orig, rm, vt, pv, ovs, rv, hdr, seen, base, ivs, A, B, target, end_ours, other):
    """[(slot, is a jump point, data)]: the other file's pictures for the whole stretch [A, B), one for each of `target`.
    Refuse says why not; MoveEnds names the ends with which it would do. seen: how much later it runs, as looks() tells;
    base: what turns that into the files' own times; end_ours: ours can go on at B; other: the bytes a second the other
    tracks take (an estimate: the last word is spread's, with the sound as it is)."""
    rt, sec = rm.tracks.get(rm.vtrack), lambda t: t * orig.scale / sx.NS
    if rt is None or not orig.vcues() or not rm.vcues():
        raise sx.Refuse("no index")
    if sum(x["type"] == 1 for x in orig.tracks.values()) > 1:
        raise sx.Refuse("a further video track, which needs an encode")
    tA, tB, period, waits = sec(ivs[0]["t"]), sec(ivs[-1]["end_t"]), sx.mean_period(target, orig.scale) / sx.NS, getattr(a, "waits", None)
    if len(target) != round((tB - tA) * sx.rate_of(ovs.get("avg_frame_rate"))):
        raise sx.Refuse("%d pictures are missing, which is not what the film's clock needs" % len(target))
    later = offset(*seen, period) + base
    lo, hi = tA - LOOK_S, tB + LOOK_S
    both, later = common([x for x in cues(orig) if lo <= x[0] <= hi], [x for x in cues(rm) if lo <= x[0] - later <= hi], later, period)
    if why := blocker(vt, rt, ovs, rv, hdr, lambda: sx.hdr_meta(a.repl)):
        raise sx.Refuse(why)
    first, last = ends(orig, rm, both, A, B, target[0] >= ivs[0]["t"], end_ours, getattr(a, "may_move", None))
    beside = lambda i: int(1.05 * other * sec(ivs[i]["end_t"] - ivs[i]["t"]))  # noqa: E731
    at = [x for x in cues(rm) if first[1][0] <= x[0] <= last[1][0]]
    pk = read(rm, at[0], at[1], waits)
    room(rm, at, pk, later, ivs, orig.vtrack, target, beside, orig.scale)
    if len(at) > 2:
        pk += read(rm, at[1], last[1], waits)
    pics = pictures(rm, pk, later, orig.scale, target, period, pv, hdr)
    if spread(ivs, orig.vtrack, pics, beside, orig.scale) is None:
        raise sx.Refuse("its pictures take more room than ours did")
    return pics
