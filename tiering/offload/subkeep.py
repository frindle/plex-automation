"""The original's subtitle and audio packets for an offload's punched range, kept beside the stub.

A live rebuild (livestitch) fills a lost stretch of the middle from another release. Video and
audio come back re-encoded from that release, but a picture subtitle (PGS, VobSub, DVB) cannot be
made from another release's, and another release's text subtitles may be timed or worded
differently. Subtitle packets are small, so the offload keeps the original's packets for the
punched range [lo, hi) and a rebuild puts them back exactly where they were.

Audio is kept the same way for a Matroska, because no open encoder makes Atmos, DTS:X or TrueHD's
samples from another release's. Its blocks are kept as stored (flags, lacing, the BlockGroup's other
children), so they are large; a rebuild reads them back one cluster at a time (Span), never all at once.

File layout: MAGIC, a 4-byte length and a JSON header, one record per packet (cluster position,
track, ticks, duration or -1, length, data; an audio track's: cluster position, track, ticks, flags,
whether a BlockGroup, length of its other children, length, those children, data), the original's sha256 (32 bytes), then the blake3 of
everything before it. The offload writes it as it reads the file, so no packet is held in memory.

An MP4 keeps more (KeepTap): every byte of [lo, hi) that is no video sample (sound, subtitles, box
headers), as (position, length, data) records under KEEP_MAGIC. The player holds the moov, so a
rebuild must put each of those bytes back where it was; only the video samples are re-encoded.
"""

from __future__ import annotations

import bisect
import json
import os
import struct

import blake3

from . import stitch as sx

MAGIC = b"tierfs-subs\x01"
KEEP_MAGIC = b"tierfs-keep\x01"  # same length as MAGIC
_KREC = struct.Struct(">QI")  # position, length
_HEAD = struct.Struct(">QH")  # cluster position, track: how every record starts
_SREC = struct.Struct(">qqI")  # a subtitle's: ticks, duration ticks or -1, data length
_AREC = struct.Struct(">qBBII")  # an audio block's: ticks, flags, 1 in a BlockGroup, length of its other children, data length
MAX_PENDING = 256 << 20  # bytes of one unfinished element held while reading


def path_for(stub, id) -> str:
    return os.path.join(os.path.dirname(stub) or ".", f".subs-{id}")


def sub_tracks(path, ty=17) -> dict:
    """{track number: codec} of the file's subtitle tracks (ty 2: audio); {} for a file stitch cannot read"""
    try:
        m = sx.MkvLayout(path)
    except Exception:  # noqa: BLE001  # not Matroska, or damaged: nothing to keep
        return {}
    try:
        return {t["number"]: t["codec"] for t in m.tracks.values() if t["type"] == ty}
    finally:
        m.f.close()


