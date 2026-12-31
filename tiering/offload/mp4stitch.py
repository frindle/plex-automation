"""The live rebuild of a lost stretch of an MP4 (stitch.py does Matroska).

A viewer's player holds the original's moov: every video sample keeps its offset, its size, its decode
and display time. So the rebuild re-encodes the stretch's pictures from another release into exactly
the original's slots: the same frame order (each GOP from a sync sample to the next one is one IDR
encode whose frame types follow the original's, forced with the x264/x265 command line's qpfile, or with CPU
encodes off with qsvenc's frame list on Quick Sync), each
frame no bigger than its slot (the QP raised frame by frame until it fits) and padded to it with a
filler NAL. Everything else in the punched range (sound, subtitles, boxes) the offload kept byte for
byte beside the stub (subkeep.KeepTap); the rebuild puts it back unchanged.
"""
from __future__ import annotations

import bisect
import concurrent.futures as cf
import itertools
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
from fractions import Fraction
from types import SimpleNamespace

from . import mp4audio
from . import stitch as sx
from . import subkeep

AVC, HEVC = "V_MPEG4/ISO/AVC", "V_MPEGH/ISO/HEVC"
CODEC = {b"avc1": AVC, b"avc3": AVC, b"hvc1": HEVC, b"hev1": HEVC, b"dvh1": HEVC, b"dvhe": HEVC, b"av01": "V_AV1"}
KIND = {b"vide": 1, b"soun": 2, b"subt": 17, b"text": 17, b"sbtl": 17}
MAX_IDR_GAP_S = 30  # the live stitch moves the end of a stretch on to an IDR at most this far (livestitch.WIDEN_S)
MAX_GOP = 600  # frames; a longer GOP is one encode too long to hold
MAX_PASSES = 5  # encodes of one GOP before a frame still bigger than its slot is frozen (a plain b: all-skip)
LATE_QP = 40  # but a P or B under this QP takes bigger QP jumps first: soft frames look better than a frozen picture
SPREAD_PASS = 6  # from this encode a frame still too big freezes the rest of its GOP: a freeze can push the frames after it over
LATE_BUMP = 2  # from the fifth encode, while any frame is too big, every other frame's QP also rises this much: one frame's raise
# makes the frames that refer to it bigger, so frames once in their slots went over one after another (lab 1815: 1-26 new ones a
# pass, then 179 and 118 frames frozen); a GOP-wide raise shrinks them all together, so nothing a raise touches grows
LATE_NEAR = 0.8  # ...but only frames within 20% of their slot, never the I or an anchor frozen frames copy: lab 1836 raised the I
# five times to 16% of its slot, and frames frozen on a picture that soft no longer fit at QP 51 (B35 244 bytes, slot 129)
REFINE_PASSES = 2  # extra encodes of a GOP that fit, to spend QP on frames far under their slot (an AVC stretch at 0.074 bits/pixel scored
# SSIM 0.9843 with the seeds' cautious QPs); each is kept only if every frame still fits, so it can never fail a GOP
REFINE_LOW = 0.6  # a frame under this share of its slot is lowered
REFINE_X = 2.0  # ...while the GOP, at the runs actually side by side (JOBS at most), would still be built at this many times real time: the floor is 1.5
HARD_PASSES = 9  # then a plain b still too big is all-skip; anything else fails the GOP
ENC_DRAIN_S = 120  # an encoder still running this long after its last frame is hung, not slow: a failed encode, tried again
RUN_S = 900  # a decode or encode of one GOP (or one run's spool) still running after this is hung, not slow: the GPU takes
# seconds, a niced CPU decode of MAX_GOP pictures minutes. A failed step like any other, so the rebuild goes on instead of waiting
FILL_MIN = {AVC: 6, HEVC: 7}  # the smallest filler NAL with a 4-byte length: length, header, 0x80
PPS_ROOM = 40  # kept free in a GOP's first sample for the copies of our PPS that close its small gaps (_close_gap): 3 of them take 28 bytes
SPOOL_KEEP = 2 << 30  # bytes of one GOP's decoded pictures kept between encode passes (RAM, or the work folder's page cache)
JOBS = max(1, min(4, int(os.environ.get("TIERING_MP4_JOBS", "3"))))  # runs of GOPs encoded side by side: one Quick Sync session each
# (Plex holds up to 5 more) and one spool of up to SPOOL_KEEP each. One GOP's passes leave the engine idle while the next decodes
SEED_Q = 0.9  # the share of the last GOP's frames a first-pass QP is meant to fit (every pass costs a whole GOP's encode)
SEED_MIN = 6  # frames of one type a GOP needs for its slot sizes to say anything about the QPs they took
HEADROOM = 0.85  # a GOP that fit in one pass with no frame over this share of its slot starts the next one QP higher in size
RUN_BYTES = 512 << 20  # decoded pictures of one run (GOPs sharing one decode): JOBS runs at once hold up to JOBS x this
CHUNK_S = 30
MAX_HELD = 8  # pictures a decoder drops after the stretch (RASL after the CRA marked BLA): the last rebuilt frame is held for them
MAX_HELD_S = 0.34  # and for no longer than this
# HEVC open-GOP rebuilds: on since the fit loop stopped freezing them (labs 1815/1836/1853); TIERING_MP4_OPEN_GOP=0 turns them off
OPEN_GOP = os.environ.get("TIERING_MP4_OPEN_GOP", "1").strip() == "1"
FLOOR_BYTES = 70  # an all-skip picture at QP 51 at 1080p (a P 82-91, a b 74-76 in a slot): learnt per type from the GOPs coded, scaled by area
FLOOR_SLOTS = 3  # a frame whose room is under this many floors starts at QP 51, and goes there at once when it is over: no lower QP fits it,
# and a freeze that was never tried at 51 is a picture thrown away for nothing (lab GOP 13: 29 frozen, ranks 33-59 never tried at 51)


def _env(name, default, cast=float):
    try:
        return cast(os.environ.get(name, default))
    except ValueError:
        return cast(default)


# qsvenc's external bitrate control (one encode pass fits every frame to its slot): TIERING_QSV_EXTBRC auto (AVC 8-bit, HEVC Main 10) | on | off
EXTBRC = os.environ.get("TIERING_QSV_EXTBRC", "auto").strip().lower()
XB_FILL = _env("TIERING_QSV_FILL", 0.93)  # a frame after a BIG recode that comes in under this share of its budget is recoded lower
XB_TRELLIS = _env("TIERING_QSV_TRELLIS", 0, int)
XB_TU = _env("TIERING_QSV_TU", 4, int)  # TargetUsage, 1 best quality .. 7
QPMIN = _env("TIERING_QSV_QPMIN", 10, int)  # the lowest QP a model seeds
XB_SEED_Q = _env("TIERING_QSV_SEED_Q", 0.6)  # as SEED_Q, for ExtBRC: its recodes make a too-big first try free, a too-small one never grows
XB_START = _env("TIERING_QSV_START", 2, int)  # the first try starts this many QP under the model: only a BIG frame is recoded to its fill
XB_REFINE = _env("TIERING_QSV_REFINE", 0, int)  # 1: the old refinement passes after a fit as well (ExtBRC already steers to XB_FILL)
XB_CONT = _env("TIERING_QSV_EXTBRC_CONT", 1, int)  # the passes after the first, for frames over at 51 and their followers, run ExtBRC as well
# (qsvenc holds the decoded pictures a GOP's list still reads, at most 1 GiB: past that it exits 3, nal= too many surfaces, and the GOP takes the spool)
XB_HEVC_QPMIN = _env("TIERING_QSV_HEVC_QPMIN", 16, int)  # the lowest start QP of an HEVC ExtBRC try: a recode after a big jump at 10-14 faulted the device
XB_FAILS = 3  # ExtBRC calls that failed in a rebuild before the rest of it takes the old way


# ---------------------------------------------------------------- boxes

def _kids(b, lo, hi):
    pos = lo
    while pos + 8 <= hi:
        sz, typ = struct.unpack_from(">I4s", b, pos)
        hl = 8
        if sz == 1:
            sz, hl = struct.unpack_from(">Q", b, pos + 8)[0], 16
        elif sz == 0:
            sz = hi - pos
        if sz < hl or pos + sz > hi:
            raise ValueError("box %r runs past its parent" % typ)
        yield typ, pos + hl, pos + sz
        pos += sz


def _find(b, lo, hi, path):
    for typ, a, z in _kids(b, lo, hi):
        if typ == path[0]:
            return (a, z) if len(path) == 1 else _find(b, a, z, path[1:])
    return None


def top_boxes(f, size):
    """[(type, position, header length, size)] of the file's top-level boxes"""
    out, pos = [], 0
    while pos + 8 <= size:
        f.seek(pos)
        h = f.read(16)
        sz, typ = struct.unpack(">I4s", h[:8])
        hl = 8
        if sz == 1:
            sz, hl = struct.unpack(">Q", h[8:16])[0], 16
        elif sz == 0:
            sz = size - pos
        if sz < hl or pos + sz > size:
            raise ValueError("top-level box %r runs past the file" % typ)
        out.append((typ, pos, hl, sz))
        pos += sz
        if len(out) > 10000:
            raise ValueError("more than 10000 top-level boxes")
    return out


def _samples(b, sa, sz_):
    """(sizes, offsets, decode times, display times, sync indexes) of one stbl, in decode order"""
    g = lambda n: _find(b, sa, sz_, [n])  # noqa: E731
    s = g(b"stsz")
    if s:
        ssize, cnt = struct.unpack_from(">II", b, s[0] + 4)
        sizes = list(struct.unpack_from(">%dI" % cnt, b, s[0] + 12)) if ssize == 0 else [ssize] * cnt
    else:
        s = g(b"stz2")
        fs, cnt = b[s[0] + 7], struct.unpack_from(">I", b, s[0] + 8)[0]
        if fs == 16:
            sizes = list(struct.unpack_from(">%dH" % cnt, b, s[0] + 12))
        elif fs == 8:
            sizes = list(b[s[0] + 12:s[0] + 12 + cnt])
        else:
            sizes = [(b[s[0] + 12 + i // 2] >> (4 if i % 2 == 0 else 0)) & 15 for i in range(cnt)]
    co = g(b"stco")
    big = co is None
    if big:
        co = g(b"co64")
    nc = struct.unpack_from(">I", b, co[0] + 4)[0]
    chunks = struct.unpack_from(">%d%s" % (nc, "Q" if big else "I"), b, co[0] + 8)
    sc = g(b"stsc")
    ne = struct.unpack_from(">I", b, sc[0] + 4)[0]
    runs = [struct.unpack_from(">III", b, sc[0] + 8 + 12 * i) for i in range(ne)]
    offs, si = [], 0
    for r, (fc, spc, _d) in enumerate(runs):
        lc = runs[r + 1][0] - 1 if r + 1 < len(runs) else nc
        for c in range(fc - 1, lc):
            o = chunks[c]
            for _ in range(spc):
                if si >= cnt:
                    break
                offs.append(o)
                o += sizes[si]
                si += 1
    if len(offs) != cnt:
        raise ValueError("stsc/stco name %d samples of %d" % (len(offs), cnt))
    st = g(b"stts")
    ne = struct.unpack_from(">I", b, st[0] + 4)[0]
    dts, t = [], 0
    for i in range(ne):
        c, d = struct.unpack_from(">II", b, st[0] + 8 + 8 * i)
        for _ in range(c):
            dts.append(t)
            t += d
    dts = dts[:cnt]
    if len(dts) != cnt:
        raise ValueError("stts names %d samples of %d" % (len(dts), cnt))
    cts = list(dts)
    ct = g(b"ctts")
    if ct:
        v = b[ct[0]]
        ne = struct.unpack_from(">I", b, ct[0] + 4)[0]
        i0 = 0
        for i in range(ne):
            c, o = struct.unpack_from(">Ii" if v == 1 else ">II", b, ct[0] + 8 + 8 * i)
            if v == 0 and o >= 1 << 31:
                o -= 1 << 32  # a signed offset in a version 0 box (some muxers)
            for k in range(i0, min(i0 + c, cnt)):
                cts[k] += o
            i0 += c
    ss = g(b"stss")
    if ss:
        n = struct.unpack_from(">I", b, ss[0] + 4)[0]
        sync = sorted(x - 1 for x in struct.unpack_from(">%dI" % n, b, ss[0] + 8))
    else:
        sync = list(range(cnt))
    return sizes, offs, dts, cts, sync


class Mp4Layout:
    """An MP4's moov: the tracks, and the video track's samples in decode order (offset, size, decode and
    display ticks, sync). Times are the samples' own, before any edit list: the plan measures the one
    offset to ffmpeg's clock (clock_delta). Attributes the Matroska side has and an MP4 lacks are empty."""

    cue_refs, cues_crc, seg, first_cluster = [], None, 0, 0
    shift = 0  # ticks added to display times by vcues and clusters: a donor's ffmpeg-clock offset (see _donor_meta)

    def __init__(self, path):
        self.f, self.size = sx._open_ro(path)
        try:
            self._load()
        except Exception:
            self.f.close()
            raise

    def _read(self, pos, n):
        self.f.seek(pos)
        return self.f.read(n)

    def _load(self):
        tb = top_boxes(self.f, self.size)
        if any(x[0] in (b"moof", b"mfra") for x in tb):
            raise sx.Unsupported("fragmented mp4")
        mv = [x for x in tb if x[0] == b"moov"]
        if len(mv) != 1:
            raise sx.Unsupported("%d moov boxes" % len(mv))
        self.moov = (mv[0][1], mv[0][1] + mv[0][3])
        self.mdats = [(x[1] + x[2], x[1] + x[3]) for x in tb if x[0] == b"mdat"]
        b = self._read(mv[0][1] + mv[0][2], mv[0][3] - mv[0][2])
        if len(b) != mv[0][3] - mv[0][2]:
            raise ValueError("moov cut short")
        self.end = self.size
        self.tracks, self.vtrack, vs, self.atracks, nsound, self.araw = {}, None, None, {}, 0, None
        for typ, a, z in _kids(b, 0, len(b)):
            if typ != b"trak":
                continue
            th = _find(b, a, z, [b"tkhd"])
            tid = struct.unpack_from(">I", b, th[0] + (20 if b[th[0]] == 1 else 12))[0]
            h = _find(b, a, z, [b"mdia", b"hdlr"])
            kind = KIND.get(bytes(b[h[0] + 8:h[0] + 12]), 0)
            md = _find(b, a, z, [b"mdia", b"mdhd"])
            ts = struct.unpack_from(">I", b, md[0] + (20 if b[md[0]] == 1 else 12))[0]
            sa, sz_ = _find(b, a, z, [b"mdia", b"minf", b"stbl"])
            sd = _find(b, sa, sz_, [b"stsd"])
            ents = list(_kids(b, sd[0] + 8, sd[1]))
            four = bytes(b[ents[0][1] - 4:ents[0][1]]) if ents else b"????"
            t = dict(number=tid, type=kind, codec=CODEC.get(four, "mp4:" + four.decode("latin1")) if kind == 1
                     else "mp4:" + four.decode("latin1"), lang="und", private=b"", timescale=ts,
                     entries=len(ents), edits=self._edits(b, a, z))
            if kind == 1 and ents:
                e = ents[0]
                t["w"], t["h"] = struct.unpack_from(">HH", b, e[1] + 24)
                for k, ca, cz in _kids(b, e[1] + 78, e[2]):
                    if k in (b"avcC", b"hvcC", b"av1C"):
                        t["private"] = bytes(b[ca:cz])
                    elif k in sx.DV_BOXES:
                        t["dv"] = sx.dovi_conf(bytes(b[ca:cz]))
            self.tracks[tid] = t
            if kind == 2:
                nsound += 1
                if len(ents) == 1:
                    self._audio(b, a, z, (sa, sz_), ents[0], tid, ts, nsound - 1, md)
                    if nsound == 1 and tid not in self.atracks:
                        self._araw(b, (sa, sz_), ts)
            if kind == 1:
                if self.vtrack is not None:
                    raise sx.Unsupported("more than one video track")
                self.vtrack, vs = tid, (sa, sz_, b)
        if self.vtrack is None:
            raise sx.Unsupported("no video track")
        sa, sz_, b = vs
        self.sizes, self.offs, self.dts, self.cts, self.sync = _samples(b, sa, sz_)
        vt = self.tracks[self.vtrack]
        self.timescale = vt["timescale"]
        if not self.timescale:
            raise ValueError("a video track without a timescale")
        self.scale = sx.NS / self.timescale  # ns per tick, as MkvLayout's
        n = len(self.sizes)
        self.duration = (self.dts[-1] + (self.dts[-1] - self.dts[-2] if n > 1 else 0)) if n else 0
        self.syncset = set(self.sync)
        sx.fill_ps(self)  # before the closed-sync cut: any sync sample carries the in-band sets
        if vt["codec"] == AVC:
            self.sync = _closed_syncs(self.cts, self.sync)
        self.unitset = set(self.sync)

    def _audio(self, b, a, z, stbl, e, tid, ts, ordinal, md):
        """atracks[tid]: a sound track mp4audio can make again (its sample table, rate, layout), else nothing"""
        try:
            ch, rate = struct.unpack_from(">H", b, e[1] + 16)[0], struct.unpack_from(">I", b, e[1] + 24)[0] >> 16
            bits, ver, flags, kids = struct.unpack_from(">H", b, e[1] + 18)[0], struct.unpack_from(">H", b, e[1] + 8)[0], None, 28
            fcc = bytes(b[e[1] - 4:e[1]])
            if ver == 2 and fcc == b"lpcm":  # QuickTime sound description 2: rate (float64), channels, bits, PCM flags
                rate, (ch, _x, bits, flags), kids = int(struct.unpack_from(">d", b, e[1] + 32)[0]), struct.unpack_from(">IIII", b, e[1] + 40), 64
            elif ver == 1 and fcc in (b"twos", b"sowt", b"in24", b"in32", b"fl32", b"fl64", b".mp3"):
                kids = 44  # version 1 adds four 32-bit fields
            elif ver:
                return  # another longer header
            cfgs = {}
            for k, ca, cz in _kids(b, e[1] + kids, e[2]):
                cfgs[k] = bytes(b[ca:cz])
                if k == b"wave":  # QuickTime keeps esds and enda inside a wave box
                    cfgs.update({k2: bytes(b[c2:z2]) for k2, c2, z2 in _kids(b, ca, cz)})
            sizes, offs, dts, _cts, _sync = _samples(b, *stbl)
            heads = [(sizes[k], self._read(offs[k], 6)) for k in sorted({i * (len(offs) - 1) // 31 for i in range(32)})] if offs else []
            info = mp4audio.entry_info(fcc, cfgs, ch, rate, bits, heads, flags)
            if info is None or not ts or not info["rate"]:
                return  # no time base or sample rate: no frames to make again
            deltas = [y - x for x, y in zip(dts, dts[1:])]
            tick = max(set(deltas), key=deltas.count) if deltas else 0
            spf = mp4audio.SPF.get(info["key"]) or round(tick * info["rate"] / ts)  # pcm: whatever the sample table holds
            if not tick or round(tick * info["rate"] / ts) != spf or sum(1 for x in deltas if x != tick) > len(deltas) // 100:
                return  # a muxer that did not cut whole frames: its samples are no frames to make again
            if info["key"] == "eac3" and not info["joc"]:  # the frames say Atmos when the dec3 does not
                info["joc"] = any(mp4audio.eac3_joc(self._read(offs[k], min(sizes[k], 256)))
                                  for k in range(0, len(offs), max(1, len(offs) // 8)))
            self.atracks[tid] = dict(info, spf=spf, sizes=sizes, offs=offs, dts=dts, timescale=ts, spf_ticks=tick, ordinal=ordinal,
                                     lang=mp4audio.lang(b, md))
        except (struct.error, IndexError, ValueError, TypeError, KeyError, sx.Unsupported):
            return  # no sample table we can read: its sound stays beside the stub

    def _araw(self, b, stbl, ts):
        """araw: the first sound track's times and places when mp4audio cannot make it again; ffmpeg still plays it, and
        what the stretch holds of it is zeros in the stub, so the plan must read the original's sound clear of that"""
        try:
            _s, offs, dts, _c, _y = _samples(b, *stbl)
            deltas = [y - x for x, y in zip(dts, dts[1:])]
            if ts and offs and deltas:
                self.araw = dict(timescale=ts, dts=dts, offs=offs, spf_ticks=max(set(deltas), key=deltas.count), ordinal=0)
        except (struct.error, IndexError, ValueError, TypeError, KeyError):
            return

    def first_key(self, before=None, track=None):
        """the first sync sample, or the last one before file position `before`"""
        s = [i for i in self.sync if before is None or self.offs[i] < before]
        return self._read(self.offs[s[-1 if before else 0]], self.sizes[s[-1 if before else 0]]) if s else b""

    @staticmethod
    def _edits(b, a, z):
        e = _find(b, a, z, [b"edts", b"elst"])
        if not e:
            return []
        v = b[e[0]]
        n = struct.unpack_from(">I", b, e[0] + 4)[0]
        fmt, w = (">QqI", 20) if v == 1 else (">IiI", 12)
        return [struct.unpack_from(fmt, b, e[0] + 8 + w * i)[:2] for i in range(n)]

    def vcues(self):
        """[(display ticks, offset)] of the video's sync samples, as MkvLayout's cue clusters"""
        return [(self.cts[i] + self.shift, self.offs[i]) for i in self.sync]

    def clusters(self, lo, hi, strict=False):
        """MkvLayout's shape for sx.donor_rpus: one cluster of (track, display ticks, key, sample bytes, 0) for the samples in [lo, hi)"""
        i, j = bisect.bisect_left(self.offs, lo), bisect.bisect_left(self.offs, hi)
        yield lo, hi, 0, [(self.vtrack, self.cts[k] + self.shift, k in self.syncset, self._read(self.offs[k], self.sizes[k]), 0) for k in range(i, j)]

    def index_at(self, pos):
        """decode index of the video sample at offset pos"""
        i = bisect.bisect_left(self.offs, pos)
        if i >= len(self.offs) or self.offs[i] != pos:
            raise sx.OrigRefuse("no video sample starts at %d" % pos)
        return i

    def spans(self, lo, hi):
        """[(offset, size)] of the video samples inside [lo, hi), in file order"""
        i, j = bisect.bisect_left(self.offs, lo), bisect.bisect_left(self.offs, hi)
        return [(self.offs[k], self.sizes[k]) for k in range(i, j)]


def _closed_syncs(cts, sync):
    """The sync samples an H.264 GOP of the rebuild may start at: nothing shown after one is decoded before it, and
    it is the first picture shown from there on. Any other sync sample (a non-IDR I the muxer lists, a picture the
    frames around it cross) stays inside the GOP before it, so a rebuilt stretch starts and ends where nothing
    crosses. The moov alone says this: it is the same on the file and on its stub."""
    low = list(itertools.accumulate(reversed(cts), min))[::-1]
    high = list(itertools.accumulate(cts, max))
    return [s for k, s in enumerate(sync) if k == 0 or (low[s] == cts[s] and high[s - 1] < cts[s])]


def is_mp4(path) -> bool:
    f, _size = sx._open_ro(path)
    with f:
        head = f.read(16)
    return head[4:8] in (b"ftyp", b"moov", b"mdat", b"free", b"wide", b"skip")


# ---------------------------------------------------------------- what the offload checks

def frame_types(lay, D):
    """(display rank of each sample of D, {rank: x264/x265 qpfile type}) for one GOP D (decode indexes from
    its sync sample). A sample shown after all earlier ones is an anchor (I at the sync sample, else P); the
    one coded right after an anchor is its referenced B, the rest plain b's. x265 keeps one B-ref per run and
    x264 (at the preset's ref count) demotes a second, so a forced second B-ref would not keep its place."""
    order = sorted(D, key=lambda i: lay.cts[i])
    rank = {i: r for r, i in enumerate(order)}
    ty, top, first = {}, None, False
    for i in D:
        r = rank[i]
        if top is None or r > top:
            ty[r] = "I" if i in lay.syncset else "P"
            top, first = r, True
        else:
            ty[r] = "B" if first else "b"
            first = False
    return rank, ty


def coded_order_ok(lay, D, rank, ty):
    """x264 and x265 code each anchor, then its referenced B pictures, then the others, each group in display
    order: the forced types give back the original's decode order only when it is that order"""
    want, run = [], []
    for r in range(len(D)):
        if ty[r] in "IP":
            want += [r] + sorted(x for x in run if ty[x] == "B") + sorted(x for x in run if ty[x] == "b")
            run = []
        else:
            run.append(r)
    return not run and want == [rank[i] for i in D]


def _longest_run(ty):
    """the most B frames between two anchors (ty: {display rank: type})"""
    best = cur = 0
    for r in range(len(ty)):
        cur = 0 if ty[r] in "IP" else cur + 1
        best = max(best, cur)
    return best


def _ps_type(codec, nal):
    return nal[0] & 31 if codec == AVC else (nal[0] >> 1) & 63


def _nal_types(m, i):
    """NAL unit types of video sample i, read header by header"""
    hevc = m.tracks[m.vtrack]["codec"] == HEVC
    out, p, end = [], m.offs[i], m.offs[i] + m.sizes[i]
    while p + 5 <= end and len(out) < 64:  # a one-byte H.264 unit (end of sequence or stream) is 5 bytes with its length
        h = m._read(p, 6)
        n = int.from_bytes(h[:4], "big")
        if out and not n and not m._read(p, end - p).strip(b"\0"):
            break  # zero padding after the last NAL unit
        if n < (1 if not hevc else 2) or p + 4 + n > end:
            raise ValueError("a NAL unit runs past its sample")
        out.append((h[4] >> 1) & 63 if hevc else h[4] & 31)
        p += 4 + n
    return out


def _gop_why(m, k, nal=True):
    """why GOP k (from sync sample k to the next) could not be encoded into its slots, or None. nal: read its
    sync sample's NAL headers too (not on a stub, whose lost bytes read as zeros)"""
    n = len(m.offs)
    s = m.sync[k]
    e = m.sync[k + 1] if k + 1 < len(m.sync) else n
    hi_c = m.cts[e] if e < n else math.inf
    if any(m.cts[i] < m.cts[s] for i in range(s, e)):
        # HEVC: the leading pictures are rebuilt as RADL pictures of an IDR_W_RADL (x265 --radl). H.264 has no such
        # picture: leading pictures after an IDR are invalid and after a non-IDR I they refer to pictures the rebuild lacks.
        if m.tracks[m.vtrack]["codec"] != HEVC or not OPEN_GOP:
            return "leading frames (open GOP)"
        # the rebuilt IDR flushes the pictures before it: all of them must be shown before the first leading picture
        if k and max(m.cts[m.sync[k - 1]:s]) >= min(m.cts[s:e]):
            return "leading frames shown before the previous GOP's last"
    if any(m.cts[i] >= hi_c for i in range(s, e)):
        return "frames shown outside their GOP"
    D = list(range(s, e))
    rank, ty = frame_types(m, D)
    if not coded_order_ok(m, D, rank, ty):
        return "a frame order x264/x265 cannot make"
    if _longest_run(ty) > 16:
        return "more than 16 B frames in a row"
    # H.264: a GOP may start at a non-IDR I (the rebuild codes it as an IDR); blockers checks the IDRs that can end a stretch
    if nal and m.tracks[m.vtrack]["codec"] == HEVC and not any(16 <= x <= 21 for x in _nal_types(m, s)):
        return "a sync sample that is not an IRAP picture"
    return None


def _held_why(m, k):
    """why k pictures a decoder will skip after the stretch cannot be held on the last rebuilt frame, or None. Their
    samples keep their moov slots, so (unlike Matroska, where the rebuilt gap takes over their display times) the
    viewer sees the last rebuilt frame for them."""
    d = sorted(m.dts[i + 1] - m.dts[i] for i in range(len(m.dts) - 1))
    held = k * d[len(d) // 2] / m.timescale if d else 0.0
    if k > MAX_HELD or held > MAX_HELD_S:
        return "%d leading pictures after the stretch would be skipped (%.2f s held; at most %d and %.2f s)" % (
            k, held, MAX_HELD, MAX_HELD_S)
    return None


def _lead_after(m, i):
    """how many samples right after sample i are shown before it (an open GOP's leading pictures); in a CRA's GOP
    all of them are RASL or RADL, so this is the most a decoder would skip"""
    n = len(m.cts)
    j = i + 1
    while j < n and m.cts[j] < m.cts[i]:
        j += 1
    return j - i - 1


def _is_vfr(m):
    """True when the video's decode-time steps are not (nearly) all one value"""
    n = len(m.offs)
    d = [m.dts[i + 1] - m.dts[i] for i in range(n - 1)]
    dmed = sorted(d)[len(d) // 2]
    return dmed <= 0 or sum(1 for x in d if abs(x - dmed) > max(1, dmed // 50)) > n // 1000 + 2


def _timing_why(m):
    """why the sample times cannot be mapped onto a replacement's frames, or None"""
    if any(m.dts[i + 1] <= m.dts[i] for i in range(len(m.offs) - 1)):
        return "decode times that do not increase"
    return None


def _pick_frames(T, fr):
    """for each display rank (times T, ascending) the index of the nearest frame of a decode at rate fr that
    starts at T[0]"""
    return [max(0, round((t - T[0]) * fr)) for t in T]


GPU_DECODES = {"h264": ("yuv420p",), "mpeg2video": ("yuv420p",), "hevc": ("yuv420p", "yuv420p10le"),
               "av1": ("yuv420p", "yuv420p10le"), "vp9": ("yuv420p", "yuv420p10le")}  # what Quick Sync decodes (Xe-LPG)


def _donor_gpu_why(rv):
    """why Quick Sync cannot decode this replacement video stream (ffmpeg would decode it on the CPU), or None"""
    c, pf = rv.get("codec_name"), rv.get("pix_fmt")
    return None if pf in GPU_DECODES.get(c, ()) else "Quick Sync cannot decode the replacement's %s %s" % (c, pf)


def _qsv_order(n, bf, pyr):
    """the decode order (display ranks) Quick Sync codes n frames in at bf B frames between anchors: the last anchor
    is the GOP's last frame; pyr (bf 3 only, whole mini-GOPs): the middle B before its two neighbours"""
    if pyr and (bf != 3 or (n - 1) % 4):
        return None
    anc = list(range(0, n, bf + 1)) + ([n - 1] if (n - 1) % (bf + 1) else [])
    out = [0]
    for a0, a in zip(anc, anc[1:]):
        mid = list(range(a0 + 1, a))
        out += [a] + ([mid[1], mid[0], mid[2]] if pyr else mid)
    return out


def _qsv_mode(n, bf, got):
    """False (no pyramid) or True (B-pyramid) when Quick Sync codes the frames in the order got (display ranks in
    decode order), else None"""
    for pyr in (False, True):
        if got == _qsv_order(n, bf, pyr):
            return pyr
    return None


def _reorder(got):
    """the reorder depth of a decode order (display ranks): the most frames decoded before one that shows after them"""
    return max((sum(1 for x in got[:j] if x > r) for j, r in enumerate(got)), default=0)


def _gpu_gop_why(m, k):
    """why Quick Sync could not code GOP k in the original's frame order, or None. qsvenc (oneVPL in encoded order)
    takes every picture's type and place, so with it only leading pictures stop a GOP. Without it ffmpeg's encoder
    takes no per-frame types: only IDR first, a fixed number of B frames and an optional pyramid, so only a GOP
    that is regular passes."""
    # shortcut: the orders _gop_why refuses for x264 (a B after its b frames, deeper pyramids) stay local with qsvenc
    # too: pictures nothing refers to would wait in a DPB the encoder's SPS sizes for its own pyramid. Upgrade with a
    # lab on those orders. Leading pictures (HEVC, _gop_why) are coded after a grey IDR: _qsv_list, _radl_fix
    n = len(m.offs)
    s = m.sync[k]
    D = list(range(s, m.sync[k + 1] if k + 1 < len(m.sync) else n))
    rank, ty = frame_types(m, D)
    if shutil.which("qsvenc"):
        return None
    if any(i in m.syncset for i in D[1:]):
        return "a sync sample inside the GOP, which ffmpeg's Quick Sync encoder cannot place"
    got = [rank[i] for i in D]
    if _qsv_mode(len(D), _longest_run(ty), got) is None:
        return "a frame order Quick Sync cannot make (%d frames, up to %d B in a row)" % (len(D), _longest_run(ty))
    return None


def blockers(path, lo=None, hi=None, gpu=False):
    """Why a live rebuild could not fill a lost stretch of this MP4, or None when it can. With lo and hi
    only the GOPs in the punched range [lo, hi) are read. gpu: with CPU encodes off, Quick Sync codes the GOPs."""
    try:
        m = Mp4Layout(path)
    except (sx.Unsupported, ValueError, struct.error, TypeError, IndexError, OSError) as e:
        return "mp4 stitch cannot read (%s)" % (str(e)[:80] or type(e).__name__)
    try:
        vt = m.tracks[m.vtrack]
        if vt["codec"] not in (AVC, HEVC):
            return "video codec %s" % vt["codec"]
        if vt["entries"] != 1:
            return "%d video sample entries" % vt["entries"]
        if why := sx.dv_blocker(vt["codec"], vt.get("dv"), sx.base_colour(vt), carry=vt["codec"] == HEVC):
            return why
        if not vt["private"]:
            return "no avcC/hvcC"
        pv = sx.parse_cp(vt["codec"], vt["private"])
        if pv["nal_len"] != 4:
            return "NAL length size %d" % pv["nal_len"]
        sps = next((x for x in pv["nals"] if x and _ps_type(vt["codec"], x) == SPS[vt["codec"]]), None)
        if sps is None:
            return "no SPS in the sample entry"
        if vt["codec"] == AVC:
            f = sx.h264_sps_info(sps, lists=True)
            if f.get("profile") not in (66, 77, 88, 100, 110):
                return "H.264 profile other than 4:2:0 8/10-bit"
            if "reorder" not in f:  # set last: a parse that stopped early leaves the flags below at their defaults
                return "an H.264 SPS this cannot read to its end (its interlace and range flags are unknown)"
            # the Matroska rebuild marks such a stretch interlaced (stitch.fake_il_order); nothing here does, and
            # field-coded samples are not paired into frames either
            if not f.get("frame_mbs_only", 1):
                return "interlaced H.264 (field or MBAFF pictures): the MP4 rebuild writes progressive frames only"
        else:
            f = sx.hevc_sps_fields(sps)
            if f.get("chroma_format_idc") != 1 or f.get("bit_depth_luma") not in (8, 10):
                return "HEVC other than 4:2:0 8/10-bit"
            if f.get("stop"):  # shortcut: refused, not read past (no library file seen with either); read past them if one turns up
                return "HEVC %s: the VUI after it (field coding, range) is not read" % f["stop"]
            if f.get("field_seq"):
                return "HEVC field pictures (VUI field_seq_flag 1): the GPU encoders write frame pictures"
        if f.get("full_range") and (f.get("bit_depth", 8) if vt["codec"] == AVC else f.get("bit_depth_luma")) == 8:
            return "full-range 8-bit video (yuvj420p), which the MP4 rebuild does not map yet"  # _plan's check, asked before the offload
        if gpu:
            if not sx.hw_dec():
                return "no GPU decode (TIERING_QSV, TIERING_HWDEC)"
            why = sx._mkv_gpu_blocker(vt, only_qsv=True)
            if why:
                return why
        n = len(m.offs)
        if n < 100 or len(m.sync) < 4:
            return "too few samples or sync samples"
        if any(m.offs[i + 1] < m.offs[i] + m.sizes[i] for i in range(n - 1)):
            return "video samples out of decode order in the file"
        if 0 in m.sizes:
            return "empty video samples"
        if sum(1 for _d, mt in vt["edits"] if mt != -1) > 1:
            return "an edit list of more than one part"
        why = _timing_why(m)
        if why:
            return why
        gl = [b - a for a, b in zip(m.sync, m.sync[1:] + [n])]
        if max(gl) > MAX_GOP:
            return "a GOP of %d frames" % max(gl)
        if lo is not None and not (m.moov[1] <= lo or m.moov[0] >= hi):
            return "the moov lies inside the punched range"
        idr = []  # H.264: the display times of the IDR pictures that start a GOP
        worst = 0  # the most leading pictures after any sync sample: any of them can be the end of a lost stretch
        for k, s in enumerate(m.sync):
            if lo is not None and not (lo <= m.offs[s] <= hi):  # the GOP at hi: a rebuild ending there joins it
                continue
            why = _gop_why(m, k) or (_gpu_gop_why(m, k) if gpu else None)
            if why:
                return why
            if k and vt["codec"] == HEVC:
                worst = max(worst, _lead_after(m, s))
            elif vt["codec"] == AVC and 5 in _nal_types(m, s):
                idr.append(m.cts[s] / m.timescale)
        # a stretch can end only before an IDR (a non-IDR I may have pictures after it that refer to ones before it): when
        # its end is not one it moves on to the next that is, the live stitch widens it up to MAX_IDR_GAP_S
        if vt["codec"] == AVC and (not idr or max((b - a for a, b in zip(idr, idr[1:])), default=0) > MAX_IDR_GAP_S):
            return "no IDR picture within %d s" % MAX_IDR_GAP_S
        return _held_why(m, worst) if worst else None  # once: it sorts every decode-time step
    except (ValueError, struct.error, IndexError, sx.Unsupported) as e:
        return "mp4 stitch cannot read (%s)" % (str(e)[:80] or type(e).__name__)
    finally:
        m.f.close()


def audio_spans(path, lo, hi, proven=None):
    """[(offset, size)] of the sound samples inside [lo, hi) whose codec the rebuild makes again: they are punched
    with no bytes kept (a hash each)"""
    proven = mp4audio.PROVEN if proven is None else proven
    m = Mp4Layout(path)
    try:
        return sorted((t["offs"][i], t["sizes"][i]) for t in m.atracks.values() if t["key"] in proven
                      for i in mp4audio.punch(t, lambda i, t=t: m._read(t["offs"][i], t["sizes"][i]), lo, hi))
    finally:
        m.f.close()


def keep_spans(path, lo, hi):
    """[(offset, size)] of the video samples inside [lo, hi): KeepTap keeps every other byte there"""
    m = Mp4Layout(path)
    try:
        return m.spans(lo, hi)
    finally:
        m.f.close()


# ---------------------------------------------------------------- the rebuild

PS = {AVC: (7, 8), HEVC: (32, 33, 34)}
SPS, AUD = {AVC: 7, HEVC: 33}, {AVC: 9, HEVC: 35}
DROP = {AVC: (6, 9), HEVC: (35, 39, 40)}  # SEI and access unit delimiters: our pictures carry none
PRESET = {AVC: "veryfast", HEVC: "superfast"}  # 1080p on Unraid: 51-60 and 19-28 fps a pass (lab 1524)
PRIM = {"bt709", "bt470m", "bt470bg", "smpte170m", "smpte240m", "film", "bt2020"}
TRC = {"bt709", "bt470m", "bt470bg", "smpte170m", "smpte240m", "linear", "bt2020-10", "bt2020-12", "smpte2084",
       "arib-std-b67"}
MATRIX = {"bt709", "fcc", "bt470bg", "smpte170m", "smpte240m", "bt2020nc", "bt2020c"}
# the H.273 code points of ffprobe's colour names: qsvenc takes numbers (ffmpeg, the names)
CP = {"prim": {"bt709": 1, "bt470m": 4, "bt470bg": 5, "smpte170m": 6, "smpte240m": 7, "film": 8, "bt2020": 9},
      "trc": {"bt709": 1, "gamma22": 4, "bt470m": 4, "gamma28": 5, "bt470bg": 5, "smpte170m": 6, "smpte240m": 7, "linear": 8,
              "bt2020-10": 14, "bt2020-12": 15, "smpte2084": 16, "arib-std-b67": 18},
      "matrix": {"bt709": 1, "fcc": 4, "bt470bg": 5, "smpte170m": 6, "smpte240m": 7, "bt2020nc": 9, "bt2020c": 10},
      "range": {"tv": 0, "pc": 1}}


def _clock(path, lay, i):
    """ffmpeg's time of a sample minus its own display time (s): the edit list and the stream start in one
    number, read where ffprobe names the samples just before sample i by their file offsets"""
    T = max(0.0, lay.cts[i] / lay.timescale - 3)
    d = sx.ffprobe_json(path, "-select_streams", "v:0", "-read_intervals", "%.3f%%+#90" % T,
                        "-show_entries", "format=start_time:packet=pts_time,pos")
    st = float(d.get("format", {}).get("start_time") or 0)
    for p in d.get("packets", []):
        try:
            pos, pt = int(p["pos"]), float(p["pts_time"])
        except (KeyError, ValueError):
            continue
        k = bisect.bisect_left(lay.offs, pos)
        if k < len(lay.offs) and lay.offs[k] == pos:
            return pt - lay.cts[k] / lay.timescale - st
    raise sx.Refuse("ffprobe names no video sample near the stretch")


def _flags(codec, v, sps, ovs):
    """encoder flags every GOP of the stretch shares: the original's profile and level (H.264), its colour
    tags and pixel aspect"""
    hevc, out = codec == HEVC, []
    if not hevc:
        sp = sx.h264_sps_info(sps)
        if sp.get("profile") in sx.PROFILE:
            out += ["--profile", sx.PROFILE[sp["profile"]]]
        if sp.get("level"):
            out += ["--level", "%d.%d" % (sp["level"] // 10, sp["level"] % 10)]
    for flag, key, ok in (("--colorprim", "primaries", PRIM), ("--transfer", "trc", TRC), ("--colormatrix", "space", MATRIX)):
        if v.get(key) in ok:
            out += [flag, v[key]]
    if v.get("range") in ("tv", "pc"):
        out += ["--range", {"tv": "limited", "pc": "full"}[v["range"]] if hevc else v["range"]]
    if re.fullmatch(r"[1-9]\d*:[1-9]\d*", ovs.get("sample_aspect_ratio") or ""):
        out += ["--sar", ovs["sample_aspect_ratio"]]
    if v["pix_fmt"] == "yuv420p10le":
        out += ["--output-depth", "10"]
    return out


X265_BOOL = {"amp", "sao", "temporal-mvp", "strong-intra-smoothing", "rect"}  # switches on the CLI: --k or --no-k


def _enc_cmd(S, qpf, out, bf, lead=0, keyint=-1, tight=False):
    """x264/x265 on a y4m stdin: one IDR GOP, every frame's type and QP from the qpfile. lead: the GOP's leading
    pictures (HEVC): the IDR is then the keyint-th frame and the lead frames before it become its RADL pictures.
    tight: a frame at the floor is still too big; libx265 then codes without wavefronts (a skip frame ~40 bytes, not ~77)"""
    cmd = ["--qpfile", qpf, "--qp", "26", "--aud", "--bframes", str(bf), "--b-adapt", "0", "--preset", S.preset,
           "-o", out] + S.flags
    if S.vt["codec"] == HEVC:
        kf = ["--keyint", str(keyint), "--min-keyint", str(keyint), "--radl", str(lead)] if lead else ["--keyint", "-1"]
        # a B-pyramid makes libx265 write reorder 2: over an original's 1 its SPS cannot decode our slices (627818a3)
        pyr = "--b-pyramid" if S.of.get("reorder", 2) >= 2 else "--no-b-pyramid"
        cmd = ["x265", "--input", "-", "--y4m"] + cmd + kf + ["--no-scenecut", "--no-open-gop", pyr,
                                                              "--rc-lookahead", str(max(20, bf + 1)),
                                                              "--log-level", "error"] + ["--no-wpp"] * tight
        for x in sx.x265_threads() + S.share_x:
            k, val = x.split("=")
            cmd += ["--" + ("no-" * (val == "0") + k)] if k in X265_BOOL else ["--" + k, val]
        return cmd
    # x264's CQP mode resets qpmin/qpmax to [qp - 6log2(ipratio), qp + 6log2(pbratio)] (23..29 at the defaults) and
    # clamps qpfile QPs into it; wide ratios open the full 0..51 (job 1563: 48 of 48 frames at their qpfile QP)
    return ["x264", "--demuxer", "y4m"] + cmd + ["--ipratio", "32", "--pbratio", "32", "--keyint", "infinite",
                                                 "--scenecut", "0", "--b-pyramid", "normal", "--quiet", "-"]


def _enc_cmd_gpu(S, tq, out, bf, pyr):
    """Quick Sync on a y4m stdin: one IDR GOP at a constant QP per picture type (it takes no per-frame QP), the
    original's B-frame count and pyramid"""
    qp = tq["P"]
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y"] + sx.qsv_device_args(True) + [
        "-f", "yuv4mpegpipe", "-i", "-", "-an",
        "-vf", "format=%s,hwupload,hwmap=derive_device=qsv,format=qsv" % sx.qsv_pix_fmt(S.v["pix_fmt"]),
        "-c:v", S.v["enc"], "-flags", "+qscale", "-global_quality", str(qp * 118),  # global_quality is in lambda units
        "-i_qfactor", "1", "-i_qoffset", str(tq["I"] - qp), "-b_qfactor", "1", "-b_qoffset", str(tq["B"] - qp),
        "-g", "1000", "-bf", str(bf), "-b_strategy", str(int(pyr)), "-adaptive_i", "0", "-adaptive_b", "0",
        "-pic_timing_sei", "0"] + (["-refs", "3"] if pyr else [])
    for flag, k in (("-color_primaries", "primaries"), ("-color_trc", "trc"), ("-colorspace", "space"), ("-color_range", "range")):
        if S.v.get(k) and S.v[k] != "unknown":
            cmd += [flag, S.v[k]]
    return cmd + ["-f", "hevc" if S.vt["codec"] == HEVC else "h264", out]


def _src_map(n, pick, frozen, grey, off=0):
    """the decoded picture each display rank shows (-1: flat grey): what _relay copies, as indexes. A frozen rank
    shows its anchor's picture, which an earlier rank has already resolved. off: the GOP's first picture in a spool
    shared with the GOPs before it"""
    m = []
    for r in range(n):
        m.append(-1 if r in grey else m[frozen[r]] if r in frozen else off + (r if pick is None else pick[r]))
    return m


def _qsv_list(D, rank, ty, qp, src, pre=0):
    """qsvenc's frame list: a line a picture in decode order, its display rank, type, own QP and decoded picture.
    pre: one flat grey IDR ahead of the GOP (rank 0) shifts every rank up by it: the GOP's IDR then has pictures
    ahead of it to show before it (an open GOP's leading pictures), as the runtime counts order from an IDR"""
    # a sync sample inside the GOP (not the first) is a non-IDR I: a lower-case i
    return ["0 I 26 -1\n"] * pre + ["%d %s %d %d\n" % (pre + rank[i], "i" if ty[rank[i]] == "I" and i != D[0] else ty[rank[i]],
                                                      qp[rank[i]], src[rank[i]]) for i in D]


def _radl_fix(aus, ranks, lead):
    """the encode's access units with the GOP's IDR as IDR_W_RADL and its leading pictures (those with a rank under
    lead) as RADL pictures, as x265 --radl writes them: Quick Sync writes IDR_N_LP and trailing or RASL pictures, and
    only the NAL type differs (a RADL picture's slice header is a trailing picture's). The IDR is aus[0]"""
    hevc = []
    for j, (ps, nals, p) in enumerate(aus):
        ns = []
        for x in nals:
            t = (x[0] >> 1) & 63
            if j == 0 and t in (19, 20):
                t = 19
            elif j == 0 and t < 32:
                raise sx.ToolError("the encode's first picture is NAL type %d, not an IDR" % t)
            elif ranks[j] < lead and t in (0, 1, 8, 9):  # trailing or RASL (the runtime's name for a picture before its IDR)
                t = 6 + t % 2
            elif ranks[j] < lead and t < 32:
                raise sx.ToolError("a leading picture coded as NAL type %d" % t)
            ns.append(bytes([(x[0] & 0x81) | t << 1]) + bytes(x[1:]))
        hevc.append((ps, ns, p))
    return hevc


def _qsvenc_cmd(S, lst, out, bf, reorder, raw, fps):
    """qsvenc on the decoded pictures in raw: the list's decode order, types and per-frame QPs; bf and reorder (the
    stretch's longest B run and reorder depth) size the SPS it writes"""
    cmd = ["qsvenc", lst, out, "src=" + raw, "w=%d" % S.v["w"], "h=%d" % S.v["h"], "depth=%d" % (10 if S.v["pix_fmt"] == "yuv420p10le" else 8),
           "fps=%d:%d" % (fps or S.v["fps"]).as_integer_ratio(), "codec=%s" % ("hevc" if S.vt["codec"] == HEVC else "avc"),
           "dev=%s" % sx.intel_node(), "bf=%d" % bf, "reorder=%d" % reorder]
    if re.fullmatch(r"\d+:\d+", S.v.get("sar") or ""):
        cmd.append("sar=" + S.v["sar"])
    for key, k in (("prim", "primaries"), ("trc", "trc"), ("matrix", "space"), ("range", "range")):
        if S.v.get(k) in CP[key]:
            cmd.append("%s=%d" % (key, CP[key][S.v[k]]))
    return cmd


def _sync_type_qp(qp, ty, frozen):
    """{I, P, B: QP} for a GPU pass: the highest QP any live frame of the type has, and every such frame at it
    (b joins B): the encoder cannot code one frame at another QP than its type's"""
    tq = {}
    for r, t in ty.items():
        if r not in frozen:
            tq["B" if t == "b" else t] = max(tq.get("B" if t == "b" else t, 0), qp[r])
    tq = {t: tq.get(t, 51) for t in "IPB"}
    for r, t in ty.items():
        if r not in frozen:
            qp[r] = tq["B" if t == "b" else t]
    return tq


def _gpu_aus_why(aus, codec, kinds, ranks=None, reorder=0):
    """why Quick Sync's access units are not the original's coded pictures (kinds: I, P, B or b of each, decode order), or None.
    H.264 reads each first slice's type; HEVC's GPB slices say nothing of theirs. With ranks (qsvenc: each picture's
    display rank) the display order is read back too (_order_why)"""
    # shortcut: ffmpeg's encodes (no ranks) are not read back for their display order; a lab PSNR is their proof
    if not aus[0][1] or _ps_type(codec, aus[0][1][0]) not in (5, 19, 20):
        return "the encode does not open with an IDR picture"
    for j, (_ps, nals, _p) in enumerate(aus if codec == AVC else ()):
        r = sx.Bits(sx._unesc(nals[0][1:12]))
        r.ue()
        got = "PBI??"[r.ue() % 5] if j else "I"
        if got != ("B" if kinds[j] == "b" else kinds[j]) and not (j and kinds[j] == "P" and got == "B"):
            return "access unit %d is a %s picture, the original's is %s" % (j, got, kinds[j])
    return _order_why(aus, codec, kinds, ranks, reorder) if ranks else None


def _order_why(aus, codec, kinds, ranks, reorder):
    """why a decoder would not show the encode's pictures in the display order ranks (of each, decode order), or
    None: the SPS must hold back at least reorder frames, the pictures' order counts (first slice headers) must rise
    with the ranks, and a b must be a picture nothing refers to (an all-skip one then leaves no hole)"""
    try:
        sps = next(x for x in aus[0][0] if _ps_type(codec, x) == SPS[codec])
        if codec == AVC:
            f = sx.h264_sps_info(sps)
            if f.get("poc_type") == 2 and f.get("frame_mbs_only") and not reorder and list(ranks) == sorted(ranks):
                return None  # no B pictures: output order is decode order, which the counts-free type 2 says itself
            if f.get("poc_type") != 0 or not f.get("frame_mbs_only"):
                return "the encode's SPS has no frame order counts to read"
            depth, bits = f.get("reorder"), f["poc_bits"]
        else:
            f = sx.hevc_sps_fields(sps)
            depth, bits = f["reorder"], f["log2_max_poc_lsb"]
            p = sx.Bits(sx._unesc(next(x for x in aus[0][0] if _ps_type(codec, x) == 34)[2:]))
            p.ue()
            p.ue()
            p.u(1)
            out_flag, extra = p.u(1), p.u(3)
        if depth is None or depth < reorder:
            return "the encode's SPS holds back %s frames, the order needs %d" % (depth, reorder)
        poc, pm, pl, top = [], 0, 0, 1 << bits
        for j, (_ps, nals, _p) in enumerate(aus):
            h = nals[0]
            t = _ps_type(codec, h)
            if codec == AVC:
                r = sx.Bits(sx._unesc(h[1:40]))
                r.ue()
                r.ue()
                r.ue()
                r.u(f["fn_bits"])
                if t == 5:
                    r.ue()
                idr, ref, lsb = t == 5, bool(h[0] & 0x60), r.u(bits)
                anchor = ref
            else:
                r = sx.Bits(sx._unesc(h[2:40]))
                r.u(1)
                if 16 <= t <= 23:
                    r.u(1)
                r.ue()
                r.u(extra)
                r.ue()
                r.u(out_flag)
                idr, ref = t in (19, 20), t >= 16 or bool(t & 1)
                lsb = 0 if idr else r.u(bits)
                anchor = ref and h[1] & 7 == 1 and t not in (6, 7, 8, 9)  # the standard's prevTid0Pic
            if kinds[j] == "b" and ref:
                return "access unit %d is a reference picture, the original's is not" % j
            if idr:
                pm = pl = 0
            msb = pm + top if lsb < pl and pl - lsb >= top // 2 else pm - top if lsb > pl and lsb - pl > top // 2 else pm
            poc.append(msb + lsb)
            if anchor:
                pm, pl = msb, lsb
    except (IndexError, ValueError, KeyError, StopIteration):
        return "the encode's headers cannot be read for its display order"
    if len(set(poc)) != len(poc) or [ranks[j] for j in sorted(range(len(poc)), key=poc.__getitem__)] != sorted(ranks):
        return "the encode's display order is not the original's (order counts %s for ranks %s)" % (poc[:8], ranks[:8])
    return None


def _dec_cmd(S, ss, n, fps=None, pad=None, raw=None):
    """raw: the pictures as the GPU hands them (NV12 or P010) into that file, with no colour-format conversion in ffmpeg
    and no pipe; else a y4m stream on stdout"""
    v = dict(S.v, fps=fps) if fps else S.v  # a copy: S.v is shared by the GOPs encoding side by side
    gpu = getattr(S, "gpu", False)
    if gpu and not sx.tag_gap(v)[1]:  # decode, scale and tone map on the GPU: only the finished pictures cross to memory
        fmt = sx.qsv_pix_fmt(S.v["pix_fmt"])
        return ["ffmpeg", "-nostdin", "-v", "error"] + sx.qsv_device_args(True) + [
            "-hwaccel", "vaapi", "-hwaccel_device", "va", "-hwaccel_output_format", "vaapi", "-ss", "%.6f" % max(0.0, ss),
            *sx.coded_in(S.repl), "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", sx.gpu_video_filter(v, fmt) + ",hwdownload,format=" + fmt,
            "-frames:v", str(n)] + (["-y", "-f", "rawvideo", raw] if raw else ["-pix_fmt", S.v["pix_fmt"], "-strict", "-1", "-f", "yuv4mpegpipe", "-"])
    vf = sx.video_filter(v) + (",pad=%d:%d:%d:%d" % pad if pad else "")
    # a donor whose matrix or range differs from ours: scale_vaapi would convert it wrongly; ffmpeg's own scaler converts it to
    # the -colorspace and -color_range of the output (the GPU still decodes and encodes)
    tags = [x for f, k in (("-colorspace", "space"), ("-color_range", "range")) if v.get(k) not in (None, "unknown") for x in (f, v[k])
            ] if sx.tag_gap(v)[1] else []
    raw_fmt = sx.qsv_pix_fmt(S.v["pix_fmt"]) if gpu and raw else S.v["pix_fmt"]
    return ["ffmpeg", "-nostdin", "-v", "error"] + sx.hw_dec() + ["-ss", "%.6f" % max(0.0, ss), *sx.coded_in(S.repl), "-map", "0:v:0", "-an",
            "-sn", "-dn", "-vf", vf, "-frames:v", str(n), "-pix_fmt", raw_fmt, "-strict", "-1"] + tags + (
            ["-y", "-f", "rawvideo", raw] if gpu and raw else ["-f", "yuv4mpegpipe", "-"])


def _blur(buf, w, h):
    """an 8-bit 4:2:0 picture through a [1 2 1] filter across and down: shapes kept, fine detail gone"""
    out, o = bytearray(), 0
    for pw, ph in ((w, h), ((w + 1) // 2, (h + 1) // 2), ((w + 1) // 2, (h + 1) // 2)):
        rows = []
        for y in range(ph):
            r = buf[o + y * pw:o + (y + 1) * pw]
            rows.append(r if pw < 3 else bytes([(3 * r[0] + r[1] + 2) >> 2]) + bytes(
                (a + 2 * b + c + 2) >> 2 for a, b, c in zip(r, r[1:], r[2:])) + bytes([(r[-2] + 3 * r[-1] + 2) >> 2]))
        for y in range(ph):
            a, b, c = rows[max(0, y - 1)], rows[y], rows[min(ph - 1, y + 1)]
            out += bytes((x + 2 * v + z + 2) >> 2 for x, v, z in zip(a, b, c))
        o += pw * ph
    return bytes(out)


def _relay(src, dst, n, frozen, grey, bps, pick=None, soft=None, pre=0):
    """n frames of a y4m stream from src to dst; a frozen display rank gets its anchor's picture, a grey one
    flat grey, a soft one (rank -> k, 8-bit only) k passes of _blur. With pick, rank r gets decoded frame pick[r]
    (repeated or skipped as needed), else frame r"""
    hdr = src.readline()
    m = re.search(rb" W(\d+) H(\d+)", hdr)
    if not hdr.startswith(b"YUV4MPEG2") or not m:
        raise sx.ToolError("the decode gave no picture stream")
    fsz = int(m[1]) * int(m[2]) * 3 // 2 * bps
    dst.write(hdr)
    for _ in range(pre):  # flat grey pictures ahead of the GOP: an encode's own first IDR, which the caller drops
        dst.write(b"FRAME\n" + (b"\x80" if bps == 1 else b"\x00\x02") * (fsz // bps))
    held, keep = {}, set(frozen.values())
    cur, buf = -1, b""
    for r in range(n):
        while cur < (r if pick is None else pick[r]):
            buf = src.read(fsz) if src.readline().startswith(b"FRAME") else b""
            if len(buf) != fsz:
                raise sx.ToolError("the decode ended at frame %d of %d" % (cur + 1, n))
            cur += 1
        out = buf  # buf stays the decoded frame: a repeated pick must not repeat a grey or frozen picture
        if r in grey:
            out = (b"\x80" if bps == 1 else b"\x00\x02") * (fsz // bps)
        elif r in frozen:
            out = held[frozen[r]]
        elif soft and soft.get(r) and bps == 1:
            for _ in range(soft[r]):
                out = _blur(out, int(m[1]), int(m[2]))
        if r in keep:
            held[r] = out
        dst.write(b"FRAME\n" + out)


def _run_pair(dec, enc, n, frozen, grey, bps, err_path, pick=None, soft=None, pre=0):
    """decode | relay | encode; ToolError with the tools' last words when any part fails"""
    why = None
    with open(err_path, "wb") as err:
        d = subprocess.Popen(dec, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err)
        try:
            e = subprocess.Popen(enc, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err)
        except OSError:  # no encoder reads the decoder's pipe: it is ended here, nothing after this would
            d.kill()
            d.wait()
            d.stdout.close()
            raise
        hung = threading.Event()
        # a decoder that stops writing or an encoder that stops reading blocks the relay for good: killed, the relay ends
        watch = threading.Timer(RUN_S, lambda: (hung.set(), d.kill(), e.kill()))
        watch.daemon = True
        watch.start()
        try:
            _relay(d.stdout, e.stdin, n, frozen, grey, bps, pick, soft, pre)
            e.stdin.close()
            try:  # x265 3.5 can hang in its thread pool after the last frame (claude-sandbox 12-18, all threads in futex)
                rc = e.wait(timeout=ENC_DRAIN_S)
            except subprocess.TimeoutExpired:
                raise sx.ToolError("%s still running %d s after its last frame" % (enc[0], ENC_DRAIN_S)) from None
            if rc != 0:
                why = "%s exited %d" % (enc[0], rc)
        except (OSError, sx.ToolError) as x:
            why = str(x) or type(x).__name__
        finally:
            watch.cancel()
            if hung.is_set():
                why = "%s | %s still running after %d s" % (dec[0], enc[0], RUN_S)
            for p in (d, e):
                if p.poll() is None:
                    p.kill()
                p.wait()
            d.stdout.close()
            try:
                e.stdin.close()
            except OSError:
                pass
    if why:
        with open(err_path, "rb") as f:
            raise sx.ToolError("%s: %s" % (why, sx.err_text(f.read(), 200)))


def _run_one(cmd, err_path):
    """one tool to its end; ToolError with its last words when it fails, or when it is still running after RUN_S"""
    with open(err_path, "wb") as err:
        try:
            rc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err, timeout=RUN_S).returncode
        except subprocess.TimeoutExpired:  # run() has killed and reaped it
            raise sx.ToolError("%s still running after %d s" % (cmd[0], RUN_S)) from None
    if rc:
        with open(err_path, "rb") as f:
            raise sx.ToolError("%s exited %d: %s" % (cmd[0], rc, sx.err_text(f.read(), 200)))


def _spool(dec, raw, nf, fsz, err_path):
    """the GOP's decoded pictures into raw, once: every encode pass of it reads the file (no decode, no pipe)"""
    _run_one(dec, err_path)
    got = os.path.getsize(raw) if os.path.exists(raw) else 0
    if got != nf * fsz:
        raise sx.ToolError("the decode gave %d bytes, not the %d of %d pictures at the original's size" % (got, nf * fsz, nf))


def _split_aus(es, codec):
    """[(parameter set NALs, other NALs, start offset)] of each access unit of an Annex B stream, in decode
    order; SEI and delimiters dropped"""
    starts = [m.start() for m in re.finditer(b"\x00\x00\x01", es)]
    aus = []
    for k, s0 in enumerate(starts):
        nal = es[s0 + 3:starts[k + 1] if k + 1 < len(starts) else len(es)].rstrip(b"\x00")
        if not nal:
            continue
        t = _ps_type(codec, nal)
        # no delimiters from Quick Sync: a picture's first slice (first_mb 0 / first_slice_segment_in_pic_flag) opens the next unit
        first = t < 32 if codec == HEVC else 0 < t < 6
        if t == AUD[codec] or not aus or (first and aus[-1][1] and len(nal) > (2 if codec == HEVC else 1) and nal[2 if codec == HEVC else 1] & 0x80):
            aus.append(([], [], s0 - (1 if s0 and es[s0 - 1] == 0 else 0)))
        if t not in DROP[codec]:
            aus[-1][0 if t in PS[codec] else 1].append(nal)
    return aus


def _display_seq(es_path, aus):
    """the access unit each frame a decoder shows came from, in display order"""
    out = sx.run(["ffprobe", "-v", "error", "-show_entries", "frame=pkt_pos", "-of", "csv=p=0", es_path]).stdout.split()
    starts = [a[2] for a in aus]
    seq = []
    for x in out:
        try:
            p = int(x.strip(b","))
        except ValueError:
            continue
        seq.append(bisect.bisect_right(starts, p + 4) - 1)
    return seq


def _free(path):
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return 0


_SPOOL = {"lock": threading.Lock(), "held": 0, "swept": False}  # held: bytes of /dev/shm promised to spools that are filling or filled


def _spool_sweep():
    """unlink the /dev/shm spools of processes that are gone: a hard stop runs no finally, and what it left holds RAM until the
    container is made again. A spool's name carries its maker's pid; one with this pid is a leftover too (no spool of ours yet)"""
    try:
        names = os.listdir("/dev/shm")
    except OSError:
        return
    for f in names:
        m = re.fullmatch(r"spool-(\d+)-\w+", f)
        if not m:
            continue
        try:
            if int(m[1]) != os.getpid():
                os.kill(int(m[1]), 0)
                continue  # its maker lives
        except ProcessLookupError:
            pass
        except (OSError, OverflowError):  # another user's process, or no pid at all: not ours to judge
            continue
        sx._rm_quiet("/dev/shm/" + f)


def _spool_open(S, nbytes, shm_ok=True):
    """(path, bytes of /dev/shm held) of an empty spool for nbytes of pictures. /dev/shm only if this one and the spools of
    every GOP encoding beside it fit with room to spare: a spool is empty when its space is asked, so what the others are about
    to write is counted here (counted twice once written, which only errs towards the work folder)"""
    with _SPOOL["lock"]:
        if not _SPOOL["swept"]:
            _SPOOL["swept"] = True
            _spool_sweep()
        shm = shm_ok and nbytes * 2 + _SPOOL["held"] < _free("/dev/shm")
        _SPOOL["held"] += nbytes * shm
        try:
            sp = S.__dict__.setdefault("spools", {"shm": 0, "disk": 0}) if hasattr(S, "__dict__") else {"shm": 0, "disk": 0}
            sp["shm" if shm else "disk"] += 1  # per rebuild, for the piece timing line
        except Exception:  # noqa: BLE001  # a count never fails a spool
            pass
        try:
            fd, path = tempfile.mkstemp(prefix="spool-%d-" % os.getpid(), dir="/dev/shm" if shm else S.work)
        except BaseException:  # nothing was made: nothing to hold
            _SPOOL["held"] -= nbytes * shm
            raise
    os.close(fd)
    return path, nbytes * shm


def _spool_close(path, held):
    sx._rm_quiet(path)
    with _SPOOL["lock"]:
        _SPOOL["held"] -= held


def _filler(codec, f):
    """a filler NAL of exactly f bytes with its 4-byte length"""
    nal = (b"\x0c" if codec == AVC else b"\x4c\x01") + b"\xff" * (f - FILL_MIN[codec]) + b"\x80"
    return len(nal).to_bytes(4, "big") + nal


def _qp_step(size, slot):
    return 6 * math.log2(max(size, 1) / (0.9 * slot))


def _fit_qp(pts, passes=2, worst=1.0, seed_q=None):
    """(a, s) for one picture type from the (slot, final QP) of the GOP's frames that were really coded: a frame of slot z
    starts the next GOP at a - s*log2(z). Size falls 2x per 6 QP, so a small slot means a higher QP unless the picture is
    just easy: s (0..6) is the share of that the data shows, a puts the line over SEED_Q of the frames. A GOP that fit at
    once with room to spare (worst: its biggest frame/slot) goes a QP lower: the line would otherwise never come back down"""
    if not pts:
        return None
    lz = [math.log2(max(z, 1)) for z, _q in pts]
    qs = [q for _z, q in pts]
    mz, mq = sum(lz) / len(lz), sum(qs) / len(qs)
    var = sum((x - mz) ** 2 for x in lz)
    s = 0.0
    if len(pts) >= SEED_MIN and var > 1e-9:
        s = min(6.0, max(0.0, -sum((x - mz) * (q - mq) for x, q in zip(lz, qs)) / var))
    res = sorted(q - (mq + s * mz - s * x) for x, q in zip(lz, qs))
    a = mq + s * mz + res[min(len(res) - 1, math.ceil((seed_q or SEED_Q) * len(res)) - 1)]
    return a - (passes == 1 and worst <= HEADROOM), s


def _seed_qp(model, slot, default, lo=None):
    """a frame's first QP from its type's _fit_qp line (default: no GOP before it)"""
    return default if model is None else min(51, max(QPMIN if lo is None else lo, round(model[0] - model[1] * math.log2(max(slot, 1)))))


def _floor(S, fl, t):
    """bytes of the smallest picture of type t Quick Sync codes: what this rebuild's GOPs learnt at QP 51, else FLOOR_BYTES at 1080p by area"""
    return fl.get(t) or max(8, FLOOR_BYTES * S.v["w"] * S.v["h"] / (1920 * 1080))


def _tiny(S, fl, t, slot):
    """a slot with room for only a few of the smallest pictures: no QP under 51 fits a frame in it"""
    return t != "I" and slot - FILL_MIN[AVC] <= FLOOR_SLOTS * _floor(S, fl, t)


def _read_fr(path, n):
    """[(CodedFrameSize, QP, recodes, over)] of qsvenc's extbrc sidecar (<index> <size> <qp> <recodes> <over> a frame, # lines aside), n of them"""
    try:
        with open(path) as f:
            rows = [[int(x) for x in ln.split()] for ln in f if ln.strip() and not ln.startswith("#")]
    except (OSError, ValueError) as e:
        raise sx.ToolError("qsvenc's sidecar cannot be read: %s" % e) from None
    if len(rows) != n or any(len(r) < 5 or r[0] != j for j, r in enumerate(rows)):
        raise sx.ToolError("qsvenc's sidecar has %d lines for %d frames" % (len(rows), n))
    return [(r[1], r[2], r[3], r[4]) for r in rows]


def _qsvenc_x(S, cmd, nal=None, npic=0):
    """cmd with ExtBRC: the list's 5th column is each frame's budget; nal (an Annex-B file the encoder decodes itself) replaces src="""
    cmd = [c for c in cmd if not (nal and c.startswith("src="))] + ["extbrc=1", "fill=%g" % XB_FILL, "trellis=%d" % XB_TRELLIS, "tu=%d" % XB_TU]
    return cmd + ["nal=" + nal, "npic=%d" % npic] if nal else cmd


def _xb_auto(codec, pf):
    """ExtBRC under auto: AVC 8-bit and HEVC Main 10"""
    return (codec, pf) in ((AVC, "yuv420p"), (HEVC, "yuv420p10le"))


def _budget(S, j, slot, i=None):
    """qsvenc's byte budget for the picture at decode index j: what its access unit may come to for the sample to fit the slot. The sample
    is the access unit plus 1 byte a slice for the PPS id rewrite (set_ids); the first also takes the original's sets (keep_ps) and
    its own grow by 1 more. 2 bytes' slack for emulation prevention. HEVC: the donor's SEI/RPU NAL units (S.meta, S.rpus[i]) are added to
    every sample after the encode, so they come off the budget. AVC: the first sample keeps PPS_ROOM for _close_gap's sets. The
    caller checks the real sample either way"""
    hv = S.vt["codec"] == HEVC
    add = sum(4 + len(m) for m in (list(getattr(S, "meta", None) or []) + list((getattr(S, "rpus", None) or {}).get(i) or []))) if hv else 0
    return max(1, slot - FILL_MIN[HEVC if hv else AVC] - 3 - add - (len(S.keep_ps) + 2 + (0 if hv else PPS_ROOM) if j == 0 else 0))


def _nal_plan(repl, rv, v, vfr, vt, cA, voff, rep):
    """qsvenc can decode the replacement's own bitstream (nal=) only for an MP4 of H.264 8-bit or HEVC Main 10 (our own depth) that needs
    no filter, one size and rate with ours: then a picture it decodes is the picture ffmpeg would hand it. (namespace, None) or (None, why)"""
    rc = {"h264": AVC, "hevc": HEVC}.get(rv.get("codec_name"))
    if not rc or rv.get("pix_fmt") != v["pix_fmt"] or (rc, v["pix_fmt"]) not in ((AVC, "yuv420p"), (HEVC, "yuv420p10le")):
        return None, "replacement is %s %s" % (rv.get("codec_name"), rv.get("pix_fmt"))
    if any(v.get(k) for k in ("pre_vf", "post_vf", "fit")) or v.get("fake_il") is not None or sx.tag_gap(v)[1]:
        return None, "replacement needs a filter"
    if (int(rv.get("width") or 0), int(rv.get("height") or 0)) != (vt["w"], vt["h"]):
        return None, "another size"
    lay = None
    try:
        lay = Mp4Layout(repl)
        rt = lay.tracks[lay.vtrack]
        if rt["codec"] != rc or rt["entries"] != 1 or not rt.get("private"):
            raise ValueError("not one plain %s track" % ("HEVC" if rc == HEVC else "AVC"))
        ts, n = lay.timescale, len(lay.cts)
        order = sorted(range(n), key=lay.cts.__getitem__)
        k0 = order[min(n - 1, bisect.bisect_left([lay.cts[k] for k in order], int((cA + voff) * ts)))]
        rclk = _clock(repl, lay, k0)
        d = (lay.dts[-1] - lay.dts[0]) / max(1, n - 1) / ts
        if abs(1 / d - float(v["fps"])) > 1e-3 * float(v["fps"]):
            raise ValueError("another frame rate")
        cp = sx.parse_cp(rc, rt["private"])
        pos = [0] * n
        for p, k in enumerate(order):
            pos[k] = p
    except Exception as e:  # noqa: BLE001  anything that is not a plain MP4: the spool path takes it
        if lay:
            lay.f.close()
        return None, "%s: %s" % (type(e).__name__, str(e)[:100])
    return SimpleNamespace(codec=rc, lay=lay, order=order, pos=pos, T=[lay.cts[k] / ts + rclk for k in order], ps=[x for x in cp["nals"] if x], nl=cp["nal_len"],
                           lock=threading.Lock()), None


def _cut_nal(S, g, path):
    """(path, pictures decoded before the GOP's first, pictures it decodes in all) of an Annex B file made from the replacement's own
    samples: from the IDR at or before the GOP's first picture to the one shown last, sets first. None: this GOP takes the spool path"""
    R, n = S.nal, S.ivs[g]["e"] - S.ivs[g]["s"]
    ss, fps = _gop_ss(S, g), float(S.v["fps"])
    first = bisect.bisect_left(R.T, ss)
    ot = sorted(S.orig.cts[i] for i in range(S.ivs[g]["s"], S.ivs[g]["e"]))
    # picture k of the GOP is the replacement's picture first+k when the two shows it at the same time, to within half a frame
    if first + n > len(R.T) or any(abs(R.T[first + k] - (c / S.orig.timescale + S.clk + S.voff)) > 0.5 / fps for k, c in enumerate(ot)):
        return None
    ks = R.order[first:first + n]
    lo, hi = min(ks), max(ks) + 1
    lay = R.lay
    with R.lock:
        idr = (19, 20) if R.codec == HEVC else (5,)  # HEVC: an IDR, not a CRA (its leading pictures need the ones before it)
        start = next((i for i in reversed(lay.sync[:bisect.bisect_right(lay.sync, lo)]) if any(t in idr for t in _nal_types(lay, i))), None)
        if start is None:
            return None
        pre = sum(1 for k in range(start, hi) if R.pos[k] < first)
        with open(path, "wb") as f:
            for x in R.ps:
                f.write(b"\0\0\0\1" + x)
            for i in range(start, hi):
                for x in sx.split_nals(lay._read(lay.offs[i], lay.sizes[i]), R.nl):
                    if R.codec != HEVC or ((x[0] >> 1) & 63 < 41 and (x[0] >> 1) & 63 not in (36, 37) and ((x[0] & 1) << 5 | x[1] >> 3) == 0):  # HEVC: not the donor's RPU and other unspecified NAL units, an end of sequence, nor a layer above 0
                        f.write(b"\0\0\0\1" + x)
    return path, pre, hi - start


def _skip_nal(ps, nals, w, h):
    """the slice of a picture of an AVC GOP made all-skip (stitch.h264_skip_slice); ps: the encode's sets"""
    if len(nals) != 1:
        raise sx.ToolError("a picture of %d slices cannot be made all-skip" % len(nals))
    sps, pps = (next((x for x in ps if x[0] & 0x1F == t), None) for t in (7, 8))
    if not sps or not pps:
        raise sx.ToolError("the encode has no parameter sets to skip a picture under")
    return sx.h264_skip_slice(nals[0], sx.h264_sps_info(sps), sx.fake_il_pps(pps), (w + 15) // 16 * ((h + 15) // 16))


def _close_gap(body, slot, ps, used, taken):
    """an AVC sample 1 to 5 bytes short of its slot, too few for a filler NAL, made slot bytes long in its slice (stitch.h264_pad,
    which says what used and taken are; ps: our sets as sent); body as it is where that cannot be"""
    if not 0 < slot - len(body) < FILL_MIN[AVC]:
        return body
    nals = list(sx.split_nals(body, 4))
    at = [i for i, x in enumerate(nals) if x[0] & 0x1F in (1, 5)]
    sps, pps = (next((x for x in ps if x[0] & 0x1F == t), None) for t in (7, 8))
    if len(at) != 1 or not sps or not pps:
        return body
    try:
        x = sx.h264_pad(nals[at[0]], slot - len(body), sx.h264_sps_info(sps), pps, used, taken)
    except (sx.ToolError, IndexError, KeyError, ValueError):
        return body
    return sx.length_prefixed(nals[:at[0]] + [x or nals[at[0]]] + nals[at[0] + 1:], 4)


def _gop_ss(S, g):
    """where the decode of GOP g starts: its first displayed picture's time in the replacement, a third of a frame early"""
    iv = S.ivs[g]
    return min(S.orig.cts[i] for i in range(iv["s"], iv["e"])) / S.orig.timescale + S.clk + S.voff - 0.3 / S.fr_r


def _encode_gop(S, g, shared=None, side=JOBS):
    """(the GOP's samples in decode order, each exactly its slot's size; report). Raised QP where a frame is
    too big; a frame whose size will not fall gets a bigger QP jump; one still too big after MAX_PASSES (or at QP 51) is frozen: it and the
    frames since the anchor before it show that anchor's picture (cheap to code: nothing changes); from
    SPREAD_PASS the rest of the GOP with it. A P or B under LATE_QP takes bigger jumps first, until the encode
    before the last. From the fifth encode the QP of every P or B near its slot (LATE_NEAR) rises LATE_BUMP a pass as well. A plain b still too big after MAX_PASSES is made all-skip instead (AVC; HEVC: dropped, filler only): nothing refers to it, so
    it shows its references' mean (a dropped one the player replaces with the picture before) for that one frame (jobs 1788/1791: a frozen b 10 bytes over its 180-byte
    slot froze the 234 frames after it)."""
    iv, o, codec = S.ivs[g], S.orig, S.vt["codec"]
    D = list(range(iv["s"], iv["e"]))
    n = len(D)
    rank, ty = frame_types(o, D)
    slot = [o.sizes[i] for i in D]
    anchors = sorted(r for r in ty if ty[r] in "IP")
    with S.lock:
        seed, model = dict(S.qp_seed), dict(getattr(S, "qp_model", None) or {})
        fl = dict(getattr(S, "floor51", None) or {})
    sl = {rank[i]: o.sizes[i] for i in D}
    qp = {r: seed.get(ty[r], 24 if codec == AVC else 26) for r in range(n)}
    xb = bool(getattr(S, "extbrc", False) and getattr(S, "qsv", None) and not rank[iv["s"]])  # ExtBRC: AVC without leading pictures
    qp0 = qp
    if getattr(S, "qsv", None):  # qsvenc takes a QP a frame: its slot's size says where to start
        qp = {r: _seed_qp(model.get(ty[r]), sl[r], qp[r]) for r in range(n)}
        qp0 = {r: 51 if _tiny(S, fl, ty[r], sl[r]) else q for r, q in qp.items()}  # the plain CQP table, for a GOP that falls back from ExtBRC
        if xb:  # a first try under the model's QP: only a frame ExtBRC finds too big is recoded to its fill
            lo = XB_HEVC_QPMIN if codec == HEVC else QPMIN
            qp = {r: max(lo, qp[r] - XB_START) if model.get(ty[r]) else lo if codec == HEVC else qp[r] for r in range(n)}
        qp = {r: 51 if _tiny(S, fl, ty[r], sl[r]) else q for r, q in qp.items()}  # no room for anything but an all-skip picture
    tried51 = set()  # ranks coded at QP 51 so far: only these may be frozen
    xp = xp_any = False  # ExtBRC ran this pass / in this GOP
    recodes = 0
    frozen, grey, last, was_over, dropped = {}, set(), {}, set(), set()
    ss, nf, fps, pick = _gop_ss(S, g), n, None, None
    lead = rank[iv["s"]]  # leading pictures: shown before the sync sample (an open GOP's)
    # with leading pictures the IDR must be the keyint-th frame: grey frames ahead of it make the count up, and
    # their access units (and the first IDR, theirs) are dropped
    keyint = max(n - lead, lead + 1) if lead else -1
    pre = (1 if getattr(S, "qsv", None) else keyint - lead) if lead else 0
    if S.vfr:  # each display rank takes the replacement's frame nearest its own time
        T = [c / o.timescale + S.clk + S.voff for c in sorted(o.cts[i] for i in D)]
        fps = S.fr_dec
        ss, pick = T[0] - 0.3 / float(fps), _pick_frames(T, float(fps))
        nf = pick[-1] + 1
    base = os.path.join(S.work, "g%d" % g)
    qpf, es = base + ".qp", base + (".hevc" if codec == HEVC else ".264")
    bf, bps = _longest_run(ty), 2 if S.v["pix_fmt"] == "yuv420p10le" else 1
    gpu, qsv = S.gpu, getattr(S, "qsv", None)  # qsv: qsvenc's (bf, reorder) for the stretch
    fsz0 = S.v.get("w", 0) * S.v.get("h", 0) * 3 // 2 * bps
    pyr = _qsv_mode(n, bf, [rank[i] for i in D]) if gpu and not qsv else None
    if gpu and not qsv and pyr is None:
        raise sx.ToolError("a frame order Quick Sync cannot make")  # the gate refuses these files: not reached
    t0 = time.monotonic()
    t_dec = t_enc = 0.0  # seconds in the GOP's own decode and in qsvenc, for the report
    pad, tight, pas = S.pad if S.share_x else None, False, -1
    snap, tries, nref = None, REFINE_PASSES if xb and not XB_REFINE else 0, 0  # a refinement pass: what the pass before it made, to go back to if a frame went over
    raw, fsz, off, held = None, 0, 0, 0  # qsvenc: the decoded GOP in a file, once; one too big to keep is decoded again each pass
    nalf, npic = None, 0
    if xb and getattr(S, "nal", None) and not shared:  # qsvenc decodes the replacement's own samples: no spool, no ffmpeg
        try:
            got = _cut_nal(S, g, base + ".nal")
        except (OSError, ValueError, IndexError, sx.ToolError):
            got = None
        if got:
            nalf, off, npic = got
            nf, pick = n, None
    if nalf:
        fsz, keep = 0, True
    elif qsv and shared:  # a run's spool, decoded already (_encode_run); this GOP's pictures start at off
        raw, off = shared
        fsz, keep = S.v["w"] * S.v["h"] * 3 // 2 * bps, True
    elif qsv:
        fsz = S.v["w"] * S.v["h"] * 3 // 2 * bps
        keep = nf * fsz <= SPOOL_KEEP
        raw, held = _spool_open(S, nf * fsz, keep)
    try:
        while pas + 1 < HARD_PASSES:
            pas += 1
            xp = False
            try:  # a refinement pass already has a fitting result in snap: a tool failing now must not lose it
                if qsv:
                    want = xb and (pas == 0 or bool(XB_CONT))
                    if nalf and not want:  # plain CQP passes (XB_CONT=0) have no nal= source: this GOP goes on from the spool
                        nalf, off, fsz, keep = None, 0, fsz0, nf * fsz0 <= SPOOL_KEEP
                        raw, held = _spool_open(S, nf * fsz0, keep)
                    if not nalf and not os.path.getsize(raw):
                        t1 = time.monotonic()
                        _spool(_dec_cmd(S, ss, nf, fps, pad, raw), raw, nf, fsz, base + ".err")
                        t_dec += time.monotonic() - t1
                    xp = want  # after the decode: a failed spool decode is no ExtBRC failure
                    rows = _qsv_list(D, rank, ty, qp, _src_map(n, pick, frozen, grey, off), pre)
                    if xp:  # the 5th column: what each picture's access unit may come to
                        rows = ["%s %d\n" % (x.rstrip("\n"), _budget(S, j, slot[j], D[j])) for j, x in enumerate(rows)]
                    with open(qpf, "w") as f:
                        f.writelines(rows)
                    t1 = time.monotonic()
                    cmd = _qsvenc_cmd(S, qpf, es, *qsv, raw or "-", fps)
                    _run_one(_qsvenc_x(S, cmd, nalf, npic) if xp else cmd, base + ".err")
                    t_enc += time.monotonic() - t1
                    if xp:  # the QPs the encoder ended on are the table from here on
                        fr = _read_fr(es + ".fr", n)
                        for j in range(n):
                            qp[rank[D[j]]] = fr[j][1]
                        recodes += sum(x[2] for x in fr)
                        xp_any = True
                    if not keep and raw:
                        open(raw, "w").close()
                else:
                    if gpu:
                        enc = _enc_cmd_gpu(S, _sync_type_qp(qp, ty, frozen), es, bf, pyr)
                    else:
                        with open(qpf, "w") as f:
                            if pre:
                                f.write("0 I 26\n" + "".join("%d P 26\n" % j for j in range(1, pre)))  # all P: no mini-GOP reaches into the GOP
                            f.writelines("%d %s %d\n" % (pre + r, "i" if ty[r] == "I" and r != lead else ty[r], qp[r]) for r in range(n))
                        enc = _enc_cmd(S, qpf, es, bf, lead, keyint, tight)
                    _run_pair(_dec_cmd(S, ss, nf, fps, pad), enc, n, frozen, grey, bps, base + ".err", pick, pre=pre)
                with open(es, "rb") as f:
                    aus = _split_aus(f.read(), codec)
                if len(aus) != pre + n:
                    raise sx.ToolError("%d access units from %d frames" % (len(aus), pre + n))
            except sx.ToolError as e:  # _run_one turns a hang past RUN_S into one
                if snap:
                    pay, sizes, qp, dropped = snap
                    break
                if not xp:
                    raise
                if nalf and ("nal=" in str(e) or "exited 3" in str(e)):  # the decode in qsvenc failed or would hold too many pictures (exit 3): this GOP takes the spool path, ExtBRC still on; any other failure counts at once
                    nalf, off, fsz, keep = None, 0, fsz0, nf * fsz0 <= SPOOL_KEEP  # fsz was 0: the spool's size check needs the real picture size
                    raw, held = _spool_open(S, nf * fsz0, keep)
                    pas -= 1
                    continue
                with S.lock:  # ExtBRC failed (the runtime, the decode, the sidecar): this GOP goes on at plain CQP, the rebuild too after XB_FAILS
                    S.xb_fail = getattr(S, "xb_fail", 0) + 1
                    S.extbrc_why = str(e)[:200]
                    if S.xb_fail >= XB_FAILS:
                        S.extbrc = False
                if not xp_any:  # no ExtBRC pass of this GOP finished: qp holds ExtBRC's start QPs (HEVC: the floor), so plain CQP starts from the model's
                    qp = dict(qp0)
                xb, xp_any, tries, pas = False, False, 0, pas - 1
                continue
            if pre and qsv:  # the grey IDR's access unit is dropped, its sets kept for the GOP's IDR
                aus = _radl_fix([(aus[0][0], aus[1][1], aus[1][2])] + aus[2:], [rank[i] for i in D], lead)
            if pas == 0 and gpu:  # no CPU decode to read the order back: the pictures' kinds
                why = _gpu_aus_why(aus, codec, [ty[rank[i]] for i in D], *(([rank[i] for i in D], qsv[1]) if qsv else ()))
                if why:  # what the SPS says follows from the original's order alone: every try and every release ends the same
                    raise (sx.OrigRefuse if "the encode's SPS" in why else sx.ToolError)(why)
            elif pas == 0:
                seq = _display_seq(es, aus)
                if len(seq) != pre + n or [rank[D[j - pre]] if 0 <= j - pre < n else -1 for j in seq[pre:]] != list(range(n)):
                    raise sx.ToolError("the encode's frame order is not the original's (%s against %s)" % (
                        [j - pre for j in seq[pre:pre + 8]], [rank[D[j]] for j in range(min(n, 8))]) + " pre=%d lead=%d keyint=%d types=%s" % (
                        pre, lead, keyint, [_ps_type(codec, a[1][0]) for a in aus[max(0, pre - 3):pre + 8]]))
            if pre and not qsv:  # the GOP is what follows the grey ones: its IDR_W_RADL, the RADL pictures, the rest, under the first IDR's sets
                if not aus[pre][1] or _ps_type(codec, aus[pre][1][0]) != 19:
                    raise sx.ToolError("the encode's IDR is not where the grey frames end")
                aus = [(aus[0][0], aus[pre][1], aus[pre][2])] + aus[pre + 1:]
            same = aus[0][0] == S.orig_ps  # our sets are the original's: nothing in band, no id changed
            ids = None if same or not S.share_x else _share_ids(S, aus[0][0], pad)
            if pad and not ids:  # padded for a share the SPS refused: the pass again at the picture's own size, our own sets
                pad = None
                with S.lock:
                    S.pad = None
                pas -= 1
                continue
            ids_j = ids or S.pid
            used, sent, taken = {}, [], None  # AVC: the copies of our PPS that _close_gap's samples name, our sets as sent, the PPS ids no copy may have
            if codec == AVC:
                sent = list(sx.split_nals(sx.set_ids(codec, sx.length_prefixed(aus[0][0], 4), 4, None if same else ids_j), 4))
                taken = None if same else sx.ps_ids(codec, [*S.orig_ps, *sent])[2]

            def sample(j, ps, nals):
                body = sx.length_prefixed(nals, 4) if same else sx.set_ids(codec, sx.length_prefixed(nals, 4), 4, ids_j)
                if j == 0 and not same:  # our sets under ids the original's never use (shared: only our PPS, at its SPS)
                    body = (b"" if ids else S.keep_ps) + sx.set_ids(codec, sx.length_prefixed(ps, 4), 4, ids_j) + (
                        sx.length_prefixed([x for _q, x in used.values()], 4)) + body
                if getattr(S, "meta", None):  # what the donor cannot give: the original's last HDR10+ SEI / RPU, repeated
                    body = sx.add_meta(body, 4, S.meta)
                if getattr(S, "rpus", None):  # the donor's own HDR10+ SEI and Dolby Vision RPU of the picture shown at this sample's time
                    body = sx.add_meta(body, 4, S.rpus[D[j]])
                return body

            def closed(j, body):  # shortcut: AVC only; HEVC needs its own way to a byte more or less, when a GOP is seen to fail on a gap
                if codec != AVC:
                    return body
                # a new copy of our PPS goes in the first sample: only where that has room for it (its length, an id and a QP some bytes
                # longer), or a higher QP can still make some; else this one is skipped or frozen, which costs less than the GOP
                new = 8 + max((len(x) for x in sent if x[0] & 0x1F == 8), default=0)
                full = raw0 + sum(4 + len(x) for _q, x in used.values()) + new > slot[0] - FILL_MIN[codec]
                # a P at QP 51 or frozen has no other way out: the first picture may still be raised for it in the passes left
                r = rank[D[j]]
                end = MAX_PASSES if ty[r] == "b" or qp[r] < 51 else HARD_PASSES - 1
                return _close_gap(body, slot[j], sent, used, None if j == 0 or full and (qp[rank[D[0]]] >= 51 or pas + 1 >= end) else taken)

            def settle():  # the samples' sizes once the small gaps are closed; the PPS copies that took go in the first sample
                if codec == AVC:
                    pay[1:] = [closed(j, pay[j]) for j in range(1, n)]
                    pay[0] = closed(0, sample(0, *aus[0][:2]))
                return [len(b) for b in pay]

            def skipped(j):  # a plain b given up: AVC codes it all-skip, a picture of its own; nothing (filler only) for HEVC, or where even that is too big
                if codec != AVC:
                    return b""
                try:
                    body = closed(j, sample(j, aus[j][0], [_skip_nal(aus[0][0], aus[j][1], S.v["w"], S.v["h"])]))
                except sx.ToolError:  # more than one slice, no sets: as before the all-skip picture existed
                    return b""
                return body if len(body) == slot[j] or len(body) <= slot[j] - FILL_MIN[codec] else b""

            pay = [sample(j, ps, nals) for j, (ps, nals, _p) in enumerate(aus)]
            raw0 = len(pay[0])
            for j in range(n):
                if rank[D[j]] in dropped:  # nothing refers to a plain b: its slot holds a skipped picture instead
                    pay[j] = skipped(j)
            sizes = [len(b) for b in pay]
            if qsv:  # what this pass coded at QP 51 (the table holds this pass's QPs): tried there, and the floor of its type
                for j in range(n):
                    r = rank[D[j]]
                    if qp[r] >= 51:
                        tried51.add(r)
                        if sizes[j] and r not in dropped and (ty[r] not in fl or sizes[j] < fl[ty[r]]):
                            fl[ty[r]] = sizes[j]
            sizes = settle()
            over = [j for j in range(n) if sizes[j] and sizes[j] != slot[j] and sizes[j] > slot[j] - FILL_MIN[codec]]
            if over and snap:
                pay, sizes, qp, dropped = snap
                break
            if pas == HARD_PASSES - 1:
                for j in over:
                    if ty[rank[D[j]]] == "b":
                        pay[j] = skipped(j)
                        dropped.add(rank[D[j]])
                sizes = settle()
                over = [j for j in range(n) if sizes[j] and sizes[j] != slot[j] and sizes[j] > slot[j] - FILL_MIN[codec]]  # an exact fit fits
            if not over:
                nref += snap is not None
                snap = None
                skip = set(frozen) | grey | dropped | was_over  # a frozen or skipped picture has no QP to lower; a frame that was over swings back
                low = [j for j in range(n) if qsv and 0 < sizes[j] < REFINE_LOW * slot[j] and qp[rank[D[j]]] > 10 and rank[D[j]] not in skip]
                dur = n / float(S.fr_r)
                if low and tries < REFINE_PASSES and pas + 2 < HARD_PASSES and side * dur / REFINE_X >= (time.monotonic() - t0) * (pas + 2) / (pas + 1):
                    tries += 1
                    snap = (list(pay), list(sizes), dict(qp), set(dropped))
                    for j in low:
                        qp[rank[D[j]]] = max(10, qp[rank[D[j]]] + min(-1, round(_qp_step(sizes[j], slot[j]) / 2)))
                    continue
                break
            if pas == HARD_PASSES - 1:
                raise sx.ToolError("%d frames still bigger than their slots after %d encodes: %s" % (
                    len(over), HARD_PASSES, " ".join("%s%d:%d>%d@%d%s" % (ty[rank[D[j]]], rank[D[j]], sizes[j], slot[j],
                                                                         qp[rank[D[j]]], "f" if rank[D[j]] in frozen else "")
                                                     for j in over[:6])))
            tight = tight or pas + 2 >= HARD_PASSES or any(qp[rank[D[j]]] >= 51 or rank[D[j]] in frozen for j in over)
            if xp:  # ExtBRC has done what a QP raise can: a frame over at 51 is stuck at once
                last = {j: sizes[j] for j in over if qp[rank[D[j]]] >= 51}
            for j in over:
                r = rank[D[j]]
                stuck = j in last and sizes[j] > 0.97 * last[j]
                if qsv and qp[r] < 51 and _tiny(S, fl, ty[r], slot[j]):
                    qp[r] = 51  # no QP under 51 fits it, and what refers to it needs the same
                    for x in range(r + 1, n):
                        if _tiny(S, fl, ty[x], sl[x]):
                            qp[x] = 51
                    continue
                if ty[r] == "I":
                    if qp[r] >= 51:
                        grey.add(r)
                    qp[r] = 51 if stuck else min(51, qp[r] + max(1, math.ceil(_qp_step(sizes[j], slot[j]))))
                elif r < lead and (pas + 1 >= MAX_PASSES or (stuck and qp[r] >= 51)):
                    grey.add(r)  # a leading picture has no anchor before it to copy: flat grey costs nothing
                    qp[r] = 51
                elif ty[r] == "b" and (pas + 1 >= MAX_PASSES or r in frozen or (stuck and qp[r] >= 51)):
                    dropped.add(r)
                    qp[r] = 51  # its bytes are thrown away: the cheapest encode
                elif qp[r] < 51 and r not in tried51 and pas + 2 < HARD_PASSES and (
                        (pas + 1 >= MAX_PASSES and qp[r] >= LATE_QP) or (stuck and qp[r] >= 51)):
                    qp[r] = 51  # never frozen before 51 has been tried: a frame at 51 is often small enough
                elif (pas + 1 >= MAX_PASSES and qp[r] >= LATE_QP) or pas + 2 >= HARD_PASSES or (stuck and qp[r] >= 51):
                    a0 = max(x for x in anchors if x < r)
                    for x in range(a0 + 1, n if pas + 1 >= SPREAD_PASS else r + 1):
                        if x > r and x not in tried51 and x not in frozen and pas + 2 < HARD_PASSES:
                            qp[x] = 51  # the spread takes frames not yet over: they get QP 51 first, the freeze only if that is not enough
                            continue
                        frozen.setdefault(x, a0)
                        qp[x] = 51  # a low QP spends bytes refining the anchor's picture; at 51 the copy is all skip
                else:
                    # stuck: its references moved in the same pass and ate a 1-step raise (job 1569: P 6424 -> 6413 at +1,
                    # then frozen); a bigger jump looks better than a frozen frame, which only comes once passes run out
                    step = max(1, math.ceil(_qp_step(sizes[j], slot[j])))
                    qp[r] = min(51, qp[r] + (max(3, 2 * step) if stuck or pas + 1 >= MAX_PASSES else step))
            late = pas + 2 >= MAX_PASSES
            over_p = [rank[D[j]] for j in over if ty[rank[D[j]]] == "P"]
            copied = set(frozen.values())
            chained = set()
            if over_p and not xp:
                # later anchors refer back through this P: each grows next pass, one per pass, until passes run out
                # (job 1574: P38, P42, P45, P48, P52, P56 each over at their first QP 24, then 37 frames frozen); late too,
                # where the near-slot raise below missed them (lab 1853: anchors under 80% of their slot rippled over, 184 frozen)
                hit = {rank[D[j]] for j in over}
                for x in anchors:
                    if x > min(over_p) and x not in hit and x not in frozen and not (late and x in copied):
                        qp[x] = min(51, qp[x] + (LATE_BUMP if late else 1))
                        chained.add(x)
            was_over.update(rank[D[j]] for j in over)
            for j in set(range(n)) - set(over):
                r = rank[D[j]]
                if r in frozen:
                    continue
                if xp:  # ExtBRC fitted it in this pass, and fits it again whatever its references became
                    continue
                if late:  # never lowered: a lowered frame swings back over, and its raise ripples like any other
                    if r not in chained and ty[r] != "I" and r not in copied and sizes[j] >= LATE_NEAR * slot[j]:
                        qp[r] = min(51, qp[r] + LATE_BUMP)
                # never lower a frame that has been too big: it swings back over (job 1572: P11 23->26->23, over at 23 three times)
                elif sizes[j] < 0.5 * slot[j] and r not in was_over:
                    qp[r] = max(10, qp[r] + round(_qp_step(sizes[j], slot[j]) / 2))
            last = {j: sizes[j] for j in over}  # stuck: over again and no 3% smaller for the higher QP
    finally:
        for x in (qpf, es, es + ".fr", base + ".nal", base + ".err"):
            sx._rm_quiet(x)
        if raw and not shared:
            _spool_close(raw, held)
    out = [b + (_filler(codec, slot[j] - len(b)) if len(b) != slot[j] else b"") for j, b in enumerate(pay)]
    if [len(b) for b in out] != slot:
        raise sx.ToolError("a rebuilt sample missed its slot")
    with S.lock:
        if codec == HEVC:
            S.sps_shared = (same or bool(ids)) and S.sps_shared is not False
        if qsv:
            fs = S.__dict__.setdefault("floor51", {})
            for t, v in fl.items():
                fs[t] = min(v, fs.get(t, v))
        for t in "IPBb":
            q = sorted(qp[r] for r in range(n) if ty[r] == t and r not in frozen)
            if q:
                S.qp_seed[t] = q[len(q) // 2]
        if qsv and hasattr(S, "qp_model"):
            jr = {rank[D[j]]: j for j in range(n)}
            for t in "IPBb":
                rs = [r for r in range(n) if ty[r] == t and r not in frozen and r not in dropped and r not in grey]
                m = _fit_qp([(sl[r], qp[r]) for r in rs], 2 if xp_any else pas + 1 - tries, max((sizes[jr[r]] / sl[r] for r in rs), default=1.0),
                            XB_SEED_Q if xp_any else None)
                if m:
                    S.qp_model[t] = m
    return out, {"gop": g, "frames": n, "passes": pas + 1, "frozen": len(frozen), "refined": nref, "dropped": sizes.count(0), "skipped": len(dropped) - sizes.count(0), "grey": bool(grey),
                 "qp": [min(qp.values()), max(qp.values())], "fill": round(sum(sizes) / sum(slot), 3), "tight": tight,
                 "wall_s": round(time.monotonic() - t0, 1),
                 "dec_s": round(t_dec, 1), "enc_s": round(t_enc, 1), "extbrc": int(xp_any), "recodes": recodes, "nal": int(bool(nalf))}


def _share_ids(S, ps, pad=None):
    """ids that point our encode's PPS at the original's SPS, or None (our own sets then go in band, as before).
    pad: our pictures were padded to the original's coded size, each where the original's crop shows it"""
    try:
        nsps = [n for n in ps if _ps_type(HEVC, n) == SPS[HEVC]]
        nf = sx.hevc_sps_fields(nsps[0]) if len(nsps) == 1 else {"stop": "%d SPSs" % len(nsps)}
        if pad and nf.get("conf_win") == (0, 0, 0, 0):
            nf = dict(nf, conf_win=S.of["conf_win"])  # the crop is the SPS's alone: our slices decode the same under it
        ids, why = sx.share_ids(S.of, nf, S.share_ref, HEVC, S.orig_ps, S.pid)
        if not why:
            sx.set_ids(HEVC, sx.length_prefixed(ps, 4), 4, ids)  # our sets can be pointed at it
            return ids
        S.share_why = why
    except (sx.ToolError, IndexError, ValueError) as e:
        S.share_why = ["%s: %s" % (type(e).__name__, e)]
    return None


def _share_pad(of, w, h):
    """(width, height, x, y): our w x h pictures padded for an original coded bigger than it shows, its SPS cropping the
    rest (627818a3: 1280x736, the bottom 16 rows cropped); None where libx265 codes the original's size itself"""
    if of.get("stop") or of.get("chroma_format_idc") != 1:
        return None
    cu, (left, right, top, bottom) = 1 << of["log2_min_cb"], of["conf_win"]
    if (of["width"] - 2 * (left + right), of["height"] - 2 * (top + bottom)) != (w, h) or (
            of["width"], of["height"]) == (-(-w // cu) * cu, -(-h // cu) * cu):
        return None
    return of["width"], of["height"], 2 * left, 2 * top


def plan(a, rep, work):
    """everything the GOPs of one live rebuild of an MP4 share: the alignment to the replacement, the encoder
    flags and parameter sets, the GOPs and chunks. No picture is encoded here."""
    orig = Mp4Layout(a.orig)
    try:
        return _plan(orig, a, rep, work)
    except BaseException:
        orig.f.close()
        raise


def hdr_samples(path, lo, hi):
    """(track, NAL length size, [(offset, size, display ticks)]) of an HEVC MP4's video samples inside [lo, hi) for
    subkeep.Mp4HdrTap; None for any other video codec"""
    m = Mp4Layout(path)
    try:
        vt = m.tracks[m.vtrack]
        if vt["codec"] != HEVC:
            return None
        i, j = bisect.bisect_left(m.offs, lo), bisect.bisect_left(m.offs, hi)
        return m.vtrack, sx.parse_cp(HEVC, vt["private"])["nal_len"], [(m.offs[k], m.sizes[k], m.cts[k]) for k in range(i, j)]
    finally:
        m.f.close()


def _donor_meta(orig, vt, v, rv, repl, ia, ib, clk, voff, A, B=None, hdrm=None):
    """(meta, {sample index: [donor's HDR10+ SEI, RPU]} of the stretch's pictures by display time or None). A profile 5
    original refuses without every RPU (its colours come from them); profile 8 / HDR10+ keep what the donor can give,
    and a kind it cannot give stays in meta: the original's last before byte A, repeated on every rebuilt picture"""
    p5 = vt.get("dv") == (5, 0) and vt["codec"] == HEVC
    if vt["codec"] != HEVC or not (vt.get("dv") or v["hdr"]["hdr10plus"]):
        return [], None
    meta = sx.own_meta(orig, orig.vcues(), orig.vtrack, A, 4, B=B)
    D = range(ia, ib)
    want = {i: orig.cts[i] / orig.timescale + clk + voff for i in D}
    if p5 and (v.get("pre_vf") or v.get("post_vf") or v.get("fit")):
        raise sx.Refuse("a profile 5 picture takes no filter: it would change the IPT samples")
    try:
        rm = sx.MkvLayout(repl)
    except sx.Unsupported:
        rm = None
        try:  # an MP4 donor: its samples carry the NALs too, at ffmpeg's clock
            rm = Mp4Layout(repl)
        except (sx.Unsupported, ValueError, struct.error, TypeError, IndexError, OSError):
            rm = None
        if rm is not None:
            try:
                rm.shift = round(_clock(repl, rm, 0) * rm.timescale)
            except sx.Refuse:
                rm.f.close()
                rm = None
    try:
        if p5:
            return [x for x in meta if not sx._is_rpu(x)], {k: [x] for k, x in sx.donor_rpus(rm, want).items()}
        # the original's own NALs by sample (display ticks); the donor's and the repeat only for a kind it lacks
        return sx.donor_meta(vt, v, rv, rm, want, meta, v["hdr"]["hdr10plus"],
                             kept=sx.kept_meta(hdrm, orig.vtrack, {i: orig.cts[i] for i in D}))
    finally:
        if rm is not None:
            rm.f.close()


SEAM_AUDIO_PAD_S, SEAM_AUDIO_MAX_S, SEAM_NEAR_S = 0.25, 5.0, 30.0


def seam_audio_reach(orig, at, to, tA, tB, clock=None):
    """(reach_a, reach_b) seconds: how far audio stored inside the lost stretch [at, to) lies before the head seam's video
    time tA and after the tail seam's tB (media times, every sound track the first one included, rebuildable or not). The
    stub reads that audio as zeros, so the plan's reads of the original's sound must keep that far from the seams.
    clock(track, sample) = the track's ffmpeg clock minus the video's, so both sides are compared on ffmpeg's clock."""
    ra = rb = 0.0
    for t in list(orig.atracks.values()) + ([orig.araw] if getattr(orig, "araw", None) else []):
        sc, dts, offs = t["timescale"], t["dts"], t["offs"]
        dc = None
        for seam in (tA, tB):
            i0 = bisect.bisect_left(dts, (seam - SEAM_NEAR_S) * sc)
            i1 = bisect.bisect_right(dts, (seam + SEAM_NEAR_S) * sc)
            for i in range(i0, i1):
                if at <= offs[i] < to:
                    if dc is None:
                        dc = clock(t, i) if clock else 0.0
                    if seam == tB:
                        rb = max(rb, dc + (dts[i] + t["spf_ticks"]) / sc - tB)
                    elif dts[i] / sc + dc < tA:
                        ra = max(ra, tA - dts[i] / sc - dc)
    return ra, rb


def seam_margins(reach_a, reach_b, rep):
    """(pre, post): seconds before the head seam and after the tail seam that the original's sound is not read in"""
    pre, post = max(2.0, reach_a + SEAM_AUDIO_PAD_S), max(0.5, reach_b + SEAM_AUDIO_PAD_S)
    rep["seam_audio"] = {"pre_s": round(pre, 3), "post_s": round(post, 3), "reach_a_s": round(reach_a, 3), "reach_b_s": round(reach_b, 3)}
    if max(pre, post) > SEAM_AUDIO_MAX_S:  # the live path makes only 95 s before and 30 s after the gap local
        rep.setdefault("warnings", []).append("audio is stored up to %.1f s from its video: part of the sound the match reads is "
                                              "missing" % max(reach_a, reach_b))
        pre, post = min(pre, SEAM_AUDIO_MAX_S), min(post, SEAM_AUDIO_MAX_S)  # find_offset refuses a match it cannot trust
    return pre, post


def _plan(orig, a, rep, work):
    vt = orig.tracks[orig.vtrack]
    codec, ts = vt["codec"], orig.timescale
    if codec not in (AVC, HEVC):
        raise sx.Unsupported("video codec %s" % codec)
    if getattr(a, "at", None) is None:
        raise sx.Unsupported("an mp4 is rebuilt only by byte range")
    gpu = not sx.cpu_encode()  # then Quick Sync takes the x264/x265 programs' place
    if gpu and (why := (None if sx.hw_dec() else "no GPU decode (TIERING_QSV, TIERING_HWDEC)") or sx._mkv_gpu_blocker(vt, only_qsv=True)):
        raise sx.OrigRefuse(why)  # the gate asked this already; the GPU may have gone since
    kept = getattr(a, "subs", None)
    if not isinstance(kept, subkeep.Kept) or not kept.lo <= a.at < a.to <= kept.hi:
        raise sx.OrigRefuse("the offload kept no bytes beside the video for this stretch")
    ia, ib = orig.index_at(a.at), orig.index_at(a.to)
    if ia not in orig.unitset or ib not in orig.unitset or ib <= ia:
        raise sx.OrigRefuse("the stretch does not run from one sync sample to a later one")
    k0, k1 = bisect.bisect_left(orig.sync, ia), bisect.bisect_left(orig.sync, ib)
    for k in range(k0, k1):
        why = _gop_why(orig, k, nal=False) or (_gpu_gop_why(orig, k) if gpu else None)
        if why:
            raise sx.OrigRefuse(why)
    os.makedirs(work, exist_ok=True)
    src, repl = a.orig, a.repl
    clk = _clock(src, orig, ia)
    cA, cB = orig.cts[ia] / ts + clk, orig.cts[ib] / ts + clk
    gap_s = cB - cA
    rep.update({"result": "running", "A": a.at, "B": a.to, "gap_seconds": round(gap_s, 3), "container": "mp4",
                "gops": k1 - k0})
    rstreams = sx.ffprobe_json(repl, "-show_streams").get("streams", [])
    def aclk(t, i):  # the sound track's clock against the video's; the video's own when ffprobe cannot name the sample
        try:
            t["clk"] = mp4audio.audio_clock(src, t, i)
        except sx.Refuse:
            return 0.0
        return t["clk"] - clk
    pre, post = seam_margins(*seam_audio_reach(orig, a.at, a.to, orig.cts[ia] / ts, orig.cts[ib] / ts, aclk), rep)
    tail = min(20.0, orig.duration / ts + clk - cB - post - 0.5)
    off = sx.find_offset(src, repl, cA, cB, tail, rep, pre, post)
    voff, vmargin = sx.video_align(src, repl, sx.clear_end(cA), off, big=vt["w"] > sx.GPU_SHRINK_W)
    rep["video_align"] = {"offset_s": None if voff is None else round(voff, 4), "margin": round(vmargin, 3),
                          "audio_minus_video_ms": None if voff is None else round((off - voff) * 1000, 1)}
    if voff is None or abs(voff - off) > 0.25:
        rep.setdefault("warnings", []).append("video alignment unusable; using the audio offset for video")
        voff = off
    if cA + off < 0:
        raise sx.Refuse("replacement starts after the gap start")
    ostreams = sx.ffprobe_json(src, "-show_streams").get("streams", [])
    ovs = next((x for x in ostreams if x.get("codec_type") == "video"), {})
    rv = next((x for x in rstreams if x.get("codec_type") == "video"), {})
    pf = ovs.get("pix_fmt", "yuv420p")
    if pf not in ("yuv420p", "yuv420p10le"):
        raise sx.Unsupported("pixel format %s" % pf)  # shortcut: yuvj420p (full-range H.264) too; map it if one turns up
    fps = sx.std_fps(sx.mean_period(orig.cts[ia:ib], orig.scale)) or sx.rate_of(ovs.get("r_frame_rate")) or Fraction(24)
    v = dict(enc="x265" if codec == HEVC else "x264", w=vt["w"], h=vt["h"], fps=fps, pix_fmt=pf,
             primaries=ovs.get("color_primaries"), trc=ovs.get("color_transfer"), space=ovs.get("color_space"),
             range=ovs.get("color_range"), donor=sx.donor_tags(ovs, rv), sar=ovs.get("sample_aspect_ratio"), hdr=sx.hdr_meta(src), x264=[], x265=[], preset=None)
    v.update(sx.donor_fit(src, repl, cA, voff, (vt["w"], vt["h"]), ovs, rv, rep))
    if gpu:
        v["enc"] = "hevc_qsv" if codec == HEVC else "h264_qsv"
        why = _donor_gpu_why(rv)
        if why:
            raise sx.Refuse(why)
        if not sx.tag_gap(v)[1]:  # a donor of another matrix or range is decoded by swscale: no GPU form needed
            sx.gpu_video_filter(v, sx.qsv_pix_fmt(pf))  # Refuse here, not mid-encode, for a donor filter with no GPU form
    if ovs.get("color_transfer") and rv.get("color_transfer") != ovs.get("color_transfer") and not (
            rep.get("donor") or {}).get("tonemap"):
        rep.setdefault("warnings", []).append("replacement transfer %s differs from the original's %s" % (
            rv.get("color_transfer"), ovs.get("color_transfer")))
    fr_r = float(sx.rate_of(rv.get("avg_frame_rate")) or sx.rate_of(rv.get("r_frame_rate")) or 24)
    vfr = _is_vfr(orig)
    try:
        fr_dec = sx.rate_of(rv.get("r_frame_rate"))
    except (ValueError, ZeroDivisionError):
        fr_dec = Fraction(0)
    if not 0 < fr_dec <= 120:
        fr_dec = fps
    # how the original goes on at B: an IDR, or a CRA marked BLA (its sample's NAL header patched in place)
    n = len(orig.offs)
    after_v = [(orig.cts[i], orig._read(orig.offs[i], orig.sizes[i])) for i in range(ib, min(ib + 1 + MAX_HELD + 16, n))]
    dropped, kept_lead, bpatch, why = sx.junction_at_b(codec, 4, after_v)
    if why:
        raise sx.JoinRefuse(why)  # not an IDR (a non-IDR I may have pictures after it that refer to ones before it): the live stitch moves the end on to a later one
    why = _held_why(orig, len(dropped))
    if not why and kept_lead and min(kept_lead) <= max(orig.cts[ia:ib]):
        why = "leading pictures after the stretch show before rebuilt ones"
    if why:
        raise sx.OrigRefuse(why)
    vt = sx.stretch_ps(orig, vt, orig.offs[ia], after_v[0][1] if after_v else b"")
    ps = [x for x in sx.parse_cp(codec, vt["private"])["nals"] if x]
    sps = next(x for x in ps if _ps_type(codec, x) == SPS[codec])
    of, share_x = {"stop": "not HEVC"}, []
    if codec == HEVC and not gpu:  # shortcut: Quick Sync writes its own SPS, so Plex's GPU transcode stops at it; sharing the original's needs qsv_may_share
        try:
            of = sx.hevc_sps_fields(sps)
            # the frame order is the original's: our bframes and b-pyramid stay, and _share_ids checks the SPS they make
            share_x = [p for p in sx.x265_match(of)[0] if p.split("=")[0] not in ("bframes", "b-pyramid")]
        except (IndexError, ValueError):
            pass
    syncs = orig.sync[k0:k1 + 1]
    ivs = [dict(pos=orig.offs[s], end_pos=orig.offs[e], t=orig.cts[s], end_t=orig.cts[e], s=s, e=e)
           for s, e in zip(syncs, syncs[1:])]
    chunks = [dict(i0=i0, i1=i1) for i0, i1 in sx.chunk_ranges([(x["end_t"] - x["t"]) / ts for x in ivs], CHUNK_S)]
    vtn = vt["number"]
    meta, rpus = _donor_meta(orig, vt, v, rv, repl, ia, ib, clk, voff, a.at, a.to, getattr(a, "hdrm", None))
    got = meta + [x for p in (rpus or {}).values() for x in p]
    hd = v["hdr"]
    loses = sx.loses_text(1, vt, None, v, dict(hd, dv=bool(hd["dv"]) and not any(sx._is_rpu(x) for x in got),
                                               hdr10plus=hd["hdr10plus"] and not any(sx._is_hdr10plus_sei(x) for x in got)))
    qsv = None
    if gpu and shutil.which("qsvenc"):  # one SPS for the stretch: its longest B run and its deepest reorder
        fts = [(frame_types(orig, list(range(x["s"], x["e"]))), x) for x in ivs]
        qsv = (max(_longest_run(ty) for (_r, ty), _x in fts),
               max(_reorder([rank[i] for i in range(x["s"], x["e"])]) for (rank, _t), x in fts))
    nal = None
    if qsv and EXTBRC != "off" and _xb_auto(codec, pf):
        nal, why = _nal_plan(repl, rv, v, vfr, vt, cA, voff, rep)
        if not nal:
            rep["extbrc_why"] = "spool: " + why
    try:  # a refusal from here on must not leave the replacement's file open (release only closes what reached S)
        daud = mp4audio.donor_streams(orig.atracks, rstreams, ostreams) if kept.hashes else {}
        for t in orig.atracks.values():  # sound of codecs mp4audio makes was punched with a hash each
            i0, i1 = bisect.bisect_left(t["offs"], a.at), bisect.bisect_left(t["offs"], a.to)
            i = next((i for i in range(i0, i1) if t["offs"][i] in kept.hashes), None)  # HE-AAC leaves samples under fdkaac's floor local
            if i is not None:
                t["clk"] = mp4audio.audio_clock(src, t, i)
        return SimpleNamespace(
            donor_audio=daud, voff_a=off, src=src, odur=orig.duration / ts + clk,
            mp4=True, gpu=gpu, qsv=qsv, extbrc=bool(qsv) and EXTBRC != "off" and (EXTBRC == "on" or _xb_auto(codec, pf)), floor51={}, nal=nal, a=a, rep=rep, work=work, orig=orig, vt=vt, vtn=vtn, A=a.at, B=a.to, cA=cA, cB=cB, clk=clk, lpre=pre - 1.5, post=post,
            gap_s=gap_s, nxt=(orig.offs[ib], orig.offs[ib] + orig.sizes[ib]), after_v=after_v, bpatch=bpatch, ivs=ivs,
            chunks=chunks, nal_len=4, copy_video=False, enc=v["enc"], v=v, voff=voff, fr_r=fr_r, vfr=vfr, fr_dec=fr_dec, kept=kept, repl=repl,
            preset=PRESET[codec], flags=[] if gpu else _flags(codec, v, sps, ovs), keep_ps=sx.length_prefixed(ps, 4), orig_ps=ps, of=of, share_x=share_x, sps_shared=None, meta=meta, rpus=rpus,
            pad=_share_pad(of, vt["w"], vt["h"]) if share_x else None,
            share_ref=next((int(p[4:]) for p in share_x if p.startswith("ref=")), None),
            pid=sx.pick_ps_ids(codec, ps), qp_seed={}, qp_model={}, pilot=False, lock=threading.Lock(), placed_v=[],
            strat={vtn: {"track": vtn, "type": "video", "codec": codec, "strategy": "encode", "notes": [], "loses": loses}})
    except BaseException:
        if nal:
            nal.lay.f.close()
        raise


def _runs(S, gs):
    """gs in groups that share one decode: qsvenc names its pictures by index, so GOPs whose pictures follow one another at the
    stream's rate read one spool (an ffmpeg start-up and seek a GOP was most of the rebuild's CPU)"""
    if not getattr(S, "qsv", None) or S.vfr or getattr(S, "nal", None):  # nal=: each GOP decodes its own part of the replacement
        return [[g] for g in gs]
    fsz, fps, runs = S.v["w"] * S.v["h"] * 3 // 2 * (2 if S.v["pix_fmt"] == "yuv420p10le" else 1), float(S.v["fps"]), []
    for g in gs:
        n, ss = S.ivs[g]["e"] - S.ivs[g]["s"], _gop_ss(S, g)
        if runs:
            m = sum(S.ivs[x]["e"] - S.ivs[x]["s"] for x in runs[-1])
            if abs(ss - _gop_ss(S, runs[-1][0]) - m / fps) < 0.01 / fps and (m + n) * fsz <= RUN_BYTES:
                runs[-1].append(g)
                continue
        runs.append([g])
    return runs


def _encode_run(S, gs, side=JOBS):
    """[_encode_gop's result of each g]: one decode of all their pictures into one spool, every GOP's passes read from it"""
    if len(gs) == 1:
        return [_encode_gop(S, gs[0], side=side)]
    ns = [S.ivs[g]["e"] - S.ivs[g]["s"] for g in gs]
    nf, fsz = sum(ns), S.v["w"] * S.v["h"] * 3 // 2 * (2 if S.v["pix_fmt"] == "yuv420p10le" else 1)
    raw, held = _spool_open(S, nf * fsz)
    err = os.path.join(S.work, "r%d.err" % gs[0])
    try:
        t1 = time.monotonic()
        _spool(_dec_cmd(S, _gop_ss(S, gs[0]), nf, None, None, raw), raw, nf, fsz, err)
        t_dec = (time.monotonic() - t1) / len(gs)
        out = [_encode_gop(S, g, (raw, sum(ns[:k])), side) for k, g in enumerate(gs)]
        for _pay, r in out:
            r["dec_s"] = round(r["dec_s"] + t_dec, 1)
        return out
    finally:
        _spool_close(raw, held)
        sx._rm_quiet(err)


def _piece_times(S, got, sp0, pilot, runs, audio, join, enc_wall, audio_wait=0.0):
    """S.piece_times of the piece just built, and its encode wall on S.clock (what the log's "encodes" shows); never raises"""
    try:
        clk = getattr(S, "clock", None)
        if clk is None:
            S.clock = clk = {"enc_wall": 0.0}
        clk["enc_wall"] = clk.get("enc_wall", 0.0) + enc_wall  # build_chunk runs one piece at a time per S
        sp = getattr(S, "spools", None) or {}
        worst = max((r for _p, r in got), key=lambda r: r.get("wall_s", 0), default=None)
        S.piece_times = {"pilot": pilot, "runs": runs, "audio": audio, "audio_wait": audio_wait, "join": join,
                         "shm": sp.get("shm", 0) - sp0.get("shm", 0), "disk": sp.get("disk", 0) - sp0.get("disk", 0),
                         "slowest": worst}
    except Exception:  # noqa: BLE001  # timing never fails a rebuild
        pass


def build_chunk(S, c):
    """(file offset, bytes, per-GOP report) of chunk c: its GOPs encoded into the original's video slots and
    every other byte between them put back from what the offload kept"""
    ch = S.chunks[c]
    gs = range(ch["i0"], ch["i1"])
    runs = _runs(S, gs)
    got = []
    t0 = time.monotonic()
    sp0 = dict(getattr(S, "spools", None) or {})
    t_pilot = 0.0
    if getattr(S, "qsv", None) and not S.pilot and not getattr(S, "extbrc", False):  # nothing learnt yet (ExtBRC: an unseeded GOP costs recodes, not passes): one GOP first, so the others start near their QPs
        S.pilot = True  # once per rebuild, even when that GOP leaves no model (too few frames of a type)
        if len(runs) > 1:
            got = _encode_run(S, runs.pop(0), 1)  # alone: its budget is one GOP's
            t_pilot = time.monotonic() - t0
    side = min(JOBS, len(runs))
    t1 = time.monotonic()
    with cf.ThreadPoolExecutor(JOBS) as ex:
        got += [x for r in ex.map(lambda r: _encode_run(S, r, side), runs) for x in r]
    t2 = time.monotonic()
    lo, hi = S.ivs[ch["i0"]]["pos"], S.ivs[ch["i1"] - 1]["end_pos"]
    w0 = sx.audio_wait_s()
    aud = mp4audio.rebuild(S, lo, hi) if S.kept.hashes else {}
    t3 = time.monotonic()
    out, p = [], lo
    for g, (pay, _r) in zip(gs, got):
        for k, data in zip(range(S.ivs[g]["s"], S.ivs[g]["e"]), pay):
            o = S.orig.offs[k]
            if o > p:
                out.append(S.kept.read(p, o, aud))
            out.append(data)
            p = o + len(data)
    if hi > p:
        out.append(S.kept.read(p, hi, aud))
    blob = b"".join(out)
    if len(blob) != hi - lo:
        raise sx.ToolError("rebuilt chunk is %d bytes, expected %d" % (len(blob), hi - lo))
    _piece_times(S, got, sp0, t_pilot, t2 - t1, t3 - t2, time.monotonic() - t3, t2 - t0, sx.audio_wait_s() - w0)
    return lo, blob, [r for _pay, r in got]
