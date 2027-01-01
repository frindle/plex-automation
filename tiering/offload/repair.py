"""Rebuild lost articles of an offloaded file from the release's own PAR2 recovery volumes, inside
a background promote (``ops._promote``).

A promote that meets a chunk no copy can give normally fails the row. With a ``Hook`` it parks the
chunk (``Hook.park``) and fills the rest; then ``Hook.run`` rebuilds the lost slices:

1. the NZB (archived with the row) says how many recovery blocks the release has (the vol files'
   names): more lost slices than that is refused before anything is downloaded;
2. every present slice is read back from the local stub (and, for a stored RAR set, the volume's
   head and tail from Usenet: ``UsenetFile.rar_volumes``), checked against the index's MD5, and fed
   to ``par2rec.Repair``; only the vol files needed are fetched;
3. each rebuilt slice must match its MD5 and each rebuilt chunk its BLAKE3 from the chunk list.
   Nothing is written to the stub before all of them hold; the promote's whole-file sha256 and swap
   are unchanged.

A repaired upload is damaged: the runner strikes it (``pending_strike``). The outcome of a try is
kept in kv ``par2_repair:<id>``, so a repair that cannot work is not tried again every night.
"""
from __future__ import annotations

import bisect
import hashlib
import logging
import os
import re
import time

import blake3

from . import par2 as par2_mod
from . import par2rec
from . import state as st
from . import usenet_read as ur

log = logging.getLogger(__name__)

MAX_BAD_CHUNKS = 8  # chunks held in memory (at most 8 x the chunk size) while the fill goes on
BYTES_SHARE = 0.10  # recovery data fetched stays under this share of the file
TRIES = 3  # a try that ended on a Usenet error: this many in TRY_SPAN_S
TRY_SPAN_S = 24 * 3600.0
KEY = "par2_repair:"
OWN = "own_articles:"  # its own tries: a failed read of the upload's articles never uses up the PAR2 way's
_VOL = re.compile(r'\.vol(\d+)[+-](\d+)\.par2', re.I)


class RepairFailed(Exception):
    """The repair did not happen. ``final``: no later try can do better (the upload cannot be
    repaired); otherwise a Usenet error that may pass."""

    def __init__(self, reason: str, final: bool = True, **detail):
        super().__init__(reason)
        self.reason, self.final, self.detail = reason, final, detail


def plan_vols(raw: bytes) -> list[tuple[int, list[str]]]:
    """[(recovery blocks, message-ids)] of the NZB's .par2 volume files, fewest blocks first (the
    count is in the name: name.volSSS+NN.par2). A file whose subject has no such name is left out."""
    out = []
    for subj, ids in ur.nzb_entries(raw):
        m = _VOL.search(subj)
        if m:
            out.append((int(m.group(2)), ids))
    return sorted(out, key=lambda v: v[0])


class _File:
    """One file of the PAR2 set as pieces: [(lo, hi, bytes, 0)] held here or [(lo, hi, None, l0)]
    read from L at l0 (the stub; its bad chunks overlaid). ``None`` pieces: not covered."""

    def __init__(self, desc, base, pieces):
        self.desc, self.base, self.pieces = desc, base, pieces
        self.length = getattr(desc, "length", 0)

    def read(self, off, n, read_l) -> bytes:
        out = bytearray()
        for lo, hi, data, l0 in self.pieces:
            a, b = max(lo, off), min(hi, off + n)
            if a < b:
                out += data[a - lo:b - lo] if data is not None else read_l(l0 + a - lo, b - a)
        return bytes(out)

    def l_ranges(self, lo, hi):
        """The file ranges (a, b) that are L's [lo, hi)."""
        for plo, phi, data, l0 in self.pieces:
            if data is None:
                a, b = max(l0, lo), min(l0 + phi - plo, hi)
                if a < b:
                    yield plo + a - l0, plo + b - l0

    def file_to_l(self, a, z):
        """(l_lo, l_hi, file_lo) for the pieces of L inside the file range [a, z)."""
        for plo, phi, data, l0 in self.pieces:
            x, y = max(plo, a), min(phi, z)
            if data is None and x < y:
                yield l0 + x - plo, l0 + y - plo, x


def _pad(b: bytes, n: int) -> bytes:
    return b + bytes(n - len(b))


def _md5(b: bytes, n: int) -> bytes:
    return hashlib.md5(_pad(b, n)).digest()


def _layout(usenet, index: bytes, stub: str, size: int, read_l, n_holes=0, chunk_size=1, capacity=0):
    """(slice size, set id, [_File] in the Main packet's order, total slices). A file the NZB's
    upload does not hold has no pieces: all its slices count as lost."""
    try:
        S, descs = par2_mod.parse(index)
        sid = par2_mod.set_id(index)
    except par2_mod.Par2Error as e:
        raise RepairFailed("set_mismatch", why=str(e)) from None
    # each lost slice spoils at most this many chunks: a lower bound of the lost slices, before the
    # RAR volumes' ends are fetched for the real count
    per = (S - 1) // chunk_size + 2
    if -(-n_holes // per) > capacity:
        raise RepairFailed("too_many_lost", lost=-(-n_holes // per), capacity=capacity)
    bases, n = [], 0
    for d in descs:
        bases.append(n)
        n += len(d.slices)
    files = [_File(d, b, []) for d, b in zip(descs, bases)]
    same = [i for i, d in enumerate(descs) if d.length == size]
    try:
        if same:  # posted as itself
            if len(same) > 1:
                raise RepairFailed("set_mismatch", why="several descriptions of this length")
            with open(stub, "rb") as f:
                if hashlib.md5(f.read(16 << 10)).digest() != descs[same[0]].md16k:
                    raise RepairFailed("set_mismatch", why="first 16 KiB differ")
            usenet.plain_parts()
            files[same[0]].pieces = [(0, size, None, 0)]
        else:  # a stored RAR set whose volumes the PAR2 describes
            taken = set()
            for start, ln, head, tail in usenet.rar_volumes():
                total = len(head) + ln + len(tail)
                pieces = [(0, len(head), head, 0), (len(head), len(head) + ln, None, start),
                          (len(head) + ln, total, tail, 0)]
                nsl = -(-total // S)
                # which described file this volume is: its first and last slices' MD5s (a lost article
                # spoils some of them, not all)
                have = {k: _md5(_File(None, 0, pieces).read(k * S, S, read_l), S)
                        for k in sorted({0, 1, 2, nsl - 2, nsl - 1}) if 0 <= k < nsl}
                score = {i: sum(descs[i].slices[k] == h for k, h in have.items())
                         for i, d in enumerate(descs) if d.length == total and i not in taken}
                best = max(score.values(), default=0)
                top = [i for i, v in score.items() if v == best]
                if not best or len(top) != 1:
                    raise RepairFailed("set_mismatch", why="a rar volume is not told from the others")
                taken.add(top[0])
                files[top[0]].pieces = pieces
    except par2_mod.Par2Error as e:
        raise RepairFailed("set_mismatch", why=str(e)) from None
    except (ur.ArticleMissing, ur.Permanent) as e:  # gone, damaged or laid out as no try will read
        raise RepairFailed("set_mismatch", why=str(e)[:60]) from None
    except ur.CannotTell as e:
        raise RepairFailed("usenet", final=False, why=str(e)[:60]) from None
    return S, sid, files, n


def _usenet_failed(e):
    gone = isinstance(e, (ur.ArticleMissing, ur.Permanent))
    return RepairFailed("set_mismatch" if gone else "usenet", final=gone, why=str(e)[:60])


def _set(usenet, raw):
    """(recovery volumes, their block count, the PAR2 index) of the upload."""
    vols = plan_vols(raw)
    capacity = sum(n for n, _ in vols)
    if not capacity:
        raise RepairFailed("no_recovery", lost=0, capacity=0)
    try:
        return vols, capacity, usenet.par2_index()
    except ur.CannotTell as e:
        raise _usenet_failed(e) from None


def rebuild(usenet, raw: bytes, stub: str, size: int, bad: dict, digests: list, start: int,
            chunk_size: int, end: int, read=None):
    """({offset: the chunk's right bytes} for each chunk of ``bad`` ({offset: the bytes read from
    the articles, or None}), stats) or RepairFailed. ``usenet``: a UsenetFile of the row's NZB.
    ``read(off, n)``: what the file holds outside ``bad`` (default: the stub)."""
    holes = {o: (min(chunk_size, end - o), d) for o, d in bad.items()}
    fd = os.open(stub, os.O_RDONLY)
    try:
        def read_l(off, n):
            b = bytearray(read(off, n) if read else os.pread(fd, n, off))
            for o, (ln, d) in holes.items():
                a, z = max(o, off), min(o + ln, off + n)
                if a < z:
                    b[a - off:z - off] = d[a - o:z - o] if d is not None else bytes(z - a)
            return bytes(b)
        return _rebuild(usenet, raw, stub, size, holes, digests, start, chunk_size, read_l)
    finally:
        os.close(fd)


def _rebuild(usenet, raw, stub, size, holes, digests, start, chunk_size, read_l):
    vols, capacity, index = _set(usenet, raw)
    S, sid, files, total = _layout(usenet, index, stub, size, read_l, len(holes), chunk_size, capacity)
    # which slices are lost: those of a bad chunk that fail their MD5, and every slice of a file
    # the upload does not hold (every other slice lies in a chunk the chunk list verified)
    lost = set()
    for f in files:
        n = len(f.desc.slices)
        if not f.pieces:
            lost.update(range(f.base, f.base + n))
            continue
        cand = set()
        for o, (ln, _) in holes.items():
            for a, b in f.l_ranges(o, o + ln):
                cand.update(range(a // S, (b - 1) // S + 1))
        lost.update(f.base + k for k in cand if _md5(f.read(k * S, S, read_l), S) != f.desc.slices[k])
    if len(lost) > capacity:
        raise RepairFailed("too_many_lost", lost=len(lost), capacity=capacity)
    if len(lost) * S > size * BYTES_SHARE:
        raise RepairFailed("too_big", lost=len(lost), capacity=capacity)
    blocks: dict = {}
    rep = None

    def try_repair():
        """A Repair over some ``len(lost)`` consecutive blocks fetched so far; None while every such set
        is singular (a PAR2 2.0 matrix can be, for some exponents): the next volume adds more."""
        items = list(blocks.items())
        for r in range(len(items) - len(lost) + 1):
            try:
                return par2rec.Repair(S, total, sorted(lost), items[r:r + len(lost)])
            except par2rec.RepairError as e:
                if "singular" not in str(e):
                    raise RepairFailed("repair_math", why=str(e)[:60]) from None
        return None
    for n, ids in vols:  # fewest blocks first: the least data
        if len(blocks) >= len(lost) and (not lost or rep is not None):
            break
        try:
            blocks.update({e: d for e, d in par2_mod.recovery_blocks(usenet.fetch_parts(ids), sid)
                           if e not in blocks})
        except (par2_mod.Par2Error, ur.ArticleMissing, ur.Permanent):
            continue  # this volume is gone or damaged: the next one
        except ur.CannotTell as e:
            raise RepairFailed("usenet", final=False, lost=len(lost), why=str(e)[:60]) from None
        if lost and len(blocks) >= len(lost):
            rep = try_repair()
    if len(blocks) < len(lost):
        raise RepairFailed("no_recovery", lost=len(lost), capacity=capacity)
    fixed: dict = {}
    if lost:
        if rep is None:
            raise RepairFailed("repair_math", why="every set of blocks is singular")
        try:
            for f in files:
                for k in range(len(f.desc.slices)):
                    if f.base + k not in lost:
                        rep.feed(f.base + k, f.read(k * S, S, read_l))
            fixed = rep.result()
        except par2rec.RepairError as e:
            raise RepairFailed("repair_math", why=str(e)[:60]) from None
    bases = [f.base for f in files]
    chunks = {o: bytearray(d if d is not None else bytes(ln)) for o, (ln, d) in holes.items()}
    for g, b in fixed.items():
        f = files[bisect.bisect_right(bases, g) - 1]
        k = g - f.base
        a, z = k * S, min(k * S + S, f.length)
        if f.pieces and hashlib.md5(b).digest() != f.desc.slices[k]:
            raise RepairFailed("slice_md5", lost=len(lost))
        for l_lo, l_hi, f_lo in f.file_to_l(a, z):
            for o, buf in chunks.items():
                x, y = max(l_lo, o), min(l_hi, o + len(buf))
                if x < y:
                    buf[x - o:y - o] = b[f_lo + x - l_lo - a:f_lo + y - l_lo - a]
    out = {}
    for o, buf in chunks.items():
        want = digests and digests[(o - start) // chunk_size]  # None: no chunk list yet, the slices' MD5 above is the proof
        if want and blake3.blake3(bytes(buf)).digest() != want:
            raise RepairFailed("chunk_b3", lost=len(lost))
        out[o] = bytes(buf)
    return out, {"lost": len(lost), "capacity": capacity, "blocks": len(blocks),
                 "bytes": len(blocks) * S}


def restore_exact(usenet, raw: bytes, lib: str, size: int, chunk_size: int, tmp: str, want: str) -> dict:
    """``tmp`` = ``lib``, a file the upload was rebuilt into (a live stitch), with the upload's bytes put back, written and
    synced; its sha256 must be ``want``. No chunk list says which chunks are bad: every slice is checked against the
    index's MD5 (a local read), the failing ones are read from the articles, and what no article has is rebuilt from
    the recovery volumes with ``rebuild``'s limits: at most MAX_BAD_CHUNKS chunks that are lost (held in memory) and
    BYTES_SHARE recovery data. The stretch the articles make right is streamed, whatever its length. Returns the stats."""
    _vols, capacity, index = _set(usenet, raw)
    fd = os.open(lib, os.O_RDONLY)
    try:
        def read_l(off, n):
            return os.pread(fd, n, off)
        S, _sid, files, _n = _layout(usenet, index, lib, size, read_l, 0, chunk_size, capacity)
        bad = [(f, k) for f in files if f.pieces for k in range(len(f.desc.slices))
               if _md5(f.read(k * S, S, read_l), S) != f.desc.slices[k]]
        spans = sorted({(l_lo, l_hi) for f, k in bad for l_lo, l_hi, _ in f.file_to_l(k * S, k * S + S)})

        def read_g(off, n):  # the file with the articles' bytes where a slice failed (zeros where none has them)
            b = bytearray(read_l(off, n))
            for lo, hi in spans:
                x, y = max(lo, off), min(hi, off + n)
                if x < y:
                    try:
                        b[x - off:y - off] = usenet.read(x, y - x, lenient=True)
                    except ur.CannotTell as e:
                        raise _usenet_failed(e) from None
            return bytes(b)
        lost = sorted({(l_lo, l_hi) for f, k in bad if _md5(f.read(k * S, S, read_g), S) != f.desc.slices[k]
                       for l_lo, l_hi, _ in f.file_to_l(k * S, k * S + S)})
        offs = sorted({o for lo, hi in lost for o in range(lo // chunk_size * chunk_size, hi, chunk_size)})
        if len(offs) > MAX_BAD_CHUNKS:
            raise RepairFailed("too_many_lost", lost=len(offs), capacity=capacity)
        out, stats = rebuild(usenet, raw, lib, size, {o: read_g(o, min(chunk_size, size - o)) for o in offs},
                             None, 0, chunk_size, size, read_g)
        build_exact(lib, out, tmp, chunk_size, want, read_g)
        return {**stats, "chunks": len(out)}
    finally:
        os.close(fd)


def build_exact(lib: str, out: dict, tmp: str, chunk_size: int, want: str, fill) -> None:
    """``tmp`` = ``lib`` with the chunks of ``out`` put in and the rest as ``fill(offset, length)`` has it, written and
    synced; its sha256 must be ``want`` (the file the row had before the stitch), else it is removed and
    RepairFailed('sha_mismatch') says so."""
    h = hashlib.sha256()
    try:
        with open(lib, "rb") as src, open(tmp, "wb") as dst:
            o = 0
            while b := src.read(chunk_size):
                b = out[o] if o in out else fill(o, len(b))
                h.update(b)
                dst.write(b)
                o += chunk_size
            dst.flush()
            os.fsync(dst.fileno())
        if h.hexdigest() != want:
            raise RepairFailed("sha_mismatch")
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_state(db, id):
    return st.kv_get(db, KEY + str(id))


def allowed(state, key, now) -> bool:
    """May a repair be tried for the upload ``key``, given what the last tries left? A try that ended
    for good (the upload cannot be repaired, or it was) is never repeated; one that ended on a Usenet
    error is tried TRIES times a day."""
    if not state or state.get("key") != key:
        return True
    if state.get("final"):
        return False
    return state.get("n", 0) < TRIES or now - state.get("first", now) >= TRY_SPAN_S


class Hook:
    """One promote's repair (``ops.promote(repair=...)``). ``usenet()`` gives the row's UsenetFile
    (None: no provider or no NZB); ``read_nzb(path)`` the NZB's bytes. ``test``: the loss is a test's
    fake (zeros from a test file): nothing is kept in kv, so no later real repair is held back, and the
    upload is never struck."""

    def __init__(self, db, id, nzb_path, read_nzb, usenet, clock=time.time, test=False):
        self.db, self.id, self.nzb_path, self.read_nzb = db, str(id), nzb_path, read_nzb
        self.usenet, self.clock, self.test = usenet, clock, test
        self.bad: dict = {}  # chunk offset -> the bytes read from its articles (or None)
        self.raw = self.key = self.cap = None

    def _open(self) -> bool:
        """The NZB is read, the upload's recent tries allow one, and it has recovery volumes."""
        if self.cap is None:
            self.cap = 0
            try:
                from .qualify import content_key  # lazy: qualify is heavy
                self.raw = self.read_nzb(self.nzb_path) if self.nzb_path else None
                if self.raw:
                    self.key = content_key(self.raw)
                    if allowed(load_state(self.db, self.id), self.key, self.clock()):
                        self.cap = sum(n for n, _ in plan_vols(self.raw))
                        if not self.cap:
                            self._done("no_recovery", True, lost=0, capacity=0)
            except (OSError, EOFError, ValueError):
                self.cap = 0
        return self.cap > 0

    def _done(self, outcome, final, **detail):
        old = load_state(self.db, self.id) or {}
        now = self.clock()
        n, first = old.get("n", 0), old.get("first", now)
        if old.get("key") != self.key or now - first >= TRY_SPAN_S:
            n, first = 0, now  # another upload, or the day's tries are over
        if not self.test:
            st.kv_set(self.db, KEY + self.id, {"key": self.key, "outcome": outcome, "final": final, "ts": now,
                                               "n": n + (outcome == "running"), "first": first, **detail})
        if outcome not in ("repaired", "running"):
            st.log_event(self.db, self.id, "parity_repair_failed", {"reason": outcome, **detail})
            log.warning("%s: PAR2 repair not possible: %s %s", self.id, outcome, detail)

    def park(self, off, data) -> bool:
        """A chunk no copy has: True when it is kept for the repair (the fill goes on), False when
        the promote fails as without one (the upload has no recovery data, too much is lost, or the
        last tries say no)."""
        if not self._open():
            return False
        if len(self.bad) >= min(self.cap, MAX_BAD_CHUNKS):
            self._done("too_many_lost", True, lost=len(self.bad) + 1, capacity=self.cap)
            self.bad.clear()
            return False
        self.bad[off] = data
        return True

    def run(self, stub, size, chunk_size, start, end, digests) -> dict:
        """{offset: right bytes} of every parked chunk, or RepairFailed (state kept)."""
        out, stats = self._go(len(self.bad), lambda u: rebuild(u, self.raw, stub, size, self.bad, digests, start, chunk_size, end))
        self.repaired(len(out), stats)
        return out

    def restore(self, lib, size, chunk_size, tmp, want):
        """After a live stitch: ``tmp`` becomes ``lib`` with the original's exact bytes (sha256 ``want``) and the
        stats are returned; None when no repair is allowed (no recovery data, or the last tries say no);
        RepairFailed (state kept) when it failed. The caller swaps ``tmp`` in, then calls ``repaired``."""
        if not self._open():
            return None

        return self._go(0, lambda u: restore_exact(u, self.raw, lib, size, chunk_size, tmp, want))

    def restore_own(self, lib, chunk_size, tmp, want, ranges):
        """Before `restore`, no recovery volumes needed: ``tmp`` = ``lib`` with the rebuilt ``ranges`` read again from the
        upload's own articles (every article must be there: nothing is ever filled with zeros), checked against ``want``.
        The stats ("lost" 0: the upload lost nothing, so `repaired` never strikes it), or None when not tried (the last tries
        say no) or it failed (the outcome is kept in kv ``own_articles:<id>``, tries counted like the PAR2 way's). A
        success is not final: a viewer can still stop the swap, and the next try builds the file again."""
        try:
            from .qualify import content_key  # lazy: qualify is heavy
            key = content_key(self.read_nzb(self.nzb_path))
            usenet = self.usenet()
        except (OSError, EOFError, ValueError, TypeError):
            return None
        old, now = st.kv_get(self.db, OWN + self.id), self.clock()
        if usenet is None or not allowed(old, key, now):
            return None
        old = old or {}
        fresh = old.get("key") != key or now - old.get("first", now) >= TRY_SPAN_S
        rec = {"key": key, "final": False, "ts": now, "n": 1 if fresh else old.get("n", 0) + 1,
               "first": now if fresh else old.get("first", now)}
        st.kv_set(self.db, OWN + self.id, {**rec, "outcome": "running"})  # counted at once: a crash mid-try is a try
        fd = os.open(lib, os.O_RDONLY)
        try:
            for a, z in ranges:  # a missing article ends the try here, not after most of the file was copied
                for o in range(a, z, chunk_size):
                    usenet.read(o, min(chunk_size, z - o))

            def fill(o, n):
                b = bytearray(os.pread(fd, n, o))
                for a, z in ranges:
                    x, y = max(a, o), min(z, o + n)
                    if x < y:
                        b[x - o:y - o] = usenet.read(x, y - x)
                return bytes(b)
            build_exact(lib, {}, tmp, chunk_size, want, fill)
        except (ur.ArticleMissing, ur.Permanent):
            out = "article_missing"
        except ur.CannotTell:  # a provider that cannot say is no loss
            out = "usenet"
        except RepairFailed as e:
            out = e.reason
        except OSError:
            out = "local"
        else:
            st.kv_set(self.db, OWN + self.id, {**rec, "outcome": "whole"})
            return {"lost": 0, "blocks": 0, "chunks": 0, "bytes": sum(z - a for a, z in ranges)}
        finally:
            os.close(fd)
        st.kv_set(self.db, OWN + self.id, {**rec, "outcome": out, "final": out == "sha_mismatch"})
        log.info("%s: the upload's own articles do not rebuild it: %s", self.id, out)
        return None

    def _go(self, n, fn):
        st.log_event(self.db, self.id, "parity_repair_started", {"chunks": n, "capacity": self.cap})
        self._done("running", False)  # counted at once: a crash mid-try is a try
        usenet = self.usenet()
        try:
            if usenet is None:
                raise RepairFailed("usenet", final=False, why="no provider or NZB")
            return fn(usenet)
        except RepairFailed as e:
            self._done(e.reason, e.final, **e.detail)
            raise
        except OSError as e:  # the stub
            self._done("local", False, why=type(e).__name__)
            raise RepairFailed("local", final=False) from None

    def repaired(self, chunks, stats):
        """The lost bytes are back in the file: the upload is damaged, the runner strikes it."""
        note = {}
        if self.test:
            note = {"test": True, "strike": "skipped: test row"}
            log.warning("%s: test row repaired from PAR2: its upload is not struck", self.id)
        else:
            old = load_state(self.db, self.id) or {}  # none after an own-articles rebuild: no PAR2 try was made
            # nothing was lost (the articles read back after all): the upload is healthy, is never struck and may
            # be repaired when it does lose something
            st.kv_set(self.db, KEY + self.id, {**old, "outcome": "repaired" if stats["lost"] else "intact",
                                               "final": bool(stats["lost"]), "struck": False,
                                               **{k: v for k, v in stats.items() if k != "chunks"}})
        st.log_event(self.db, self.id, "parity_repaired", {"chunks": chunks, "slices": stats["lost"],
                                                          "bytes": stats["bytes"], **note})
        log.warning("%s: %d lost slice(s) rebuilt from PAR2 (%d recovery block(s), %d bytes)",
                    self.id, stats["lost"], stats["blocks"], stats["bytes"])


def prune_held(db, grace_days, now) -> int:
    """Remove the stitched files that repairs moved out of the library (kv ``repair_held``) once ``grace_days``
    passed; only the very file that was moved (its inode). 0 days keeps them. Returns how many went."""
    if grace_days <= 0:
        return 0
    gone = []
    for id, h in (st.kv_get(db, "repair_held") or {}).items():
        try:
            if now - float(h["ts"]) < grace_days * 86400:
                continue
            if os.lstat(h["held"]).st_ino == h["ino"]:
                os.unlink(h["held"])
        except FileNotFoundError:
            pass
        except (OSError, KeyError, ValueError, TypeError):
            continue
        gone.append(id)
    if gone:
        st.kv_update(db, "repair_held", lambda cur: {k: v for k, v in (cur or {}).items() if k not in gone}, {})
    return len(gone)


def pending_strike(db, id):
    """The content key of an upload that was repaired and not struck yet, else None."""
    s = load_state(db, id)
    return s["key"] if s and s.get("outcome") == "repaired" and not s.get("struck") else None


def pending_ids(db) -> list:
    """The row ids whose repaired upload is not struck yet."""
    return [i for i in st.kv_list(db, KEY) if pending_strike(db, i)]


def mark_struck(db, id) -> None:
    s = load_state(db, id)
    if s:
        st.kv_set(db, KEY + str(id), {**s, "struck": True})
