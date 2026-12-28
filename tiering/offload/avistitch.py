"""The live rebuild of a lost stretch of an AVI holding MPEG-4 Part 2 video (Xvid, DivX); mp4stitch is its pattern.

The idx1 index of the original stays on disk, so every video chunk keeps its offset and size. The rebuild
re-encodes each GOP (keyframe to keyframe) from another release into exactly the original's VOP slots with
vopenc (libavcodec's mpeg4 encoder, picture types and quantizers forced): the same VOP types and the same
frame order, each VOP no bigger than its slot (the quantizer raised until it fits) and padded to it with a
user-data unit. The offload kept every byte of the punched range except the VOP bodies (subkeep.KeepTap): the
first 8 bytes of each VOP (start code, type, time, coded flag) and whatever precedes the first VOP (VOL, user
data) stay, so the chunk's VOP structure (one VOP, or packed: an anchor and the B VOP shown at that chunk's
time, the anchor later shown by a not-coded VOP) is read back from them. Sound and the rest are put back as kept.
"""
from __future__ import annotations

import bisect
import concurrent.futures as cf
import math
import os
import re
import struct
import threading
import time
from fractions import Fraction
from types import SimpleNamespace

from . import avaudio
from . import mp4stitch as m4
from . import stitch as sx
from . import subkeep

MPEG4 = "V_MPEG4/ISO/ASP"
FOURCC = {b"XVID", b"DX50", b"DIVX", b"FMP4", b"MP4V"}
MAX_GOP = 600  # frames; vopenc holds 100000 and one encode of more is too long
MAX_PASSES = 5  # from this encode a VOP still too big goes straight to the top lambda multiplier, then is frozen
SPREAD_PASS = 6  # from this encode an anchor still too big freezes the rest of its GOP
HARD_PASSES = 9  # then a GOP that still does not fit fails
SOFT = (1, 3, 8)  # blur passes of a keyframe still too big at quantizer 31, in turn; then it goes grey
LAMS = (1, 2, 8)  # lambda multipliers of a VOP still too big at quantizer 31, in turn (vopenc takes up to 8)
# rate-distortion block decisions, with a B VOP's plain direct mode and every block without its residual among the
# choices: what a multiplied lambda turns to. No trellis=1: it fits no more and halves the speed.
ENC_RD = ["mbd=2", "mpv_flags=+mv0+skip_rd"]
JOBS = 2
CHUNK_S = 30
QSEED = {"I": 5, "P": 7, "B": 9}
SC_VOP, SC_UDATA = b"\x00\x00\x01\xb6", b"\x00\x00\x01\xb2"
TYPES = "IPBS"  # vop_coding_type 0..3
ZIGZAG = [0, 1, 8, 16, 9, 2, 3, 10, 17, 24, 32, 25, 18, 11, 4, 5, 12, 19, 26, 33, 40, 48, 41, 34, 27, 20, 13, 6, 7,
          14, 21, 28, 35, 42, 49, 56, 57, 50, 43, 36, 29, 22, 15, 23, 30, 37, 44, 51, 58, 59, 52, 45, 38, 31, 39,
          46, 53, 60, 61, 54, 47, 55, 62, 63]


# ---------------------------------------------------------------- bits and headers

class _Bits:
    def __init__(self, b):
        self.v, self.n, self.p = int.from_bytes(b, "big"), len(b) * 8, 0

    def get(self, k):
        if self.p + k > self.n:
            raise ValueError("header cut short")
        self.p += k
        return (self.v >> (self.n - self.p)) & ((1 << k) - 1)


def _tbits(res):
    """bits of vop_time_increment, as libavcodec reads and writes them"""
    return max(1, (res - 1).bit_length())


def vop_head(h, tbits):
    """(vop_coding_type 0-3, modulo_time_base ones, vop_time_increment, vop_coded) from the bytes after a VOP start code"""
    b = _Bits(h)
    ct, m = b.get(2), 0
    while b.get(1):
        m += 1
        if m > 30:
            raise ValueError("modulo_time_base too long")
    if not b.get(1):
        raise ValueError("marker bit missing")
    inc = b.get(tbits)
    if not b.get(1):
        raise ValueError("marker bit missing")
    return ct, m, inc, b.get(1)


def nvop(ct, m, inc, tbits):
    """a not-coded VOP: start code, type, time, vop_coded 0, then stuffing to the byte"""
    s = format(ct, "02b") + "1" * m + "0" + "1" + format(inc & ((1 << tbits) - 1), "0%db" % tbits) + "1" + "0"
    s += "0"
    s += "1" * (-len(s) % 8)
    return SC_VOP + int(s, 2).to_bytes(len(s) // 8, "big")


def pad_vop(b, n, front=False):
    """b grown to n bytes: a user-data unit of 0xFF bytes (never 00 00 01) when 4 bytes fit, else zeros; after the
    VOP, or before it when front (a B VOP must end its chunk's data: libavcodec fails on user data after one)"""
    room = n - len(b)
    if room < 0:
        raise ValueError("a VOP bigger than its slot")
    pad = SC_UDATA + b"\xff" * (room - 4) if room >= 4 else b"\x00" * room
    return pad + b if front else b + pad


def _matrix(b):
    v = []
    for _ in range(64):
        x = b.get(8)
        if not x:
            break
        v.append(x)
    if not v:
        raise ValueError("empty quant matrix")
    v += [v[-1]] * (64 - len(v))
    out = [0] * 64
    for i in range(64):
        out[ZIGZAG[i]] = v[i]  # the stream holds them in zigzag order
    return out


def parse_vol(data):
    """the video object layer header in data as a dict (res, tbits, w, h, quant_type, intra, inter and flags the
    rebuild cannot take: sprite, qpel, interlaced, ...); ValueError when there is none"""
    m = re.search(b"\x00\x00\x01[\x20-\x2f]", data)
    if not m:
        raise ValueError("no VOL header")
    b = _Bits(data[m.end():m.end() + 400])
    d = {}
    b.get(9)  # random_accessible_vol, video_object_type_indication
    ver = 1
    if b.get(1):
        ver = b.get(4)
        b.get(3)
    if b.get(4) == 15:
        b.get(16)
    if b.get(1):  # vol_control_parameters
        b.get(3)
        if b.get(1):
            b.get(79)
    d["shape"] = b.get(2)
    if d["shape"]:
        return d
    b.get(1)
    d["res"] = b.get(16)
    b.get(1)
    d["fixed"] = b.get(1)
    d["finc"] = b.get(_tbits(d["res"])) if d["fixed"] else 0
    d["tbits"] = _tbits(d["res"])
    b.get(1)
    d["w"] = b.get(13)
    b.get(1)
    d["h"] = b.get(13)
    b.get(1)
    d["interlaced"] = b.get(1)
    b.get(1)
    d["sprite"] = b.get(1 if ver == 1 else 2)
    if d["sprite"]:
        return d
    d["not8"] = b.get(1)
    if d["not8"]:
        return d
    d["quant_type"], d["intra"], d["inter"] = b.get(1), None, None
    if d["quant_type"]:
        if b.get(1):
            d["intra"] = _matrix(b)
        if b.get(1):
            d["inter"] = _matrix(b)
    d["qpel"] = b.get(1) if ver != 1 else 0
    d["cplx"] = 1 - b.get(1)
    if d["cplx"]:
        return d
    d["resync"] = 1 - b.get(1)
    d["dp"] = b.get(1)
    if d["dp"]:
        b.get(1)
    d["newpred"] = d["rrv"] = 0
    if ver != 1:
        d["newpred"] = b.get(1)
        if d["newpred"]:
            return d
        d["rrv"] = b.get(1)
    d["scal"] = b.get(1)
    return d


def vol_why(v):
    """why a VOL cannot be rebuilt, or None"""
    for k, why in (("shape", "a non-rectangular shape"), ("sprite", "sprites"), ("not8", "a pixel depth other than 8 bits"),
                   ("cplx", "complexity estimation headers"), ("interlaced", "interlaced video"), ("qpel", "quarter-pel motion"),
                   ("resync", "resync markers"), ("dp", "data partitioning"), ("newpred", "NEWPRED"),
                   ("rrv", "reduced-resolution VOPs"), ("scal", "scalability")):
        if v.get(k):
            return why
    return None


def _vol_key(v):
    return (v["res"], v["w"], v["h"], v["quant_type"], tuple(v["intra"] or ()), tuple(v["inter"] or ()))


def user_units(prefix):
    """the user-data units (00 00 01 B2 ...) in a chunk's bytes before its first VOP"""
    out = []
    for m in re.finditer(b"\x00\x00\x01\xb2", prefix):
        n = re.search(b"\x00\x00\x01", prefix[m.end():])
        out.append(prefix[m.start():m.end() + n.start()] if n else prefix[m.start():])
    return out


# ---------------------------------------------------------------- the container

def _kids(b, lo, hi):
    pos = lo
    while pos + 8 <= hi:
        cid, sz = struct.unpack_from("<4sI", b, pos)
        if pos + 8 + sz > hi:
            raise ValueError("chunk %r runs past its parent" % cid)
        yield cid, pos + 8, pos + 8 + sz
        pos += 8 + sz + (sz & 1)


class AviLayout:
    """An AVI's header list and idx1, and the video stream's chunks in file order: payload offset, size,
    keyframe flag, frame time (the chunk's index times dwScale/dwRate: a B-frame stream's shown order is the
    slots' of frame_plan). Attributes the Matroska side has and an AVI lacks are empty."""

    cue_refs, cues_crc, seg, first_cluster = [], None, 0, 0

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
        h = self._read(0, 12)
        riff_end = min(self.size, 8 + struct.unpack_from("<I", h, 4)[0])
        # OpenDML: more RIFF lists (AVIX) follow; idx1 then holds only the first one's chunks, the video's standard
        # indexes (ix##, found by the super index of its stream header) hold them all
        self.odml = self.size >= riff_end + 12 and self._read(riff_end + (riff_end & 1), 4) == b"RIFF"
        pos, hdrl, movi, idx = 12, None, None, None
        while pos + 8 <= riff_end:
            cid, sz = struct.unpack("<4sI", self._read(pos, 8))
            end = pos + 8 + sz
            if cid == b"LIST":
                lt = self._read(pos + 8, 4)
                if lt == b"hdrl":
                    hdrl = (pos + 12, end)
                elif lt == b"movi":
                    movi = pos + 8  # idx1 offsets count from this fourcc
            elif cid == b"idx1":
                idx = (pos + 8, end)
            pos = end + (sz & 1)
        if hdrl is None or movi is None or (idx is None and not self.odml):
            raise sx.Unsupported("no hdrl, movi or idx1")
        if hdrl[1] - hdrl[0] > 1 << 20 or (idx and idx[1] > self.size) or hdrl[1] > self.size:
            raise ValueError("header list or idx1 unreadable")
        self.end = self.size
        b = self._read(hdrl[0], hdrl[1] - hdrl[0])
        self.tracks, self.vtrack, self.ach = {}, None, {}  # ach: audio stream -> ([payload offsets], [sizes])
        for cid, a, z in _kids(b, 0, len(b)):
            if cid == b"LIST" and b[a:a + 4] == b"strl":
                self._stream(b, a + 4, z, len(self.tracks))
        if self.vtrack is None:
            raise sx.Unsupported("no video stream")
        vt = self.tracks[self.vtrack]
        self.ixstart = None
        if vt.get("indx") and (self.odml or idx is None):
            self._load_odml(vt, idx, hdrl[0])
            return
        if self.odml:
            raise sx.Unsupported("OpenDML without a video super index")
        self.moov = (idx[0] - 8, idx[1])  # the index: a punch must leave it on disk (ops.seam_cut)
        ent = list(struct.iter_unpack("<4sIII", self._read(idx[0], idx[1] - idx[0])))
        want = {b"%02ddc" % self.vtrack, b"%02ddb" % self.vtrack}
        ents = [e for e in ent if e[0] in want]
        if not ents:
            raise sx.Unsupported("idx1 names no video chunk")
        # as ffmpeg: offsets are from the movi fourcc, or absolute; the first entry's chunk header tells
        e0 = ents[0]
        if self._read(movi + e0[2], 4) == e0[0]:
            base = movi
        elif self._read(e0[2], 4) == e0[0]:
            base = 0
        else:
            raise sx.Unsupported("idx1 offsets match no chunk")
        for n, t in self.tracks.items():
            if t["type"] == 2:
                ae = [e for e in ent if e[0] == b"%02dwb" % n]
                if ae:
                    self.ach[n] = ([base + e[2] + 8 for e in ae], [e[3] for e in ae])
        self._set([base + e[2] + 8 for e in ents], [e[3] for e in ents], [i for i, e in enumerate(ents) if e[1] & 0x10])

    def _ix_entries(self, t, n, hdrl0, want):
        """(offsets, sizes, keyframe indexes, ix## spans) of stream n from its super index (indx); entries are
        the offset from the index's base to the chunk's payload and the size (bit 31 set: not a keyframe)"""
        a, z = (x + hdrl0 for x in t["indx"])  # offsets in the header list's bytes -> the file's
        wl, _sub, typ, k, cid = struct.unpack_from("<HBBI4s", self._read(a, 12))
        if wl != 4 or typ != 0 or cid not in want or 24 + 16 * k > z - a:
            raise sx.Unsupported("a super index it cannot read")
        offs, sizes, sync, spans = [], [], [], []
        for pos, _sz, _dur in struct.iter_unpack("<QII", self._read(a + 24, 16 * k)):
            name, csz = struct.unpack("<4sI", self._read(pos, 8))
            if name != b"ix%02d" % n or not 24 <= csz <= 1 << 26 or pos + 8 + csz > self.size:
                raise ValueError("a super index entry that is not the stream's index")
            body = self._read(pos + 8, csz)
            wl, _sub, typ, m, cid, base = struct.unpack_from("<HBBI4sQ", body)
            if wl != 2 or typ != 1 or cid not in want or 24 + 8 * m > csz:
                raise sx.Unsupported("an index of a kind it cannot read")
            for off, size in struct.iter_unpack("<II", body[24:24 + 8 * m]):
                if not size >> 31:
                    sync.append(len(offs))
                offs.append(base + off)
                sizes.append(size & 0x7fffffff)
            spans.append((pos, pos + 8 + csz + (csz & 1)))
        if not offs or self._read(offs[0] - 8, 4) not in want:
            raise sx.Unsupported("the index offsets match no chunk")
        return offs, sizes, sync, spans

    def _load_odml(self, vt, idx, hdrl0):
        """chunks from the standard indexes: the super index (indx) of a stream lists its ix## chunks"""
        offs, sizes, sync, spans = self._ix_entries(
            vt, self.vtrack, hdrl0, {b"%02ddc" % self.vtrack, b"%02ddb" % self.vtrack})
        self.ixstart = min(s0 for s0, _e in spans)
        for n, t in self.tracks.items():
            if t["type"] == 2 and t.get("indx"):
                try:
                    o, z, _s, sp = self._ix_entries(t, n, hdrl0, {b"%02dwb" % n})
                except (sx.Unsupported, ValueError, struct.error):
                    continue  # that stream's audio stays on disk
                self.ach[n] = (o, z)
                spans += sp
        # the indexes sit after the chunks of their RIFF: a punch must leave them, and everything past the first, on disk
        self.moov = (min(self.ixstart, idx[0] - 8) if idx else self.ixstart, max(max(e for _s, e in spans), idx[1] if idx else 0))
        self._set(offs, sizes, sync)

    def _set(self, offs, sizes, sync):
        vt = self.tracks[self.vtrack]
        self.offs, self.sizes, self.sync = offs, sizes, sync
        self.syncset = set(self.sync)
        self.timescale = vt["rate"]
        self.scale = sx.NS / self.timescale  # ns per tick, as MkvLayout's
        self.dts = [vt["start"] + i * vt["tick"] for i in range(len(offs))]
        self.cts = self.dts
        self.duration = self.dts[-1] + vt["tick"]

    def _stream(self, b, lo, hi, n):
        t = dict(number=n, type=0, codec="avi:?", lang="und", private=b"", entries=1)
        for cid, a, z in _kids(b, lo, hi):
            if cid == b"indx":
                t["indx"] = (a, z)
            elif cid == b"strh":
                kind = b[a:a + 4]
                sc, rate, start = struct.unpack_from("<III", b, a + 20)
                t.update(type=1 if kind == b"vids" else 2 if kind == b"auds" else 0, tick=sc, rate=rate, start=start,
                         timescale=rate, ssize=struct.unpack_from("<I", b, a + 44)[0])
                if not sc or not rate:
                    raise ValueError("a stream without a rate")
            elif cid == b"strf" and t["type"] == 2:
                t["wfx"] = bytes(b[a:z])
            elif cid == b"strf" and t["type"] == 1:
                w, h = struct.unpack_from("<ii", b, a + 4)
                comp = b[a + 16:a + 20]
                t.update(w=w, h=abs(h), fourcc=comp.upper(), codec=MPEG4 if comp.upper() in FOURCC else "avi:" + comp.decode("latin1"))
        self.tracks[n] = t
        if t["type"] == 1:
            if self.vtrack is not None:
                raise sx.Unsupported("more than one video stream")
            self.vtrack = n

    def vcues(self):
        """[(display ticks, offset)] of the video's keyframes, as MkvLayout's cue clusters"""
        return [(self.cts[i], self.offs[i]) for i in self.sync if self.ixstart is None or self.offs[i] < self.ixstart]

    def index_at(self, pos):
        """index of the video chunk whose payload starts at pos"""
        i = bisect.bisect_left(self.offs, pos)
        if i >= len(self.offs) or self.offs[i] != pos:
            raise sx.OrigRefuse("no video chunk starts at %d" % pos)
        return i

    def spans(self, lo, hi):
        """[(offset, size)] of the video chunks inside [lo, hi), in file order"""
        i, j = bisect.bisect_left(self.offs, lo), bisect.bisect_left(self.offs, hi)
        return [(self.offs[k], self.sizes[k]) for k in range(i, j)]


def is_avi(path) -> bool:
    f, _size = sx._open_ro(path)
    with f:
        head = f.read(12)
    return head[:4] == b"RIFF" and head[8:12] == b"AVI "


# ---------------------------------------------------------------- the VOP structure of a chunk

Vop = SimpleNamespace  # t (type char), m, inc, coded, off (in the chunk), ln


def _vops(heads, size, tbits):
    out = []
    for i, (o, h) in enumerate(heads):
        ct, m, inc, coded = vop_head(h, tbits)
        out.append(Vop(t=TYPES[ct], m=m, inc=inc, coded=bool(coded), off=o, ln=(heads[i + 1][0] if i + 1 < len(heads) else size) - o))
    return out


def _body_spans(data, base, tbits):
    """[(offset, size)] of the VOP bodies in a chunk's payload at base: all but each VOP's first 8 bytes; a
    not-coded VOP has none"""
    heads = [(m.start(), data[m.start() + 4:m.start() + 8]) for m in re.finditer(SC_VOP, data)]
    return [(base + v.off + 8, v.ln - 8) for v in _vops(heads, len(data), tbits) if v.coded and v.ln > 8]


def _empty_chunk():
    """an empty chunk (an encoder's dropped frame: the player repeats the picture before it) is a frame that was not
    coded and has no bytes, not even a not-coded VOP; the rebuild writes it back empty"""
    return b"", [Vop(t="P", m=0, inc=0, coded=False, off=0, ln=0)]


def struct_of_data(data, tbits):
    """(prefix bytes before the first VOP, [Vop]) of a whole chunk payload"""
    if not data:
        return _empty_chunk()
    heads = [(m.start(), data[m.start() + 4:m.start() + 8]) for m in re.finditer(SC_VOP, data)]
    if not heads:
        raise ValueError("a video chunk without a VOP")
    return data[:heads[0][0]], _vops(heads, len(data), tbits)


def _segments(f, kept, a, b):
    """[(position, bytes)] of the kept bytes in [a, b), adjacent runs joined (a KeepTap writes one per read)"""
    out = []
    for pos, ln, fo in kept.runs[max(0, bisect.bisect_right(kept._pos, a) - 1):]:
        if pos >= b:
            break
        s, e = max(a, pos), min(b, pos + ln)
        if s >= e:
            continue
        f.seek(fo + s - pos)
        d = f.read(e - s)
        if len(d) != e - s:
            raise ValueError("kept file cut short")
        if out and out[-1][0] + len(out[-1][1]) == s:
            out[-1] = (out[-1][0], out[-1][1] + d)
        else:
            out.append((s, d))
    return out


def raw_of_kept(f, kept, pos, size):
    """(prefix, [(offset, 4 bytes after the start code)]) of the chunk at pos, from the kept bytes alone"""
    segs = _segments(f, kept, pos, pos + size)
    if not segs or segs[0][0] != pos:
        raise ValueError("the first bytes of a video chunk were not kept")
    heads = []
    for s, d in segs:
        for m in re.finditer(SC_VOP, d):
            heads.append((s - pos + m.start(), d[m.start() + 4:m.start() + 8]))
    if not heads or heads[0][0] > len(segs[0][1]):
        raise ValueError("a video chunk without a VOP")
    return segs[0][1][:heads[0][0]], heads


def struct_of_kept(f, kept, pos, size, tbits):
    """the same as struct_of_data, read from what the offload kept (the VOP bodies are gone)"""
    if not size:
        return _empty_chunk()
    pre, heads = raw_of_kept(f, kept, pos, size)
    return pre, _vops(heads, size, tbits)


def frame_plan(chs):
    """[slot] in display order for one GOP; chs: [(prefix, [Vop])] per chunk, in file order. A slot is one shown
    frame: t (I/P/B), ref (chunk, VOP) the VOP that carries its picture, ph the chunk of the not-coded VOP that
    shows an anchor packed earlier (else None), coded. One VOP per chunk: an anchor is shown after the B VOPs
    that follow it in the file. Packed (a chunk of an anchor and a B): a chunk is a frame time; the B is its
    frame, a lone not-coded VOP shows the anchor waiting. ValueError with the reason when no such order."""
    slots = []
    if any(not vs[0].ln for _p, vs in chs) and any(len(vs) > 1 or vs[0].t == "B" for _p, vs in chs):
        raise ValueError("an empty video chunk in a GOP with B VOPs")  # whether it stands for an anchor or a B is not known
    if any(len(c[1]) > 1 for c in chs):
        held = None
        for j, (_p, vs) in enumerate(chs):
            if len(vs) == 1 and not vs[0].coded:
                if held:
                    slots.append(SimpleNamespace(t=held[1], ref=held[0], ph=j, coded=True))
                    held = None
                else:
                    slots.append(SimpleNamespace(t=vs[0].t, ref=(j, 0), ph=None, coded=False))
            elif len(vs) == 1 and vs[0].t == "B":
                slots.append(SimpleNamespace(t="B", ref=(j, 0), ph=None, coded=True))
            elif len(vs) == 1 and vs[0].t in "IP":
                if held:
                    raise ValueError("an anchor while another waits to be shown")
                slots.append(SimpleNamespace(t=vs[0].t, ref=(j, 0), ph=None, coded=True))
            elif len(vs) == 2 and vs[0].t in "IP" and vs[1].t == "B" and vs[0].coded and vs[1].coded:
                if held:
                    raise ValueError("an anchor while another waits to be shown")
                held = ((j, 0), vs[0].t)
                slots.append(SimpleNamespace(t="B", ref=(j, 1), ph=None, coded=True))
            else:
                raise ValueError("a packing of VOPs the rebuild cannot make")
        if held:
            raise ValueError("an anchor never shown in its GOP")
        shown = {s.ph for s in slots}  # their not-coded VOPs carry no picture of their own
        real = [(j, v) for j, (_p, vs) in enumerate(chs) if j not in shown for v in range(len(vs))]
    else:
        held = None
        for j, (_p, vs) in enumerate(chs):
            if len(vs) != 1 or vs[0].t == "S":
                raise ValueError("a chunk that is not one VOP")
            s = SimpleNamespace(t=vs[0].t, ref=(j, 0), ph=None, coded=vs[0].coded)
            if s.t == "B":
                slots.append(s)
            else:
                if held:
                    slots.append(held)
                held = s
        slots.append(held)
        real = [(j, 0) for j in range(len(chs))]
    if not slots or slots[0].t != "I" or not slots[0].coded or any(s.t == "I" for s in slots[1:]):
        raise ValueError("leading frames (open GOP) or an intra frame inside a GOP")
    if slots[-1].t == "B" or [slots[d].ref for d in coded_order(slots)] != real:
        raise ValueError("a frame order the encoder cannot make")
    return slots


def coded_order(slots):
    """display indexes in the order an encoder codes them: an anchor, then the B frames shown before it"""
    out, pend = [], []
    for d, s in enumerate(slots):
        if s.t == "B":
            pend.append(d)
        else:
            out += [d] + pend
            pend = []
    return out + pend


def _longest_run(slots):
    best = cur = 0
    for s in slots:
        cur = cur + 1 if s.t == "B" else 0
        best = max(best, cur)
    return best


# ---------------------------------------------------------------- what the offload checks

def _gop_data(m, s, e):
    """([(prefix, vops)], vol) of the video chunks s..e-1 read from the whole file"""
    pre = m._read(m.offs[s], m.sizes[s])
    vol = parse_vol(pre[:pre.find(SC_VOP) if SC_VOP in pre else len(pre)])
    return [struct_of_data(m._read(m.offs[k], m.sizes[k]), vol["tbits"]) for k in range(s, e)], vol


def _vop_inc(m, vol):
    """the pts step per frame in 1/vol res: the VOL's fixed increment, else the header's frame duration"""
    if vol.get("fixed"):
        return vol["finc"]
    vt = m.tracks[m.vtrack]
    return max(1, round(vol["res"] * vt["tick"] / vt["rate"]))


def _time_why(m, vol):
    """why the encoder cannot write the original's time base (resolution and increment bits), or None"""
    res = vol.get("res", 0)
    if not 0 < res <= 65535 or not 0 < _vop_inc(m, vol) < res:
        return "a time base the encoder cannot write"
    return None


def blockers(path, lo=None, hi=None):
    """Why a live rebuild could not fill a lost stretch of this AVI, or None when it can. With lo and hi the
    chunks in the punched range [lo, hi) are read and checked; without, the layout and the first keyframe."""
    try:
        m = AviLayout(path)
    except (sx.Unsupported, ValueError, struct.error, TypeError, IndexError, OSError) as e:
        return "avi stitch cannot read (%s)" % (str(e)[:80] or type(e).__name__)
    try:
        vt = m.tracks[m.vtrack]
        # DIV3 (msmpeg4v3) stays refused: its key frame ends in a 17-bit extension header (the rounding flip-flop) that
        # libavcodec reads only when 17..24 bits follow the picture, so the frame cannot be padded to its slot
        if vt["codec"] != MPEG4:
            return "video codec %s" % vt["codec"]
        n = len(m.offs)
        if n < 100 or len(m.sync) < 4:
            return "too few frames or keyframes"
        if any(m.offs[i + 1] < m.offs[i] + m.sizes[i] for i in range(n - 1)):
            return "video chunks out of order in the file"
        gl = [b - a for a, b in zip(m.sync, m.sync[1:] + [n])]
        if max(gl) > MAX_GOP:
            return "a GOP of %d frames" % max(gl)
        if lo is not None and not (m.moov[1] <= lo or m.moov[0] >= hi):
            return "the index lies inside the punched range"
        first = None
        for k, s in enumerate(m.sync):
            if lo is not None and not lo <= m.offs[s] < hi:
                continue
            e = m.sync[k + 1] if k + 1 < len(m.sync) else n
            if lo is None:  # the layout and one keyframe's VOL
                pre = m._read(m.offs[s], min(m.sizes[s], 4096))
                vol = parse_vol(pre)
            else:
                chs, vol = _gop_data(m, s, e)
            why = vol_why(vol) or _time_why(m, vol)
            if why:
                return why
            if first is None:
                first = _vol_key(vol)
            elif _vol_key(vol) != first:
                return "the VOL changes inside the stretch"
            if lo is None:
                break
            try:
                frame_plan(chs)
            except ValueError as x:
                return str(x)
        return None
    except (ValueError, struct.error, IndexError, sx.Unsupported) as e:
        return "avi stitch cannot read (%s)" % (str(e)[:80] or type(e).__name__)
    finally:
        m.f.close()


def keep_spans(path, lo, hi):
    """[(offset, size)] of the VOP bodies inside [lo, hi): KeepTap keeps every other byte there. ValueError for a
    chunk it cannot take apart (the file then stays local)"""
    m = AviLayout(path)
    try:
        s = m.sync[0]
        pre = m._read(m.offs[s], m.sizes[s])
        tbits = parse_vol(pre[:pre.find(SC_VOP)])["tbits"]
        out = []
        for off, size in m.spans(lo, hi):
            if size:
                out += _body_spans(m._read(off, size), off, tbits)
        return out
    finally:
        m.f.close()


def keep_audio(path, lo, hi, kinds=None):
    """({audio stream: table}, [(offset, size)] holes) for the audio chunks inside [lo, hi): KeepTap leaves the holes out
    of what it keeps and writes the tables; avaudio.rebuild makes the bytes again. A file avaudio cannot read has none."""
    m = AviLayout(path)
    try:
        return avaudio.keep_plan(m, lo, hi, [m.offs[s] for s in m.sync if lo <= m.offs[s] <= hi] + [lo, hi], kinds)
    finally:
        m.f.close()


# ---------------------------------------------------------------- the rebuild

def _read_packets(path, inc=1):
    """[(type char, display index, payload)] in coded order from vopenc's output; its pts counts inc per frame"""
    out, p = [], 0
    with open(path, "rb") as f:
        b = f.read()
    while p + 9 <= len(b):
        n, t, pts = struct.unpack_from(">IcI", b, p)
        out.append((t.decode("latin1"), pts // inc, b[p + 9:p + 9 + n]))
        p += 9 + n
    if p != len(b):
        raise sx.ToolError("vopenc's output is cut short")
    return out


def _enc_cmd(S, ctl, out, bf, vol):
    return ["vopenc", ctl, out, "bf=%d" % bf, "tb=%d/%d" % (vol["res"], _vop_inc(S.orig, vol))] + S.enc_args


def _kept_chunks(f, kept, orig, s, e, tbits):
    return [struct_of_kept(f, kept, orig.offs[k], orig.sizes[k], tbits) for k in range(s, e)]


def _gop_struct(S, g):
    """([(prefix, vops)], slots, vol) of GOP g from the kept bytes; ValueError when it cannot be rebuilt"""
    iv, o = S.ivs[g], S.orig
    with open(S.kept.path, "rb") as f:
        pre, _heads = raw_of_kept(f, S.kept, o.offs[iv["s"]], o.sizes[iv["s"]])
        vol = parse_vol(pre)
        chs = _kept_chunks(f, S.kept, o, iv["s"], iv["e"], vol["tbits"])
    return chs, frame_plan(chs), vol


def _encode_gop(S, g):
    """(the GOP's chunk payloads, each exactly its chunk's size; report). The quantizer of a VOP over its slot
    is raised in proportion. A packed chunk's anchor and B VOP share the chunk's bytes: each may take what the
    other leaves. One still too big at quantizer 31 gets its lambda multiplied (LAMS; vopenc: it ends as blocks
    without residual, a B VOP as the picture between its anchors); the keyframe instead is softened (SOFT), then grey.
    One too big even then is frozen: it and the
    frames since the anchor before it show that anchor's picture. Nothing refers to a B VOP: it freezes up to
    its next anchor and no further; an anchor from SPREAD_PASS the rest of the GOP with it, and so does any VOP
    too big in the last encode but one"""
    iv, o = S.ivs[g], S.orig
    chs, slots, vol = S.struct.pop(g, None) or _gop_struct(S, g)
    n = len(slots)
    ty = [s.t for s in slots]
    anchors = [d for d in range(n) if ty[d] != "B"]
    corder = coded_order(slots)
    with S.lock:
        seed = dict(S.qp_seed)
    q = [seed.get(t, QSEED[t]) for t in ty]
    lam = [1] * n
    at = {s.ref: d for d, s in enumerate(slots)}
    mate = {d: at[(j, 1 - v)] for (j, v), d in at.items() if (j, 1 - v) in at}  # the two VOPs of a packed chunk
    frozen, grey, last, was_over, soft = {}, set(), {}, set(), {}
    for d in range(1, n):
        if not slots[d].coded:  # a dropped frame shows the anchor before it
            frozen[d] = max(x for x in anchors if x < d)
            q[d] = 31
    ss = o.cts[iv["s"]] / o.timescale + S.clk + S.bdelay + S.voff - 0.3 / S.fr_r
    # a VOL of ours without B-VOPs says low_delay, and ffmpeg would drop the original's frame of delay from there
    bf = max(_longest_run(slots), 1 if S.bdelay else 0)
    base = os.path.join(S.work, "g%d" % g)
    ctl, es = base + ".ctl", base + ".vop"
    t0 = time.monotonic()
    ukeep = b"".join(user_units(chs[0][0]))
    try:
        for pas in range(HARD_PASSES):
            with open(ctl, "w") as f:
                f.writelines("%d %s %d %g\n" % (d, ty[d], q[d], lam[d]) for d in range(n))
            m4._run_pair(m4._dec_cmd(S, ss, n), _enc_cmd(S, ctl, es, bf, vol), n, frozen, grey, 1, base + ".err", soft=soft)
            pk = _read_packets(es, _vop_inc(o, vol))
            if [p[1] for p in pk] != corder or [p[0] for p in pk] != [ty[d] for d in corder]:
                raise sx.ToolError("the encode's frame order is not the original's: expected %s, got %s" % (
                    " ".join("%s%d" % (ty[d], d) for d in corder[:12]), " ".join("%s%d" % (t, i) for t, i, _b in pk[:12])))
            vops = {p[1]: p[2] for p in pk}
            cut = vops[0].find(SC_VOP)
            if cut < 0 or any(not vops[d].startswith(SC_VOP) for d in range(1, n)):
                raise sx.ToolError("a packet without a VOP start code")
            pre, vops[0] = vops[0][:cut] + ukeep, vops[0][cut:]
            ours = parse_vol(pre)
            if ours["tbits"] > vol["tbits"]:
                raise sx.ToolError("our time base needs more bits than the original's")
            budget = [chs[s.ref[0]][1][s.ref[1]].ln for s in slots]
            budget[0] = o.sizes[iv["s"]] - len(pre)
            if budget[0] < 0:
                raise sx.ToolError("the VOL and user data are bigger than the keyframe's chunk")
            sizes = [len(vops[d]) for d in range(n)]
            # what a VOP may take: its slot and, in a packed chunk, the bytes the other VOP leaves
            room = [budget[d] + max(0, budget[mate[d]] - sizes[mate[d]]) if d in mate else budget[d] for d in range(n)]
            over = [d for d in range(n) if slots[d].coded and sizes[d] > room[d]]
            if not over:
                break
            if pas == HARD_PASSES - 1:
                raise sx.ToolError("%d VOPs still bigger than their slots after %d encodes: %s" % (len(over), HARD_PASSES, " ".join(
                    "%s%d:%d>%d@%d%s" % (ty[d], d, sizes[d], room[d], q[d], "f" if d in frozen else "") for d in over[:6])))
            last_try = pas + 2 >= HARD_PASSES  # the next encode must fit: nothing new may come out of this one
            for d in over:
                stuck = d in last and sizes[d] > 0.97 * last[d]
                nq = max(q[d] + 1, math.ceil(q[d] * sizes[d] / (0.9 * room[d])))
                if d == 0:
                    if q[0] >= 31:  # a softer picture first: a grey keyframe leaves every P after it the whole picture to paint
                        k = next((x for x in SOFT if x > soft.get(0, 0)), None)
                        if k is None or last_try:
                            grey.add(0)
                        else:
                            soft[0] = k
                    q[0] = 31 if stuck else min(31, nq)
                elif q[d] < 31 and (pas + 1 < MAX_PASSES or d not in was_over) and not last_try:
                    q[d] = min(31, max(nq, q[d] + 3) if stuck else nq)  # also one first too big late: a frame before it changed
                elif lam[d] < LAMS[-1] and d not in frozen and not last_try:
                    q[d] = 31
                    lam[d] = LAMS[-1] if pas + 1 >= MAX_PASSES else next(x for x in LAMS if x > lam[d])
                else:
                    a0 = max(x for x in anchors if x < d)
                    if last_try or (ty[d] != "B" and pas + 1 >= SPREAD_PASS):
                        end = n
                    else:  # a B VOP between two anchors of one picture is all skipped blocks: its next anchor freezes too
                        end = min(x for x in anchors if x > d) + 1 if ty[d] == "B" else d + 1
                    for x in range(a0 + 1, end):
                        frozen.setdefault(x, a0)
                        q[x], lam[x] = 31, 1  # a frozen frame repeats its anchor: at the top quantizer it is all skip
            over_p = [d for d in over if ty[d] == "P"]
            if over_p:  # later anchors refer back through this P: each grows next pass
                hit = set(over)
                for x in anchors:
                    if x > min(over_p) and x not in hit and x not in frozen:
                        q[x] = min(31, q[x] + 1)
            was_over.update(over)
            for d in set(range(n)) - set(over) if pas == 0 else ():
                # lowered once, after the first encode, by 3 at most: a lowered VOP changes every frame that refers to it,
                # and in a long GOP (DX50, 300 frames) lowering every pass kept pushing other VOPs over until the GOP froze.
                # Never one that has been too big (it swings back over), nor one whose chunk's other VOP needs its bytes
                m = mate.get(d, d)
                if slots[d].coded and sizes[d] < 0.5 * budget[d] and d not in frozen and d not in was_over and (
                        m == d or (sizes[d] + sizes[m] < 0.5 * (budget[d] + budget[m]) and m not in was_over)):
                    nq = max(2, round(q[d] * (max(sizes[d], 1) / (0.9 * budget[d])) ** 0.5))
                    q[d] = max(nq, q[d] - 3)
            last = {d: sizes[d] for d in over}
    finally:
        for x in (ctl, es, es + ".extra", base + ".err"):
            sx._rm_quiet(x)
    out = {}
    for d, s in enumerate(slots):
        j, v = s.ref
        ln = chs[j][1][v].ln
        h = vop_head(vops[d][4:8], ours["tbits"])
        if not s.coded:  # the original's frame was not coded: so is ours, at the time our encoder gave it
            nv = nvop(h[0], h[1], h[2], ours["tbits"]) if ln else b""
        else:
            m = mate.get(d)  # a packed chunk's bytes go where its two VOPs need them
            nv = pad_vop(vops[d], budget[d] if m is None else max(sizes[d], budget[d] + min(0, budget[m] - sizes[m])), front=ty[d] == "B")
            if s.ph is not None:  # the anchor was packed earlier: its slot shows it, at the anchor's time
                nv2 = nvop(h[0], 0, h[2], ours["tbits"])
                if len(nv2) > chs[s.ph][1][0].ln:
                    raise sx.ToolError("our not-coded VOP does not fit the original's")
                out[(s.ph, 0)] = nv2 + b"\x00" * (chs[s.ph][1][0].ln - len(nv2))
        if not s.coded:
            if len(nv) > ln:
                raise sx.ToolError("our not-coded VOP does not fit the original's")
            nv += b"\x00" * (ln - len(nv))
        out[(j, v)] = nv
    pay = []
    for j, (prefix, vs) in enumerate(chs):
        body = b"".join(out[(j, v)] for v in range(len(vs)))
        pay.append((pre if j == 0 else prefix) + body)
    if [len(b) for b in pay] != [o.sizes[k] for k in range(iv["s"], iv["e"])]:
        raise sx.ToolError("a rebuilt chunk missed its size")
    with S.lock:
        for t in "IPB":
            qs = sorted(q[d] for d in range(n) if ty[d] == t and d not in frozen)
            if qs:
                S.qp_seed[t] = qs[len(qs) // 2]
    return pay, {"gop": g, "frames": n, "passes": pas + 1, "frozen": len(frozen), "dropped": sum(1 for s in slots if not s.coded),
                 "grey": bool(grey), "soft": soft.get(0, 0), "qp": [min(q), max(q)], "lam": sum(1 for x in lam if x > 1),
                 "fill": round(sum(sizes) / max(1, sum(budget)), 3),
                 "wall_s": round(time.monotonic() - t0, 1)}


def _clock(path, lay):
    """ffmpeg's start time of the file minus the first chunk's own time (s)"""
    d = sx.ffprobe_json(path, "-show_entries", "format=start_time")
    return float(d.get("format", {}).get("start_time") or 0) - lay.cts[0] / lay.timescale


def _bdelay(path, lay, clk, t):
    """how much later than its chunk's time ffmpeg stamps a decoded frame (s). With B-VOPs the decoder holds
    each anchor back a frame and AVI has no reorder times: frames come out stamped one frame late, and the
    decode's -ss and video_align go by those stamps. Read off the first keyframe that follows a B frame in
    one decode: a DX50 stream (no vol_control_parameters) is guessed low_delay until its first B-VOP, so the
    keyframe a fresh decode starts on is stamped on time and the later ones a frame late"""
    keys = [lay.cts[s] / lay.timescale + clk for s in lay.sync]
    i = max((j for j, x in enumerate(keys) if x <= t + 1e-3), default=0)
    vt = lay.tracks[lay.vtrack]
    st, j = None, i
    while st is None:
        # the GOP before, then the minute before at once: a round per keyframe decoded a stream without B-VOPs dozens of times
        j = max(0, j - 1) if j == i else max((q for q in range(j) if keys[i] - keys[q] >= 60), default=0)
        d = sx.ffprobe_json(path, "-select_streams", "v:0", "-read_intervals", "%.3f%%%.3f" % (max(0.0, keys[j]), keys[i] + 0.5),
                            "-show_entries", "frame=key_frame,pict_type,best_effort_timestamp_time")
        seen_b, kf = False, []
        for f in d.get("frames", []):
            if f.get("best_effort_timestamp_time") in (None, "N/A"):
                continue
            if f.get("key_frame") == 1:
                kf.append(float(f["best_effort_timestamp_time"]))
                if seen_b:  # the last of a keyframe run: a frame late, the others land on the next ones' times
                    st = kf[-1]
                continue
            if st is not None:
                break
            seen_b = seen_b or f.get("pict_type") == "B"
        if st is None and (j == 0 or keys[i] - keys[j] >= 60):
            st = kf[-1] if kf else None  # no B-VOPs to be found: the delay of such a stream is steady
            break
    k = max((x for x in keys if st is not None and x <= st + 1e-3), default=None)
    n = round((st - k) * vt["rate"] / vt["tick"]) if k is not None else None
    if n is None or not 0 <= n <= 2:
        raise sx.Unsupported("ffmpeg's frame times sit %s frames off the chunks'" % n)
    return n * vt["tick"] / vt["rate"]


def _decode_start_shifts(path):
    """whether ffmpeg guesses low_delay wrong at the start of a decode (DX50: no vol_control_parameters, B-VOPs): the
    per-GOP decodes of the replacement then stamp their first frames a frame earlier than a continuous one"""
    r = sx.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#60", "-show_entries", "frame=pts", path])
    return b"low_delay flag set incorrectly" in r.stderr


def plan(a, rep, work):
    """everything the GOPs of one live rebuild of an AVI share: the alignment to the replacement, the encoder
    settings, the GOPs and chunks. No picture is encoded here."""
    orig = AviLayout(a.orig)
    try:
        return _plan(orig, a, rep, work)
    except BaseException:
        orig.f.close()
        raise


def _match_post(orig, ib, clk, cB, post):
    """`post` for the sound match: a seek to a time after cB lands on the keyframe at cB, whose header is in the punched
    stretch, and on constant-size sound (PCM, A-law) ffmpeg then stamps the read one zeroed chunk (up to 85 ms) early.
    So the match reads from the next keyframe on, when 5 s of the original's sound are left after it (the check
    after the gap needs them; a shorter tail would drop it, which the plain `post` keeps)."""
    nxt = bisect.bisect_right(orig.sync, ib)
    late = max(post, orig.cts[orig.sync[nxt]] / orig.timescale + clk - cB + 0.5) if nxt < len(orig.sync) else post
    return late if orig.duration / orig.timescale + clk - cB - late - 0.5 >= 5 else post


def _plan(orig, a, rep, work):
    if not sx.cpu_encode():  # the last stop, as stitch.video_cmd's: vopenc is libavcodec's mpeg4 encoder, on the CPU
        raise sx.OrigRefuse(sx.CPU_OFF)
    vt = orig.tracks[orig.vtrack]
    ts = orig.timescale
    if vt["codec"] != MPEG4:
        raise sx.Unsupported("video codec %s" % vt["codec"])
    if getattr(a, "at", None) is None:
        raise sx.Unsupported("an avi is rebuilt only by byte range")
    kept = getattr(a, "subs", None)
    if not isinstance(kept, subkeep.Kept) or not kept.lo <= a.at < a.to <= kept.hi:
        raise sx.OrigRefuse("the offload kept no bytes beside the video for this stretch")
    ia, ib = orig.index_at(a.at), orig.index_at(a.to)
    if ia not in orig.syncset or ib not in orig.syncset or ib <= ia:
        raise sx.OrigRefuse("the stretch does not run from one keyframe to a later one")
    k0, k1 = bisect.bisect_left(orig.sync, ia), bisect.bisect_left(orig.sync, ib)
    syncs = orig.sync[k0:k1 + 1]
    ivs = [dict(pos=orig.offs[s], end_pos=orig.offs[e], t=orig.cts[s], end_t=orig.cts[e], s=s, e=e)
           for s, e in zip(syncs, syncs[1:])]
    chunks = [dict(i0=i0, i1=i1) for i0, i1 in sx.chunk_ranges([(x["end_t"] - x["t"]) / ts for x in ivs], CHUNK_S)]
    S = SimpleNamespace(kept=kept, orig=orig, ivs=ivs)
    structs, first = {}, None
    for g in range(len(ivs)):
        try:
            structs[g] = _gop_struct(S, g)
        except ValueError as e:
            raise sx.OrigRefuse(str(e)) from None
        vol = structs[g][2]
        why = vol_why(vol) or _time_why(orig, vol)
        if why:
            raise sx.OrigRefuse(why)
        if first is None:
            first = vol
        elif _vol_key(vol) != _vol_key(first):
            raise sx.OrigRefuse("the VOL changes inside the stretch")
    os.makedirs(work, exist_ok=True)
    src, repl = a.orig, a.repl
    clk = _clock(src, orig)
    cA, cB = orig.cts[ia] / ts + clk, orig.cts[ib] / ts + clk
    gap_s = cB - cA
    rep.update({"result": "running", "A": a.at, "B": a.to, "gap_seconds": round(gap_s, 3), "container": "avi", "gops": k1 - k0})
    rstreams = sx.ffprobe_json(repl, "-show_streams").get("streams", [])
    base = clk + orig.cts[0] / ts
    pre, post = m4.seam_margins(*avaudio.seam_reach(orig, kept, a.at, a.to, base, cA, cB), rep)
    post_read = _match_post(orig, ib, clk, cB, post)
    tail = min(20.0, orig.duration / ts + clk - cB - post_read - 0.5)
    off = sx.find_offset(src, repl, cA, cB, tail, rep, pre, post_read)
    bdelay = _bdelay(src, orig, clk, cA - 3.5)
    voff, vmargin = sx.video_align(src, repl, sx.clear_end(cA), off, big=vt["w"] > sx.GPU_SHRINK_W)
    rep["video_align"] = {"offset_s": None if voff is None else round(voff, 4), "margin": round(vmargin, 3),
                          "audio_minus_video_ms": None if voff is None else round((off - voff) * 1000, 1)}
    if voff is None or abs(voff - off) > 0.25:
        rep.setdefault("warnings", []).append("video alignment unusable; using the audio offset for video")
        voff = off
    if cA + off < 0:
        raise sx.Refuse("replacement starts after the gap start")
    ovs = next((x for x in sx.ffprobe_json(src, "-show_streams").get("streams", []) if x.get("codec_type") == "video"), {})
    rv = next((x for x in rstreams if x.get("codec_type") == "video"), {})
    if rv.get("codec_name") == "mpeg4" and _decode_start_shifts(repl):
        raise sx.Unsupported("replacement's frame times depend on where a decode starts (MPEG-4 without vol_control_parameters)")
    if ovs.get("pix_fmt", "yuv420p") != "yuv420p":
        raise sx.Unsupported("pixel format %s" % ovs.get("pix_fmt"))
    fps = Fraction(vt["rate"], vt["tick"])
    v = dict(enc="mpeg4", w=vt["w"], h=vt["h"], fps=fps, pix_fmt="yuv420p", primaries=ovs.get("color_primaries"),
             trc=ovs.get("color_transfer"), space=ovs.get("color_space"), range=ovs.get("color_range"),
             hdr=sx.hdr_meta(src), x264=[], x265=[], preset=None)
    v.update(sx.donor_fit(src, repl, cA, voff, (vt["w"], vt["h"]), ovs, rv, rep))
    fr_r = float(sx.rate_of(rv.get("avg_frame_rate")) or sx.rate_of(rv.get("r_frame_rate")) or 24)
    # our VOL replaces the original's; the decoder must rebuild what the encoder reconstructs
    # no idct=xvid: on x86 it is the SSE2 IDCT, whose coefficient permutation the mpeg4 encoder asserts against
    args = ["flags=+bitexact", "vtag=" + vt["fourcc"].decode("latin1")] + ENC_RD
    if first["quant_type"]:
        args.append("mpeg_quant=1")
        for k in ("intra", "inter"):
            if first[k]:
                args.append("%s_matrix=%s" % (k, ",".join(map(str, first[k]))))
    vtn = vt["number"]
    apieces = avaudio.rebuild(orig, kept, a.at, a.to, repl, off, base, rep, src, (cA, cB, orig.duration / ts + clk, pre - 1.5, post))
    return SimpleNamespace(apieces=apieces, 
        avi=True, a=a, rep=rep, work=work, orig=orig, vt=vt, vtn=vtn, A=a.at, B=a.to, cA=cA, cB=cB, clk=clk, bdelay=bdelay,
        gap_s=gap_s, nxt=(orig.offs[ib], orig.offs[ib] + orig.sizes[ib]), after_v=[], bpatch=None, ivs=ivs,
        chunks=chunks, copy_video=False, enc="mpeg4", v=v, voff=voff, fr_r=fr_r, kept=kept, repl=repl,
        enc_args=args, struct=structs, qp_seed={}, lock=threading.Lock(), placed_v=[],
        strat={vtn: {"track": vtn, "type": "video", "codec": MPEG4, "strategy": "encode", "notes": [], "loses": []}})


def build_chunk(S, c):
    """(file offset, bytes, per-GOP report) of chunk c: its GOPs encoded into the original's video slots and
    every other byte between them put back from what the offload kept"""
    ch = S.chunks[c]
    gs = range(ch["i0"], ch["i1"])
    with cf.ThreadPoolExecutor(JOBS) as ex:
        got = list(ex.map(lambda g: _encode_gop(S, g), gs))
    lo, hi = S.ivs[ch["i0"]]["pos"], S.ivs[ch["i1"] - 1]["end_pos"]
    out, p = [], lo
    parts = [(S.orig.offs[k], data) for g, (pay, _r) in zip(gs, got) for k, data in zip(range(S.ivs[g]["s"], S.ivs[g]["e"]), pay)]
    parts += [x for x in S.apieces if lo <= x[0] < hi]
    for o, data in sorted(parts, key=lambda x: x[0]):
        if o > p:
            out.append(S.kept.read(p, o))
        out.append(data)
        p = o + len(data)
    if hi > p:
        out.append(S.kept.read(p, hi))
    blob = b"".join(out)
    if len(blob) != hi - lo:
        raise sx.ToolError("rebuilt chunk is %d bytes, expected %d" % (len(blob), hi - lo))
    return lo, blob, [r for _pay, r in got]