class Tap:
    """Writes the packets of `tracks` in the clusters of [lo, hi) to `path` during one sequential
    read of the file: call feed(off, blk) with every block in order, then commit(sha256), and
    close() in any case. On anything it cannot take apart it sets err and keeps nothing."""

    magic = MAGIC

    def __init__(self, lo: int, hi: int, tracks: dict, path: str, audio: dict | None = None):
        self.lo, self.hi, self.tracks, self.path = lo, hi, dict(tracks), path
        self.audio = dict(audio or {})
        self.buf, self.base, self.err = bytearray(), lo, None
        self.packets = self.bytes = 0
        self.committed = False
        self.h = blake3.blake3()
        self.f = open(path + ".tmp", "wb")
        hd = {"v": 2 if self.audio else 1, "lo": lo, "hi": hi, "tracks": {str(k): v for k, v in self.tracks.items()}}
        if self.audio:  # a file with none stays what version 1 wrote
            hd["audio"] = {str(k): v for k, v in self.audio.items()}
        hdr = json.dumps(hd).encode()
        self._w(self.magic + struct.pack(">I", len(hdr)) + hdr)

    def _w(self, b):
        self.f.write(b)
        self.h.update(b)

    def feed(self, off: int, blk: bytes) -> None:
        if self.err is not None:
            return
        a, b = max(off, self.lo), min(off + len(blk), self.hi)
        if a >= b:
            return
        if a != self.base + len(self.buf):
            self._fail("the read skipped bytes")
            return
        self.buf += blk[a - off:b - off]
        try:
            self._drain()
        except (ValueError, IndexError, OSError) as e:
            self._fail(f"unreadable near {self.base}: {e}")

    def commit(self, sha256: str) -> dict:
        """Make the kept file final. Returns what was kept, or {"error": why} and keeps nothing."""
        if self.err is None and (self.buf or self.base != self.hi):
            self._fail("the read ended inside the range")
        if self.err is None:
            try:
                self._w(bytes.fromhex(sha256))
                self.f.write(self.h.digest())
                self.f.flush()
                os.fsync(self.f.fileno())
                self.f.close()
                os.replace(self.path + ".tmp", self.path)
                fd = os.open(os.path.dirname(self.path) or ".", os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
                self.committed = True
            except (OSError, ValueError) as e:
                self._fail(str(e))
        if self.err is not None:
            self.close()
            return {"error": self.err[:200]}
        return {"tracks": len(self.tracks) + len(self.audio), "packets": self.packets, "bytes": self.bytes}

    def close(self) -> None:
        """Drop the unfinished file (a committed one stays)."""
        self.f.close()
        if not self.committed:
            for p in (self.path + ".tmp", self.path):
                try:
                    os.unlink(p)
                except FileNotFoundError:
                    pass

    def _fail(self, why):
        self.err, self.buf = why, bytearray()

    def _drain(self):
        buf, p = self.buf, 0
        done = self.base + len(buf) == self.hi
        while p < len(buf):
            if len(buf) - p < 12 and not done:
                break  # the next element's header may not be all here yet
            eid, q = sx.read_id(buf, p)
            size, q = sx.read_size(buf, q)
            if size is None:
                raise ValueError("element of unknown size")
            end = q + size
            if end > len(buf):
                if done:
                    raise ValueError("element runs past the range")
                break
            if eid == sx.CLUSTER:
                self._cluster(buf, q, end, self.base + p)
            p = end
        del buf[:p]
        self.base += p
        if len(buf) > MAX_PENDING:
            raise ValueError(f"an element larger than {MAX_PENDING >> 20} MiB")

    def _cluster(self, buf, lo, hi, pos):
        ts = None
        for eid, ps, pe in sx.children(buf, lo, hi):
            if eid == sx.TIMESTAMP:
                ts = int.from_bytes(buf[ps:pe], "big")
            elif eid == sx.SIMPLEBLOCK:
                self._block(buf, ps, pe, None, ts, pos)
            elif eid == sx.BLOCKGROUP:
                blk = dur = None
                led = True  # the block comes first, as every muxer writes it: what follows is kept as it stands
                for e, a, z in sx.children(buf, ps, pe):
                    if e == sx.BLOCK:
                        blk = (a, z)
                    elif e == sx.BLOCKDUR:
                        dur = int.from_bytes(buf[a:z], "big")
                    if blk is None:
                        led = False
                if blk:
                    self._block(buf, blk[0], blk[1], dur, ts, pos, bytes(buf[blk[1]:pe]) if led else False)

    def _block(self, buf, a, b, dur, ts, pos, grp=None):
        tr, p = sx.read_size(buf, a)
        if tr not in self.tracks and tr not in self.audio:
            return
        if ts is None:
            raise ValueError("block before its cluster's timestamp")
        if tr in self.audio:
            rel = int.from_bytes(buf[p:p + 2], "big", signed=True)
            data = buf[p + 3:b]
            if grp is False:
                raise ValueError("audio block group not led by its block")
            g = grp or b""
            self._w(_HEAD.pack(pos, tr) + _AREC.pack(ts + rel, buf[p + 2], grp is not None, len(g), len(data)) + g + data)
            self.packets += 1
            self.bytes += len(data) + len(g)
            return
        if buf[p + 2] & 0x06:
            raise ValueError("laced subtitle block")
        rel = int.from_bytes(buf[p:p + 2], "big", signed=True)
        data = buf[p + 3:b]
        self._w(_HEAD.pack(pos, tr) + _SREC.pack(ts + rel, -1 if dur is None else dur, len(data)) + data)
        self.packets += 1
        self.bytes += len(data)


class KeepTap(Tap):
    """Tap for an MP4: keeps every byte of [lo, hi) outside `spans`, the video samples there
    [(offset, size)] sorted by offset."""

    magic = KEEP_MAGIC

    def __init__(self, lo: int, hi: int, spans, path: str):
        self.spans, self.k = spans, 0
        super().__init__(lo, hi, {}, path)

    def _drain(self):
        buf, at, end = self.buf, self.base, self.base + len(self.buf)
        sp = self.spans
        while at < end:
            while self.k < len(sp) and sp[self.k][0] + sp[self.k][1] <= at:
                self.k += 1
            if self.k < len(sp) and sp[self.k][0] <= at:  # inside a video sample
                at = min(end, sp[self.k][0] + sp[self.k][1])
                continue
            nxt = min(end, sp[self.k][0]) if self.k < len(sp) else end
            data = bytes(buf[at - self.base:nxt - self.base])
            self._w(_KREC.pack(at, len(data)) + data)
            self.packets += 1
            self.bytes += len(data)
            at = nxt
        self.buf, self.base = bytearray(), end


class Kept:
    """The bytes a KeepTap kept for [lo, hi): read(p, q) gives the original's bytes of [p, q),
    ValueError where any of them was not kept (a video sample's)."""

    def __init__(self, path, lo, hi, runs):
        self.path, self.lo, self.hi, self.runs = path, lo, hi, runs  # runs: [(position, length, file offset)]
        self._pos = [r[0] for r in runs]

    def read(self, p: int, q: int) -> bytes:
        out, at = [], p
        i = max(0, bisect.bisect_right(self._pos, p) - 1)
        with open(self.path, "rb") as f:
            while at < q and i < len(self.runs):
                pos, ln, fo = self.runs[i]
                if pos + ln <= at:
                    i += 1
                    continue
                if pos > at:
                    break
                n = min(q, pos + ln) - at
                f.seek(fo + at - pos)
                b = f.read(n)
                if len(b) != n:
                    raise ValueError("kept file cut short")
                out.append(b)
                at += n
                i += 1
        if at < q:
            raise ValueError("byte %d was not kept" % at)
        return b"".join(out)


class Span:
    """The kept audio of one original cluster, left in the side file: its records lie in [off, end).
    read() makes them [(track, ticks, Stored, None)] of the tracks in `keep`."""

    def __init__(self, path, pos, off, audio):
        self.path, self.pos, self.off, self.end, self.audio, self.keep = path, pos, off, off, audio, set()

    def read(self):
        out = []
        with open(self.path, "rb") as f:
            f.seek(self.off)
            while f.tell() < self.end:
                _pos, tr = _HEAD.unpack(f.read(_HEAD.size))
                if tr not in self.audio:  # a subtitle between two audio blocks
                    _t, _d, ln = _SREC.unpack(f.read(_SREC.size))
                    f.seek(ln, os.SEEK_CUR)
                    continue
                t, fl, grp, gl, dl = _AREC.unpack(f.read(_AREC.size))
                g, data = f.read(gl), f.read(dl)
                if len(data) != dl:
                    raise ValueError("kept file cut short")
                if tr in self.keep:
                    blk = sx.Stored(data)
                    blk.flags, blk.group = fl, g if grp else None
                    out.append((tr, t, blk, None))
        return out


def load(path: str, lo: int, hi: int, sha256: str | None = None):
    """({track: codec}, [(cluster position, track, ticks, duration or None, data)]) for the
    clusters in [lo, hi), an audio track's as one Span per cluster (track 0); for a KeepTap's file a
    Kept; None when nothing was kept. ValueError when
    the file is damaged, was kept for another file, or does not cover [lo, hi)."""
    try:
        f = open(path, "rb")
    except FileNotFoundError:
        return None
    with f:
        end = os.fstat(f.fileno()).st_size - 64
        h = blake3.blake3()

        def r(n):
            b = f.read(n)
            if len(b) != n:
                raise ValueError("truncated")
            h.update(b)
            return b
        mg = r(len(MAGIC))
        if mg not in (MAGIC, KEEP_MAGIC):
            raise ValueError("not a kept-subtitle file")
        (n,) = struct.unpack(">I", r(4))
        hd = json.loads(r(n))
        if not hd["lo"] <= lo <= hi <= hd["hi"]:
            raise ValueError("kept range does not cover the rebuild")
        audio = {int(k): v for k, v in (hd.get("audio") or {}).items()}
        out, span = [], None

        def skip(n):  # hashed, not held: audio is the bulk of the file
            while n > 0:
                n -= len(r(min(1 << 20, n)))
        while mg == KEEP_MAGIC and f.tell() < end:
            pos, ln = _KREC.unpack(r(_KREC.size))
            fo = f.tell()
            while ln - (f.tell() - fo) > 0:
                r(min(1 << 20, ln - (f.tell() - fo)))
            if pos < hi and pos + ln > lo:
                out.append((pos, ln, fo))
        while mg == MAGIC and f.tell() < end:
            at = f.tell()
            pos, tr = _HEAD.unpack(r(_HEAD.size))
            if tr in audio:
                _t, _fl, _g, gl, dl = _AREC.unpack(r(_AREC.size))
                skip(gl + dl)
                if lo <= pos < hi:
                    if span is None or span.pos != pos:
                        span = Span(path, pos, at, audio)
                        out.append((pos, 0, 0, None, span))
                    span.end = f.tell()
                continue
            t, dur, ln = _SREC.unpack(r(_SREC.size))
            data = r(ln)
            if lo <= pos < hi:
                out.append((pos, tr, t, None if dur < 0 else dur, data))
        if f.tell() != end:
            raise ValueError("truncated")
        sha = r(32).hex()
        if f.read() != h.digest():
            raise ValueError("checksum differs")
        if sha256 and sha != sha256:
            raise ValueError("kept for another file")
    if mg == KEEP_MAGIC:
        return Kept(path, lo, hi, out)
    return {**{int(k): v for k, v in hd["tracks"].items()}, **audio}, out


def covers_subs(stub, id, sha256, n: int) -> bool:
    """True when the kept file beside `stub` puts the original's subtitles back into a rebuild by
    itself: an MP4's or AVI's (every byte but the video samples) or a Matroska's holding at least `n`
    subtitle tracks, kept for `sha256`. Reads the header and the sha only; load() checks the rest."""
    try:
        with open(path_for(stub, id), "rb") as f:
            mg = f.read(len(MAGIC))
            (ln,) = struct.unpack(">I", f.read(4))
            hd = json.loads(f.read(ln))
            f.seek(-64, os.SEEK_END)
            sha = f.read(32).hex()
        if sha256 and sha != sha256:
            return False
        return mg == KEEP_MAGIC or (mg == MAGIC and len(hd.get("tracks") or {}) >= n)
    except (OSError, TypeError, ValueError, AttributeError, struct.error):
        return False

def remove(stub, id) -> None:
    for p in (path_for(stub, id), path_for(stub, id) + ".tmp"):
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass
