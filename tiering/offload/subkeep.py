"""The original's subtitle packets for an offload's punched range, kept beside the stub.

A live rebuild (livestitch) fills a lost stretch of the middle from another release. Video and
audio come back re-encoded from that release, but a picture subtitle (PGS, VobSub, DVB) cannot be
made from another release's, and another release's text subtitles may be timed or worded
differently. Subtitle packets are small, so the offload keeps the original's packets for the
punched range [lo, hi) and a rebuild puts them back exactly where they were.

File layout: MAGIC, a 4-byte length and a JSON header, one record per packet (cluster position,
track, ticks, duration or -1, length, data), the original's sha256 (32 bytes), then the blake3 of
everything before it. The offload writes it as it reads the file, so no packet is held in memory.

An MP4 keeps more (KeepTap): every byte of [lo, hi) that is no video sample (subtitles, box headers,
and the sound of codecs mp4audio cannot rebuild), as (position, length, data) records under KEEP_MAGIC.
The player holds the moov, so a rebuild must put each of those bytes back where it was; the video
samples are re-encoded. The sound of a codec mp4audio rebuilds is punched too and leaves a hash record
(position, length with HASHED set, 8 bytes): the rebuild copies a donor's identical sample or makes one.
"""

from __future__ import annotations

import bisect
import json
import os
import struct

import blake3

from . import audunits
from . import stitch as sx

MAGIC = b"tierfs-subs\x01"
KEEP_MAGIC = b"tierfs-keep\x01"  # same length as MAGIC
AHASH_MAGIC = b"tierfs-ahsh\x01"  # same length as MAGIC
HDRM_MAGIC = b"tierfs-hdrm\x01"  # same length as MAGIC
_KREC = struct.Struct(">QI")  # position, length
HASHED = 1 << 31  # in a record's length: no data, the 8-byte hash of a punched audio sample of that length
AUDIO_POS = 1 << 63  # a record at this position or above is an audio stream's table (avaudio), not bytes of the file
_REC = struct.Struct(">QHqqI")  # cluster position, track, ticks, duration ticks or -1, data length
MAX_PENDING = 256 << 20  # bytes of one unfinished element held while reading


def path_for(stub, id) -> str:
    return os.path.join(os.path.dirname(stub) or ".", f".subs-{id}")


def ahash_path(stub, id) -> str:
    return os.path.join(os.path.dirname(stub) or ".", f".ahash-{id}")


def hdrm_path(stub, id) -> str:
    return os.path.join(os.path.dirname(stub) or ".", f".hdrm-{id}")


def hevc_tracks(path) -> dict:
    """{track number: NAL length size} of a Matroska file's HEVC video tracks; {} for a file stitch cannot read"""
    try:
        m = sx.MkvLayout(path)
    except Exception:  # noqa: BLE001  # not Matroska, or damaged: nothing to keep
        return {}
    try:
        return {t["number"]: sx.parse_cp(t["codec"], t["private"])["nal_len"]
                for t in m.tracks.values() if t["type"] == 1 and t["codec"] == "V_MPEGH/ISO/HEVC"}
    except Exception:  # noqa: BLE001  # a codec private we cannot read
        return {}
    finally:
        m.f.close()


def audio_tracks(path) -> dict:
    """{track number: codec} of the file's audio tracks; {} for a file stitch cannot read"""
    try:
        m = sx.MkvLayout(path)
    except Exception:  # noqa: BLE001  # not Matroska, or damaged: nothing to record
        return {}
    try:
        return {t["number"]: t["codec"] for t in m.tracks.values() if t["type"] == 2}
    finally:
        m.f.close()


def sub_tracks(path) -> dict:
    """{track number: codec} of the file's subtitle tracks; {} for a file stitch cannot read"""
    try:
        m = sx.MkvLayout(path)
    except Exception:  # noqa: BLE001  # not Matroska, or damaged: nothing to keep
        return {}
    try:
        return {t["number"]: t["codec"] for t in m.tracks.values() if t["type"] == 17}
    finally:
        m.f.close()


class Tap:
    """Writes the packets of `tracks` in the clusters of [lo, hi) to `path` during one sequential
    read of the file: call feed(off, blk) with every block in order, then commit(sha256), and
    close() in any case. On anything it cannot take apart it sets err and keeps nothing."""

    magic = MAGIC

    def __init__(self, lo: int, hi: int, tracks: dict, path: str):
        self.lo, self.hi, self.tracks, self.path = lo, hi, dict(tracks), path
        self.buf, self.base, self.err = bytearray(), lo, None
        self.packets = self.bytes = 0
        self.committed = False
        self.h = blake3.blake3()
        self.f = open(path + ".tmp", "wb")
        hdr = json.dumps({"v": 1, "lo": lo, "hi": hi, "tracks": {str(k): v for k, v in self.tracks.items()}}).encode()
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
        except (ValueError, IndexError, OSError, struct.error) as e:  # struct.error: a track number over 65535
            self._fail(f"unreadable near {self.base}: {e}")

    def commit(self, sha256: str) -> dict:
        """Make the kept file final. Returns what was kept, or {"error": why} and keeps nothing."""
        if self.err is None and not self._complete():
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
        return {"tracks": len(self.tracks), "packets": self.packets, "bytes": self.bytes}

    def close(self) -> None:
        """Drop the unfinished file (a committed one stays)."""
        try:
            self.f.close()
        except OSError:  # close flushes: a write that failed (a full disk) is raised again here
            pass
        if not self.committed:
            for p in (self.path + ".tmp", self.path):
                try:
                    os.unlink(p)
                except FileNotFoundError:
                    pass

    def _complete(self) -> bool:
        return not (self.buf or self.base != self.hi)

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
                for e, a, z in sx.children(buf, ps, pe):
                    if e == sx.BLOCK:
                        blk = (a, z)
                    elif e == sx.BLOCKDUR:
                        dur = int.from_bytes(buf[a:z], "big")
                if blk:
                    self._block(buf, blk[0], blk[1], dur, ts, pos)

    def _block(self, buf, a, b, dur, ts, pos):
        tr, p = sx.read_size(buf, a)
        if tr not in self.tracks:
            return
        if ts is None:
            raise ValueError("block before its cluster's timestamp")
        if buf[p + 2] & 0x06:
            raise ValueError("laced subtitle block")
        rel = int.from_bytes(buf[p:p + 2], "big", signed=True)
        data = buf[p + 3:b]
        self._w(_REC.pack(pos, tr, ts + rel, -1 if dur is None else dur, len(data)) + data)
        self.packets += 1
        self.bytes += len(data)


class HashTap(Tap):
    """Records, for each audio track, the hashes of the codec units (audunits) of every cluster in [lo, hi): one
    record per cluster and track (cluster position, track, ticks of its first block, -1, the units' hashes in
    order). The punched stretch's audio is lost from disk; a rebuild checks a donor release's units against these
    before it copies them, so identical audio is told from similar audio by every unit and not by a sample."""

    magic = AHASH_MAGIC

    def _cluster(self, buf, lo, hi, pos):
        ts, first, got = None, {}, {}
        for eid, ps, pe in sx.children(buf, lo, hi):
            if eid == sx.TIMESTAMP:
                ts = int.from_bytes(buf[ps:pe], "big")
            elif eid in (sx.SIMPLEBLOCK, sx.BLOCKGROUP):
                a, z = ps, pe
                if eid == sx.BLOCKGROUP:
                    a = z = None
                    for e, x, y in sx.children(buf, ps, pe):
                        if e == sx.BLOCK:
                            a, z = x, y
                    if a is None:
                        continue
                tr, p = sx.read_size(buf, a)
                if tr not in self.tracks:
                    continue
                if ts is None:
                    raise ValueError("block before its cluster's timestamp")
                first.setdefault(tr, ts + int.from_bytes(buf[p:p + 2], "big", signed=True))
                got.setdefault(tr, []).append(audunits.unit_hashes(self.tracks[tr], bytes(buf[p + 3:z]), buf[p + 2] & 0x06))
        for tr, hs in got.items():
            data = b"".join(hs)
            self._w(_REC.pack(pos, tr, first[tr], -1, len(data)) + data)
            self.packets += len(data) // audunits.HASH_LEN
            self.bytes += len(data)


class HdrTap(Tap):
    """Advisory tap for the HEVC video tracks `tracks` {number: NAL length size}: per picture, the original's own
    HDR10+ SEI NALs and Dolby Vision RPU NALs (type 62), as 4-byte-length-prefixed NALs in order. A picture with none
    writes no record; one whose NALs equal the track's previous record's writes an empty record (same as that one:
    load() resolves it). A rebuild gives each rebuilt picture the original's values for its display time (kept_meta).
    shortcut: AV1 keeps the donor/repeat metadata, add an OBU tap when an AV1 HDR10+/DV row exists"""

    magic = HDRM_MAGIC

    def __init__(self, lo, hi, tracks, path):
        super().__init__(lo, hi, tracks, path)
        self.prev = {}

    def commit(self, sha256: str) -> dict:
        if self.err is None and not self.packets and self._complete():
            self.close()  # no HDR10+ or RPU anywhere in the range: keep nothing
            return {"records": 0, "bytes": 0}
        r = super().commit(sha256)
        return r if "error" in r else {"records": self.packets, "bytes": os.path.getsize(self.path)}

    def _block(self, buf, a, b, dur, ts, pos):
        tr, p = sx.read_size(buf, a)
        if tr not in self.tracks:
            return
        if ts is None:
            raise ValueError("block before its cluster's timestamp")
        if buf[p + 2] & 0x06:
            raise ValueError("laced video block")
        self._picture(buf, p + 3, b, pos, tr, ts + int.from_bytes(buf[p:p + 2], "big", signed=True))

    def _picture(self, buf, i, end, pos, tr, ticks):
        nl, keep = self.tracks[tr], []
        while i < end:
            ln = int.from_bytes(buf[i:i + nl], "big")
            j = i + nl
            if ln == 0 or j + ln > end:
                raise ValueError("NAL runs past its block")
            ty = (buf[j] >> 1) & 0x3F
            if ty == 62 or ty == 39 and sx._is_hdr10plus_sei(bytes(buf[j:j + ln])):
                keep.append(struct.pack(">I", ln) + bytes(buf[j:j + ln]))
            i = j + ln
        if not keep:
            return
        data = b"".join(keep)
        same = self.prev.get(tr) == data
        self.prev[tr] = data
        self._w(_REC.pack(pos, tr, ticks, -1, 0 if same else len(data)) + (b"" if same else data))
        self.packets += 1
        self.bytes += 0 if same else len(data)


class Mp4HdrTap(HdrTap):
    """HdrTap for an MP4's one video track: `samples` [(offset, size, display ticks)] inside [lo, hi), taken out of
    the stream as their bytes pass (samples interleave with audio and are not cluster-aligned). A record's position
    is its sample's offset."""

    def __init__(self, lo, hi, track, nal_len, samples, path):
        super().__init__(lo, hi, {track: nal_len}, path)
        self.track, self.sp, self.k, self.cur = track, sorted(s for s in samples if s[1]), 0, bytearray()

    def _complete(self):
        return self.k == len(self.sp)

    def feed(self, off, blk):
        if self.err is not None:
            return
        end = off + len(blk)
        try:
            while self.k < len(self.sp):
                o, n, t = self.sp[self.k]
                at = o + len(self.cur)
                if at < off:
                    self._fail("the read skipped bytes")
                    return
                if at >= end:
                    break
                self.cur += blk[at - off:min(o + n, end) - off]
                if len(self.cur) < n:
                    break
                self._picture(self.cur, 0, n, o, self.track, t)
                self.cur, self.k = bytearray(), self.k + 1
        except (ValueError, IndexError, OSError, struct.error) as e:
            self._fail(f"unreadable near {self.base}: {e}")


class TapPair:
    """Taps fed by one read: the subtitle tap and the audio hash tap (either may be None), and an advisory tap
    (HdrTap): its failure is its own result (advisory_result) and never the returned one."""

    def __init__(self, *taps, advisory=None):
        self.taps = [t for t in taps if t is not None]
        self.advisory, self.advisory_result = advisory, None

    def feed(self, off, blk):
        for t in self.taps:
            t.feed(off, blk)
        if self.advisory is not None:
            try:
                self.advisory.feed(off, blk)
            except Exception as e:  # noqa: BLE001  # advisory: whatever it chokes on keeps nothing, the offload goes on
                self.advisory._fail(f"{type(e).__name__}: {e}")

    def commit(self, sha256):
        res = [t.commit(sha256) for t in self.taps]
        if self.advisory is not None:
            try:
                self.advisory_result = self.advisory.commit(sha256)
            except Exception as e:  # noqa: BLE001
                self.advisory_result = {"error": f"{type(e).__name__}: {e}"[:200]}
                self.advisory.close()
        return next((r for r in res if "error" in r), res[0] if res else {})

    def close(self):
        for t in self.taps + ([self.advisory] if self.advisory is not None else []):
            t.close()


class KeepTap(Tap):
    """Tap for an MP4: keeps every byte of [lo, hi) outside `spans`, the video samples there
    [(offset, size)], and `aud`, the punched audio samples [(offset, size)]: those leave a hash record."""

    magic = KEEP_MAGIC

    def __init__(self, lo: int, hi: int, spans, path: str, aud=(), audio=None):
        self.spans = sorted([(o, n, False) for o, n in spans if n] + [(o, n, True) for o, n in aud if n])
        self.k, self.hs, self.hashed = 0, blake3.blake3(), 0
        super().__init__(lo, hi, {}, path)
        for n, tab in sorted((audio or {}).items()):  # an AVI's audio tables: the units' hashes, not their bytes
            self._w(_KREC.pack(AUDIO_POS | n, len(tab)) + tab)

    def commit(self, sha256: str) -> dict:
        r = super().commit(sha256)
        if "error" not in r:
            r["hashed"] = self.hashed
        return r

    def _drain(self):
        buf, at, end = self.buf, self.base, self.base + len(self.buf)
        sp = self.spans
        while at < end:
            while self.k < len(sp) and sp[self.k][0] + sp[self.k][1] <= at:
                self.k += 1
            if self.k < len(sp) and sp[self.k][0] <= at:  # inside a punched sample
                o, n, aud = sp[self.k]
                stop = min(end, o + n)
                if aud:
                    self.hs.update(bytes(buf[at - self.base:stop - self.base]))
                    if stop == o + n:  # the sample may span two reads
                        self._w(_KREC.pack(o, n | HASHED) + self.hs.digest(8))
                        self.hs, self.hashed = blake3.blake3(), self.hashed + 1
                at = stop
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
    ValueError where any of them was not kept (a video sample's). A punched audio sample (hashes:
    {position: (length, 8-byte hash)}) is read from `aud`, {position: bytes} the rebuild made."""

    def __init__(self, path, lo, hi, runs, hashes=None, aud=None, span=None):
        self.path, self.lo, self.hi, self.runs = path, lo, hi, runs  # runs: [(position, length, file offset)]
        self.hashes = hashes or {}  # an MP4's punched audio samples: {position: (length, 8-byte hash)}
        self.aud = aud or {}  # an AVI's {audio stream: table}
        self.klo, self.khi = span or (lo, hi)  # the range the offload kept
        self._pos = [r[0] for r in runs]

    def read(self, p: int, q: int, aud=None) -> bytes:
        out, at = [], p
        with open(self.path, "rb") as f:
            while at < q:
                i = bisect.bisect_right(self._pos, at) - 1
                if i >= 0 and self.runs[i][0] + self.runs[i][1] > at:
                    pos, ln, fo = self.runs[i]
                    n = min(q, pos + ln) - at
                    f.seek(fo + at - pos)
                    b = f.read(n)
                    if len(b) != n:
                        raise ValueError("kept file cut short")
                    out.append(b)
                    at += n
                elif at in self.hashes and aud and at in aud and len(aud[at]) == self.hashes[at][0] and at + len(aud[at]) <= q:
                    out.append(aud[at])
                    at += len(aud[at])
                else:
                    raise ValueError("byte %d was not kept" % at)
        return b"".join(out)


def load(path: str, lo: int, hi: int, sha256: str | None = None):
    """({track: codec}, [(cluster position, track, ticks, duration or None, data)]) for the
    clusters in [lo, hi); for a KeepTap's file a Kept; None when nothing was kept. ValueError when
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
        if mg not in (MAGIC, KEEP_MAGIC, AHASH_MAGIC, HDRM_MAGIC):
            raise ValueError("not a kept-subtitle file")
        (n,) = struct.unpack(">I", r(4))
        hd = json.loads(r(n))
        if not isinstance(hd, dict) or not {"lo", "hi"} <= hd.keys():
            raise ValueError("damaged header")  # the callers treat a ValueError as no file, and log it
        if not hd["lo"] <= lo <= hi <= hd["hi"]:
            raise ValueError("kept range does not cover the rebuild")
        out, hashes, aud = [], {}, {}
        while mg == KEEP_MAGIC and f.tell() < end:
            pos, ln = _KREC.unpack(r(_KREC.size))
            if ln & HASHED:
                hh = r(8)
                if lo <= pos < hi:
                    hashes[pos] = (ln & ~HASHED, hh)
                continue
            fo = f.tell()
            if pos >= AUDIO_POS:
                aud[pos - AUDIO_POS] = r(ln)
                continue
            while ln - (f.tell() - fo) > 0:
                r(min(1 << 20, ln - (f.tell() - fo)))
            if pos < hi and pos + ln > lo:
                out.append((pos, ln, fo))
        last = {}
        while mg in (MAGIC, AHASH_MAGIC, HDRM_MAGIC) and f.tell() < end:
            pos, tr, t, dur, ln = _REC.unpack(r(_REC.size))
            data = r(ln)
            if mg == HDRM_MAGIC:  # an empty record repeats the track's previous one (also before lo: resolved first)
                data = data or last.get(tr)
                if not data:
                    raise ValueError("a repeat with nothing before it")
                last[tr] = data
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
        return Kept(path, lo, hi, out, hashes, aud, (hd["lo"], hd["hi"]))
    return {int(k): v for k, v in hd["tracks"].items()}, out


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


def _header(f):
    """(magic, header, where the records begin) of a kept file."""
    mg = f.read(len(MAGIC))
    (n,) = struct.unpack(">I", f.read(4))
    hd = json.loads(f.read(n))
    if mg not in (MAGIC, KEEP_MAGIC, AHASH_MAGIC, HDRM_MAGIC) or not isinstance(hd, dict) or not {"lo", "hi"} <= hd.keys():
        raise ValueError("not a kept file")
    return mg, hd, f.tell()


def low_taps(stub, id, lo: int, end: int) -> dict:
    """{kept file: tap} for the files beside `stub` that were kept from `end` on and must begin at `lo`: a shorter
    head (ops.shorten) has [lo, end) punched too. Fed with that range and committed, a tap leaves <file>.low for join."""
    from . import mp4stitch
    out = {}
    try:
        for p in (path_for(stub, id), ahash_path(stub, id), hdrm_path(stub, id)):
            if not os.path.exists(p):  # nothing kept at the offload: a rebuild goes without it, as before
                continue
            with open(p, "rb") as f:
                mg, hd, _ = _header(f)
            if hd["lo"] <= lo:  # an earlier try got this far
                continue
            if hd["lo"] != end:
                raise ValueError("a kept file begins at %d, not at the cut" % hd["lo"])
            tracks = {int(k): v for k, v in (hd.get("tracks") or {}).items()}
            if mg == KEEP_MAGIC:
                out[p] = KeepTap(lo, end, mp4stitch.keep_spans(stub, lo, end), p + ".low",
                                 mp4stitch.audio_spans(stub, lo, end))
            elif mg == HDRM_MAGIC and mp4stitch.is_mp4(stub):
                out[p] = Mp4HdrTap(lo, end, *mp4stitch.hdr_samples(stub, lo, end), p + ".low")
            else:
                out[p] = {MAGIC: Tap, AHASH_MAGIC: HashTap, HDRM_MAGIC: HdrTap}[mg](lo, end, tracks, p + ".low")
    except BaseException:
        for t in out.values():
            t.close()
        raise
    return out


def join(path: str, lo: int, sha256: str) -> None:
    """Put the records of <path>.low (low_taps) in front of `path`'s own, in one rename. The file then covers more
    than before, so it is right for the old cut and for the new one."""
    with open(path, "rb") as f, open(path + ".tmp", "wb") as out:
        mg, hd, at = _header(f)
        f.seek(0)
        was, h = blake3.blake3(f.read(at)), blake3.blake3()

        def w(b):
            out.write(b)
            h.update(b)

        def copy(src, until, seen=None):
            while (n := min(1 << 20, until - src.tell())) > 0:
                b = src.read(n)
                if not b:
                    raise ValueError("truncated")
                w(b)
                if seen is not None:
                    seen.update(b)
        hdr = json.dumps({**hd, "lo": lo}).encode()
        w(mg + struct.pack(">I", len(hdr)) + hdr)
        if os.path.exists(path + ".low"):  # none: no HDR10+ or Dolby Vision in the range
            with open(path + ".low", "rb") as g:
                _header(g)
                copy(g, os.fstat(g.fileno()).st_size - 64)
        copy(f, os.fstat(f.fileno()).st_size - 64, was)
        sha = f.read(32)
        was.update(sha)
        if f.read() != was.digest() or sha.hex() != sha256:
            raise ValueError("the kept file is damaged or another file's")
        w(sha)
        out.write(h.digest())
        out.flush()
        os.fsync(out.fileno())
    os.replace(path + ".tmp", path)
    fd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    _unlink(path + ".low")


def _unlink(p) -> None:
    try:
        os.unlink(p)
    except FileNotFoundError:
        pass


def remove(stub, id) -> None:
    for p in (path_for(stub, id), ahash_path(stub, id), hdrm_path(stub, id)):
        for x in ("", ".tmp", ".low", ".low.tmp"):
            _unlink(p + x)
    for x in ("", ".tmp"):
        _unlink(sx.cues_path(stub) + x)
