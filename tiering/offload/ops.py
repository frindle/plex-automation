"""Crash-safe file operations for the offload tier.

offload / demote / promote follow "Offload order" and "Promote order" in
tiering/OFFLOAD_DESIGN.md. The library path L is never unlinked: it is only
ever replaced by an atomic exchange (renameat2 RENAME_EXCHANGE), and the entry
that comes out of the exchange is checked before it is dropped, so a file
that appeared at L meanwhile (an arr upgrade) is put back, never deleted.
Each step is idempotent and the last finished step is recorded in the state
store, so a crashed run resumes by calling the same function again.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import gzip
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import stat as stat_mod
import tempfile
import threading
import time
from collections import ChainMap
import urllib.parse
import urllib.request
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor
from concurrent.futures import wait as _wait_futures
from dataclasses import dataclass
from typing import Callable, NamedTuple, Protocol

import blake3

from . import livestitch, paths, soundprint, subkeep, supervise, torrent, windows
from . import state as st
from .usenet_read import Checked

log = logging.getLogger("tiering.offload")

MIB = 1024 * 1024
TAIL_BASE = 32 * MIB
# a film that opens without sound keeps a longer start, up to this: a silent logo is over by then, and it stays 1 % of a 15 GB film
QUIET_S, QUIET_BYTES = 60.0, 150 * 10 ** 6
SMALL_START = 4 * MIB  # a fully remote file keeps its container's header and this much after it, or `small_start`
CHUNK = 8 * MIB
CHUNK_SIZE = 4 * MIB  # granularity of the chunk list
PUNCH_SLACK = 64 * MIB  # most a punched stub may use past its kept head and tail
TMP_SUFFIX = ".tierfs-tmp"
OFFLOAD_PUNCH_STEP = 6  # the offload step that punches the stub; before it the stub is whole

FALLOC_FL_KEEP_SIZE = 0x01
FALLOC_FL_PUNCH_HOLE = 0x02
RENAME_EXCHANGE = 2
AT_FDCWD = -100


class RemoteReader(Protocol):
    def read_range(self, remote_path: str, offset: int, length: int) -> bytes: ...


class LayoutError(ValueError):
    pass


class OpsError(RuntimeError):
    pass


class ShortRead(ConnectionError):
    """The remote returned fewer bytes than asked."""

    def __init__(self, offset, wanted, got):
        super().__init__(f"short read at {offset}: wanted {wanted}, got {got}")
        self.offset = offset


SHORT_LIMIT = 3  # consecutive attempts that end short at the same offset
# Consecutive promotes that end on a reader error. Each one has already spent the whole
# per-chunk retry budget (TIERING_PROMOTE_RETRY_S, 10 min by default), so three in a row is
# half an hour of the same copy answering nothing, over the runner's growing back-off: the
# same count as SHORT_LIMIT, and too few to call a short outage permanent.
READ_ERROR_LIMIT = 3
# ...and those strikes must also span this long (TIERING_READ_ERROR_SPAN_S): a few hours of
# altmount or network trouble ends several promotes on a read error, and says nothing about
# whether the NZB can still be read. Only then does "failed, remote unreadable" (and with it the
# lost-file flow that deletes the arr's file record) follow.
READ_ERROR_SPAN_S = 24 * 3600.0
# Events the nightly check, the backup list and the register log on a row between two promotes.
# None says the remote was read, so none ends a run of strikes: a row that gets one every night
# (register_unlisted) would otherwise never reach SHORT_LIMIT or READ_ERROR_LIMIT. Any other
# kind still ends the run.
NO_VERDICT_EVENTS = ("alert", "weekly_flag", "twin_lost", "articles_gone", "restore_nzb_lost",
                     "backup_added", "backup_proof", "register_unlisted")
# Fixed `Result.reason` strings for "this remote copy cannot be had": the runner compares
# on these, never on prose (the long text goes to restore_note and the events).
REASON_CHUNK_MISMATCH = "chunk mismatch"
REASON_SHORT_REMOTE = "remote permanently short"
REASON_UNREADABLE = "remote unreadable"
# The stub's own head or tail is damaged and could not be rebuilt. A local problem or a remote
# that answered wrongly: NOT in UNOBTAINABLE_REASONS, so it never starts the lost-file flow.
REASON_STUB_DAMAGED = "stub damaged"
# L holds another tracked row's tierfs link (an arr rename shuffle, a name swap): the promote
# waits at the swap and the runner alerts once (runner.SHUFFLE_REASON is the same string)
REASON_OTHER_ID_LINK = "L is another offloaded id's link; promote waits"
# A chunk of a row that was never hashed holds a run of zeros, and no article could be read to tell whether the file
# has them: not lost. The row stays offloaded with the fill kept (runner.UNDECIDED is the same string)
REASON_UNDECIDED = "zeros nobody can settle; the row stays offloaded"
LOST_RELINK_NOTES = ("lost: re-download pending", "lost: re-download requested")
# a "lost: re-downloaded" row is left out: the arr has a file again, often a new release, so
# relinking the old path would restore a second version next to it
LOST_PREFIX = "lost:"  # redownload.LOST_PREFIX: a row whose arr file record was deleted
UNOBTAINABLE_REASONS = (REASON_CHUNK_MISMATCH, REASON_SHORT_REMOTE, REASON_UNREADABLE)
WANT_SPAN = 64 * MIB  # tierfs asks once per 64 MiB: a want with all of them on disk does not move the fill cursor
SYNC_GROUP_MAX = 16  # chunks written and not yet synced while a rescue exists; then the fill waits for the sync
STITCH_WAIT_LINE_S = 2.0  # a `wait` fill line this often while a live stitch rebuilds
OUTAGE_ALERT_S = 30.0  # a read a viewer waits for that has failed this long is told, once per outage (_fill_middle)
DEFAULT_RETRY_S = 600.0
DEFAULT_STREAM_FETCHES = 6  # chunks fetched at once while someone is watching the file
MAX_STREAM_FETCHES = 32
NEED_FETCHES = 16  # chunks fetched at once while a viewer who jumped, or a watched rebuild, waits for the chunks it needs (TIERING_PROMOTE_NEED_FETCHES)
RETRY_MAX_DELAY = 30.0
DEFAULT_SWITCH_S = 20.0  # a copy that fails a chunk this long gives way to the twin
DEFAULT_HEDGE_S = 10.0  # while watched, a chunk still out after this long is asked of the twin too
# A byte-identical copy from the local torrent client (torrent.py), read at "torrent:<info hash>": a source
# only after this promote found a chunk no Usenet copy has, or Usenet is silent while a viewer waits (TORRENT_LATE_S).
# One read of it polls its pieces this long.
TORRENT_PREFIX = "torrent:"
DEFAULT_TORRENT_WAIT_S = 20.0
TORRENT_SLACK_S = 10.0  # a chunk the torrent brings this long after the viewer reaches it still waits for it
TORRENT_UNKNOWN_ETA_S = 120.0  # what a torrent that cannot tell yet (checking, connecting) is taken to need
TORRENT_VIEWER_LAG_S = 20.0
# a torrent just started: its client may not answer for a moment (the hook's connect holds the socket;
# smoke 2210, 12-19: a seeding torrent's chunk went to a rebuild that then failed). Waited for this long
# while the rebuild's pick runs anyway
TORRENT_START_GRACE_S = 5.0  # Plex's viewOffset (a player reports every ~10 s, read every 10 s) may be this old
TORRENT_LATE_S = 8.0  # a viewer waits and Usenet is silent this long: the torrent is read beside it (players hold about 30 s, tierfs trusts a silent fill 10 s)
FAILED_HOLD_S = 1.5  # a failed line from a spent retry budget stays this long (tierfs polls every 0.2 s at most)
PROBE_CHUNKS = 8  # chunks read once to tell a gone release from a gone chunk (_probe_gone)
PROBE_FETCHES = 4  # of them at once
PROBE_S = 15.0  # a probe read still out after this long counts as unknown
PROBE_BLIND_X = 3  # a probe that has told nothing yet is waited for this many times PROBE_S
ABSENT_GONE_S = 60.0  # "no such file" answers held this long, on two chunks or more and with none read right meanwhile,
# send the whole rest to the rebuild (_rest_gone); a hole of a few articles, or AltMount coming back up, sends its chunks only
FIVE_XX_CAP_S = 180.0  # the last copy's server failing on a chunk this long, while the release a rebuild would read answers, ends the wait
PROBE_AGAIN_S = 120.0  # after a probe found the release there, the next waits this long: a short lost stretch
# comes back wrong chunk by chunk, and a probe for each would hold the fill (and the rebuild's chunks) up
RUN_MAX = 512  # chunks (2 GiB at 4 MiB) a lost run is looked for each way at first (_dead_run); a side still wrong
# there doubles it, RUN_S being the cap (smoke 3798f: a 702 chunk run cut at 512 left the job's B inside it, and
# the chunks its end seam waits for read gone: it was replaced twice, 29 s after it was born, as the fill found them)
RUN_S = 15.0  # the run search's time; what it knows by then is taken
_sleep = time.sleep  # tests patch these two
_mono = time.monotonic


class ChunkMismatch(OpsError):
    def __init__(self, offset, data=None):
        super().__init__(f"chunk at offset {offset} does not match the chunk list")
        self.offset = offset
        self.data = data  # what the chunk's own articles hold (CRC-checked, zeros where gone), when read



class Stopping(Exception):
    """The runner is stopping: a long read or fill ends at its next safe point."""


STOPPED = "the runner is stopping; deferred"  # == runner.STOPPED: a deferral, not a try


class LocalWriteError(Exception):
    """A write to the local stub or the fill file failed (disk full, I/O error). The
    remote is not at fault, so it is never counted as a read error."""

    def __init__(self, e: OSError):
        super().__init__(f"{type(e).__name__}: {e}")
        self.errno = e.errno


@dataclass
class Result:
    ok: bool
    state: str | None
    step: int
    reason: str = ""
    dry_run: bool = False


class Layout(NamedTuple):
    head_len: int
    tail_len: int


def _point(name: str) -> None:
    """Named crash-injection point between syscalls. No-op; tests patch it."""


# --------------------------------------------------------------------------
# layout, ids, atomic writes


def head_share(play_ms, head_min_s: float = 1200.0) -> float:
    """The head share: the smaller of 0.20 and the share that holds head_min_s of play.
    0.20 when play time is unknown."""
    if not play_ms or play_ms <= 0:
        return 0.20
    return min(0.20, head_min_s * 1000.0 / play_ms)


def small_start(size, play_ms) -> int:
    """What a fully remote file keeps after its header. More for a big picture rate: before the first picture about 22 s
    of play are read, and the slowest stream measured brings 70 MB in 4.5 s (15.6 MB/s, two films, job 4921)."""
    return max(SMALL_START, int(size * 22_000 / play_ms) - 70 * 10 ** 6 if play_ms else 0)


def small_head(path, play_ms=None) -> int:
    """The local start of a fully remote file (`path`, or a stitch.RangeFile over a release that is still on Usenet): all before its first picture (header, track facts, an index at the
    front) and `small_start` after it, but never less film than a live rebuild at its end needs (stitch.BEFORE_GAP_S: of 33
    4K files 12 kept under 5 s). ValueError: no picture index, so nothing could be rebuilt either."""
    from . import stitch
    lay = stitch.open_layout(path)
    try:
        cues = lay.vcues()
        t0, first = min(cues, key=lambda c: c[1])
        far = next((p for t, p in cues if (t - t0) * lay.scale >= stitch.BEFORE_GAP_S * stitch.NS), first)
        return max(far, first + small_start(getattr(path, "size", None) or os.path.getsize(path), play_ms))
    finally:
        lay.f.close()


def heard_head(path, head, end) -> int | None:
    """`head` (small_head), or, when the film opens too quietly to line up a live rebuild of the gap behind it, the next
    jump point before `end` with sound enough. None: there is none within QUIET_S of film and QUIET_BYTES more."""
    from . import stitch
    lay = stitch.open_layout(path)
    try:
        at = [(t * lay.scale / stitch.NS, p) for t, p in lay.vcues() if head <= p < min(end, head + QUIET_BYTES)]
    finally:
        lay.f.close()
    p = stitch.heard_from(path, [c for c in at if c[0] - at[0][0] <= QUIET_S]) if at else None
    return head if at and p == at[0][1] else p


def is_small(manifest_dir, id) -> bool:
    """Does the file keep only its smallest part (TIERING_FULLY_REMOTE when it was cut down)?"""
    try:
        with open(manifest_path(manifest_dir, id)) as f:
            return bool(json.load(f).get("small"))
    except (OSError, ValueError, TypeError):
        return False


def same_chunks(reader, remote, manifest_dir, id) -> bool:
    """Is what is behind `remote` the offloaded file `id`? Six of its chunks from start to end, by our chunk list."""
    with open(manifest_path(manifest_dir, id)) as f:
        man = json.load(f)
    with open(chunks_path(manifest_dir, id), "rb") as f:
        blob = f.read()
    n, cs, end = len(blob) // 32, man["chunk_size"], man["size"] - man["tail_len"]
    if not n or blake3.blake3(blob).hexdigest() != man["chunks_b3"]:
        return False
    for k in sorted({(n - 1) * i // 5 for i in range(6)}):
        off = man["head_len"] + k * cs
        if blake3.blake3(reader.read_range(remote, off, min(cs, end - off))).digest() != blob[32 * k:32 * k + 32]:
            return False
    return True


def small_tail(path, size: int) -> int:
    """The tail of a new offload: from the last picture that can be jumped to, so the index behind it stays local, and
    never more than today's 32 MiB. Today's while TIERING_FULLY_REMOTE is off, or the index cannot be read."""
    tail = TAIL_BASE + size % MIB
    if os.environ.get("TIERING_FULLY_REMOTE", "").strip() != "1":
        return tail
    from . import stitch
    try:
        lay = stitch.open_layout(path)
        try:
            return min(tail, size - max(p for _t, p in lay.vcues()) // MIB * MIB)
        finally:
            lay.f.close()
    except Exception as e:  # noqa: BLE001  # as seam_cut: a parse failure only means today's tail
        log.info("%s: the tail stays %d bytes (%s)", path, tail, type(e).__name__)
        return tail


def plan_layout(lib_path, size: int, head_frac: float = 0.20, tail: int | None = None) -> Layout:
    """head_len = ceil(size * head_frac) rounded up to 1 MiB;
    tail_len = 32 MiB + size mod 1 MiB (or `tail`, see small_tail), so the middle is 1 MiB aligned."""
    if size <= 0:
        raise LayoutError(f"{lib_path}: empty file")
    head = -(-int(size * head_frac * 1000000) // 1000000)  # ceil, tolerant of float noise
    head = max(1, head)
    head = -(-head // MIB) * MIB
    tail = TAIL_BASE + size % MIB if tail is None else tail
    if head + tail >= size:
        raise LayoutError(
            f"{lib_path}: size {size} too small (head {head} + tail {tail} >= size)"
        )
    return Layout(head, tail)


def new_id(db=None) -> str:
    """16 lowercase hex chars, random, never reused (checked against the db)."""
    while True:
        i = secrets.token_hex(8)
        if db is None or st.get(db, i) is None:
            return i


def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_atomic(final: str, data: bytes) -> None:
    """Temp file in the same dir, fsync, rename, fsync of the dir."""
    tmp = f"{final}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        at = 0
        while at < len(data):  # a short write (a nearly full disk) raises nothing: never rename a cut file into place
            at += os.write(fd, data[at:])
        os.fsync(fd)
    except BaseException:
        _rm(tmp)
        raise
    finally:
        os.close(fd)
    os.rename(tmp, final)
    _fsync_dir(os.path.dirname(final) or ".")


def manifest_path(manifest_dir, id) -> str:
    return os.path.join(str(manifest_dir), f"{id}.json")


def chunks_path(manifest_dir, id) -> str:
    return os.path.join(str(manifest_dir), f"{id}.chunks")


def fill_path(manifest_dir, id) -> str:
    return os.path.join(str(manifest_dir), f"{id}.fill")


def write_manifest(manifest_dir, manifest: dict) -> str:
    final = manifest_path(manifest_dir, manifest["id"])
    _write_atomic(final, json.dumps(manifest, sort_keys=True).encode())
    return final


def write_chunks(manifest_dir, id, blob: bytes) -> str:
    final = chunks_path(manifest_dir, id)
    _write_atomic(final, blob)
    return final


def _rm(path):
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)


# --------------------------------------------------------------------------
# low-level helpers


def _dev(path) -> int:
    return os.stat(path).st_dev


def _same_inode(a: os.stat_result, b: os.stat_result) -> bool:
    return a.st_dev == b.st_dev and a.st_ino == b.st_ino


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def punch_hole(fd: int, offset: int, length: int) -> None:
    if length <= 0:
        return
    libc = _libc()
    libc.fallocate.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_longlong, ctypes.c_longlong]
    libc.fallocate.restype = ctypes.c_int
    rc = libc.fallocate(fd, FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE, offset, length)
    if rc != 0:
        e = ctypes.get_errno()
        raise OSError(e, f"fallocate(PUNCH_HOLE) failed: {os.strerror(e)}")


def exchange_available() -> bool:
    try:
        _libc().renameat2  # noqa: B018
        return True
    except AttributeError:
        return False


def _exchange(a: str, b: str) -> None:
    """Atomically swap two directory entries (renameat2 RENAME_EXCHANGE)."""
    windows.touch(a, b)  # a ctypes call: the audit hook cannot see it
    libc = _libc()
    fn = libc.renameat2
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    if fn(AT_FDCWD, os.fsencode(a), AT_FDCWD, os.fsencode(b), RENAME_EXCHANGE) != 0:
        e = ctypes.get_errno()
        raise OSError(e, f"renameat2(RENAME_EXCHANGE) failed: {os.strerror(e)}", a, b)


REAL_FS = frozenset({"xfs", "btrfs", "ext4", "zfs", "tmpfs"})


def _unescape_mount(s: str) -> str:
    out, i = [], 0
    while i < len(s):
        if s[i] == "\\" and i + 4 <= len(s) and s[i + 1:i + 4].isdigit():
            out.append(chr(int(s[i + 1:i + 4], 8)))
            i += 4
        else:
            out.append(s[i])
            i += 1
    return "".join(out)


def fs_type_of(path, mountinfo: str | None = None) -> str | None:
    """File system type of the longest mount point that holds `path`, read from
    /proc/self/mountinfo (or the given text). None if it cannot be determined."""
    if mountinfo is None:
        try:
            with open("/proc/self/mountinfo") as f:
                mountinfo = f.read()
        except OSError:
            return None
    path = os.path.realpath(str(path))
    best = None
    for line in mountinfo.splitlines():
        left, sep, right = line.partition(" - ")
        fields = left.split()
        if not sep or len(fields) < 5 or not right.split():
            continue
        mp = _unescape_mount(fields[4])
        base = mp.rstrip("/")
        if mp == "/" or path == mp or path.startswith(base + "/"):
            if best is None or len(mp) >= len(best[0]):  # a later line stacks on top
                best = (mp, right.split()[0])
    return best[1] if best else None


def _fs_type(path) -> str | None:
    return fs_type_of(path)


def _require_real_fs(*paths) -> None:
    """Refuse to work through a union or FUSE layer (see "Real file system only")."""
    for p in paths:
        t = _fs_type(p)
        if t is None:
            raise OpsError(f"{p}: cannot determine the file system type; refusing")
        if t not in REAL_FS:
            raise OpsError(f"{p}: file system type {t!r} is not a real disk file system; refusing")


def _try_exchange(tmp: str, lib: str) -> None:
    """_exchange, but a file system without RENAME_EXCHANGE leaves L untouched."""
    try:
        _exchange(tmp, lib)
    except OSError as e:
        if e.errno in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise OpsError("file system lacks RENAME_EXCHANGE") from e
        raise


def _rm_our_symlink(tmp: str, id: str, lib: str) -> None:
    """Remove tmp if it is a symlink we made for this id (never a regular file)."""
    ext = os.path.splitext(lib)[1]
    with contextlib.suppress(OSError):
        if os.path.islink(tmp) and os.path.basename(os.readlink(tmp)) == f"{id}{ext}":
            os.unlink(tmp)


class _Acc:
    """What a sequential read adds up to besides the sha256: blake3 of head and tail and the
    chunk list (blake3 per CHUNK_SIZE piece of the middle). Blocks come in order from 1 MiB marks."""

    def __init__(self, size, head_len, tail_len):
        self.head_len, self.mid_end = head_len, size - tail_len
        self.hb, self.tb = blake3.blake3(), blake3.blake3()
        self.chunks, self.cur, self.cur_len = [], None, 0

    def feed(self, off, blk):
        if off < self.head_len:
            self.hb.update(blk)
        elif off < self.mid_end:
            if self.cur is None:
                self.cur, self.cur_len = blake3.blake3(), 0
            self.cur.update(blk)
            self.cur_len += len(blk)
            if self.cur_len >= CHUNK_SIZE or off + len(blk) >= self.mid_end:
                self.chunks.append(self.cur.digest())
                self.cur = None
        else:
            self.tb.update(blk)

    def facts(self, sha256, dev, ino, size, mtime_ns) -> dict:
        return {"sha256": sha256, "head_b3": self.hb.hexdigest(), "tail_b3": self.tb.hexdigest(),
                "chunks": b"".join(self.chunks), "dev": dev, "ino": ino, "size": size, "mtime_ns": mtime_ns}


def _scan(path, size, head_len, tail_len, tap=None, label="", stop=None) -> dict:
    """One sequential read: sha256 of the file, blake3 of head and tail, and
    the chunk list (blake3 per CHUNK_SIZE piece of the middle). Refuses if the
    file changed while it was read. tap.feed(off, block) sees every block."""
    sha, acc = hashlib.sha256(), _Acc(size, head_len, tail_len)
    t0 = last = time.monotonic()
    with open(path, "rb") as f:
        s0 = os.fstat(f.fileno())
        if s0.st_size != size:
            raise OpsError(f"{path}: size {s0.st_size} != expected {size}")
        off = 0
        while off < size:
            if stop is not None and stop():  # nothing is changed yet: the stub is still a whole link of L
                raise Stopping()
            blk = f.read(min(MIB, size - off))  # regions start on 1 MiB boundaries
            if not blk:
                raise OpsError(f"{path}: short read at {off}")
            sha.update(blk)
            if tap is not None:
                tap.feed(off, blk)
            acc.feed(off, blk)
            off += len(blk)
            now = time.monotonic()
            if now - last >= 60:
                last = now
                log.info("scan %s: %.1f of %.1f GB, %.0f MB/s", label, off / 1e9, size / 1e9,
                         off / 1e6 / max(now - t0, 1e-9))
        s1 = os.fstat(f.fileno())
    if (s1.st_size, s1.st_mtime_ns) != (s0.st_size, s0.st_mtime_ns):
        raise OpsError(f"{path}: modified while it was being hashed")
    secs = time.monotonic() - t0
    log.info("scan %s: %.1f GB in %.0fs (%.0f MB/s)", label, size / 1e9, secs, size / 1e6 / max(secs, 1e-9))
    return acc.facts(sha.hexdigest(), s0.st_dev, s0.st_ino, s0.st_size, s0.st_mtime_ns)


def _sha256_file(path, stop=None, pause=None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            if stop is not None and stop():
                raise Stopping()
            if pause is not None:
                pause()  # a promote nobody watches reads slowly while a viewer plays from this disk
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _b3_range(path, offset: int, length: int, h=None, undo=None) -> str:
    """blake3 of [offset, offset+length). `undo`: sorted [(position, byte)] put back over what
    the file holds (the original bytes under a live stitch's patches)."""
    h = h or blake3.blake3()
    with open(path, "rb") as f:
        f.seek(offset)
        left, pos = length, offset
        while left > 0:
            b = f.read(min(CHUNK, left))
            if not b:
                raise OpsError(f"{path}: short read hashing range")
            h.update(livestitch.put_back(b, pos, undo) if undo else b)
            left -= len(b)
            pos += len(b)
    return h.hexdigest()


def _hash_ranges(path, ranges, undo, stop=None, pause=None):
    """One read of the whole file: its sha256, and {(lo, hi): the blake3 digest of [lo, hi) with the
    undo bytes put back, None when the file ends before hi}. `ranges`: sorted, not overlapping."""
    sha, out, pos = hashlib.sha256(), {}, 0
    with open(path, "rb") as f:
        def to(end, h=None):  # False when the file ends first; None: on to the end of the file
            nonlocal pos
            while end is None or pos < end:
                if stop is not None and stop():
                    raise Stopping()
                if pause is not None:
                    pause()
                b = f.read(CHUNK if end is None else min(CHUNK, end - pos))
                if not b:
                    return False
                sha.update(b)
                if h is not None:
                    h.update(livestitch.put_back(b, pos, undo) if undo else b)
                pos += len(b)
            return True
        for lo, hi in ranges:
            h = blake3.blake3()
            # an empty range is never short, as in _b3_range
            out[lo, hi] = h.digest() if lo == hi or (pos <= lo < hi and to(lo) and to(hi, h)) else None
        to(None)
    return sha.hexdigest(), out


def _sha256_stitched(stub, row, mpath, cpath, spans, undo, edges, stop=None, pause=None) -> tuple:
    """(the stub's sha256, why) from ONE read of the file: a second whole read for the check was
    half of the silent wait after a stitched fill. why is "" when the hash is the row's, or when
    every byte of a stitched stub outside its rebuilt stretches is the original's,
    with the original bytes put back under the patches: the ends hash to the manifest's, every
    chunk no stretch touches to the chunk list, and the bytes beside a stretch in a chunk it
    touches to the hash its rebuild kept (`edges`: {(lo, hi): blake3 hex}). Else what differs."""
    try:
        with open(mpath) as f:
            man = json.load(f)
        with open(cpath, "rb") as f:
            blob = f.read()
    except (OSError, ValueError) as e:
        return _sha256_file(stub, stop, pause), f"manifest or chunk list unreadable: {e}"
    cs = int(man.get("chunk_size") or 0)
    if cs <= 0 or (len(blob) != 32 * -(-(row["size"] - row["tail_len"] - row["head_len"]) // cs) if man.get("pending")
                   else blake3.blake3(blob).hexdigest() != man.get("chunks_b3")):
        return _sha256_file(stub, stop, pause), "chunk list does not match the manifest"
    want = []  # the ranges the check asks for: a first walk that takes every one as matching
    _stitch_problem(row, man, cs, blob, spans, edges, lambda lo, hi, *_: want.append((lo, hi)) or True)
    got, b3 = _hash_ranges(stub, sorted(set(want)), sorted(undo), stop, pause)
    if got == row["sha256"]:  # the hash the row keeps: nothing to judge
        return got, ""

    def same(lo, hi, digest, short_ok=False):
        d = b3[lo, hi]
        if d is None and not short_ok:
            raise OpsError(f"{stub}: short read hashing range")
        return d is not None and d.hex() == digest
    return got, _stitch_problem(row, man, cs, blob, spans, edges, same)


def _stitch_problem(row, man, cs, blob, spans, edges, same) -> str:
    """_sha256_stitched's check. `same(lo, hi, blake3 hex, short_ok=False)`: do the bytes [lo, hi),
    the original ones put back under the patches, hash to that."""
    size, hl, tl = row["size"], row["head_len"], row["tail_len"]
    if not same(0, hl, man.get("head_b3")):
        return "head differs from the original"
    if not same(size - tl, size, man.get("tail_b3")):
        return "tail differs from the original"
    for k in range(len(blob) // 32):
        lo = hl + k * cs
        hi = min(lo + cs, size - tl)
        near = [(a, b) for a, b in spans if lo < b and a < hi]
        if len(near) > 1:
            return f"chunk at {lo} holds bytes of two stretches"
        if near:  # the stretch has no original to compare with; the bytes beside it do
            a, b = near[0]
            for p, q in ((lo, min(hi, a)), (max(lo, b), hi)):
                if p < q and not same(p, q, edges.get((p, q))):
                    return f"bytes at {p} beside a stretch differ from the original"
            continue
        if not same(lo, hi, blob[32 * k:32 * k + 32].hex(), True):  # a short chunk differs, as before
            return f"chunk at {lo} differs from the original"
    return ""


def seam_cut(path, size: int, head_len: int, tail_len: int):
    """(lo, hi) for a Matroska file: the first video cue cluster at or after head_len and
    the last one at or before the tail (for an MP4 the video's sync samples, the moov never cut). Punching only [lo, hi) keeps the two seams
    [head_len, lo) and [hi, size - tail_len) on disk, so a lost middle can be rebuilt
    from another release starting and ending on a cluster start (stitch.py) and the
    rebuild never needs a byte of the old middle. None for anything else (no cues, not
    Matroska, a cut that would keep less than half the middle punched): the whole middle
    is punched as before."""
    from . import stitch
    mid_end = size - tail_len
    try:
        lay = stitch.open_layout(path)
        try:
            pos = [p for _t, p in lay.vcues() if head_len <= p <= mid_end]
            moov = getattr(lay, "moov", None)
        finally:
            lay.f.close()
    except Exception as e:  # any parse failure only means no seams
        log.info("%s: no cue-aligned punch (%s: %s)", path, type(e).__name__, e)
        return None
    if len(pos) < 2:
        return None
    lo, hi = min(pos), max(pos)
    if moov and lo < moov[1] and moov[0] < hi:
        return None
    if hi - lo < (mid_end - head_len) // 2 and not moov:  # an AVI or MP4 with no cut stays local: any cut saves more than none
        return None
    return lo, hi


def seams_b3(path, size: int, head_len: int, tail_len: int, lo: int, hi: int) -> str:
    """one blake3 over both seams, the low one first"""
    h = blake3.blake3()
    _b3_range(path, head_len, lo - head_len, h)
    return _b3_range(path, hi, size - tail_len - hi, h)


def punch_range(row) -> tuple[int, int]:
    """[lo, hi) the offload punched: the cue-aligned cut when the row has one, else the
    whole middle"""
    lo, hi = row.get("punch_lo"), row.get("punch_hi")
    if lo is not None and hi is not None:
        return int(lo), int(hi)
    return int(row["head_len"]), int(row["size"]) - int(row["tail_len"])


def scan_open_holders(path, ignore_comm=("tierfs",), ignore_unreadable=False) -> list[int]:
    """Pids holding `path`'s inode open, from /proc/*/fd. Fails closed:
    - a process whose fd table cannot be read counts as a holder
      (ignore_unreadable=True is for tests running unprivileged);
    - TIERING_PROC_CANARY is a comma list of process names (comm, cut to 15
      characters, e.g. the media server and shfs); every one must be visible; if it is unset or not visible the answer is "not
      clear" (pid -1), because the scan then cannot see the processes that
      matter (wrong PID namespace).
    Ignores this process and ignore_comm (tierfs preads head and tail only).
    Needs root or CAP_SYS_PTRACE, and a PID namespace shared with the media
    server."""
    target = os.stat(path)
    me = os.getpid()
    canaries = [c.strip() for c in (os.environ.get("TIERING_PROC_CANARY") or "").split(",")
                if c.strip()]
    seen_canary: set = set()
    holders = []
    for name in os.listdir("/proc"):
        if not name.isdigit() or int(name) == me:
            continue
        pid = int(name)
        try:
            with open(f"/proc/{name}/comm", errors="replace") as f:  # cut at 15 bytes, maybe inside a character
                comm = f.read().strip()
        except PermissionError:
            if not ignore_unreadable:
                holders.append(pid)
            continue
        except OSError:
            continue  # process went away
        if comm in canaries:
            seen_canary.add(comm)
        if comm in ignore_comm:
            continue
        try:
            fds = os.listdir(f"/proc/{name}/fd")
        except PermissionError:
            if not ignore_unreadable:
                holders.append(pid)
            continue
        except OSError:
            continue
        for fd in fds:
            try:
                s = os.stat(f"/proc/{name}/fd/{fd}")
            except PermissionError:
                if not ignore_unreadable:
                    holders.append(pid)
                    break
                continue
            except OSError:
                continue
            if _same_inode(s, target):
                holders.append(pid)
                break
    if not canaries:
        log.warning("open check: TIERING_PROC_CANARY is not set; cannot call the file clear")
        holders.append(-1)
    elif seen_canary != set(canaries):
        log.warning("open check: canary process(es) %r not visible; cannot call the file clear",
                    sorted(set(canaries) - seen_canary))
        holders.append(-1)
    return holders


# shortcut: the movers work 03:00-06:00, so an older run is taken for paused or stuck: what pauses it (a restore
# without room, a parity check) can last for days and must not hold offloading that long. Tell a pause by its
# files if a mover ever works longer than this.
MOVER_MAX_S = 6 * 3600


def mover_running(proc="/proc") -> str:
    """The name of the box's mover (Unraid's, Mover Tuning's or the glacier mover) while one runs that began
    within MOVER_MAX_S, a paused one too; "" when none does. Needs the host's PID namespace, like scan_open_holders."""
    with open(f"{proc}/uptime") as f:
        oldest = (float(f.read().split()[0]) - MOVER_MAX_S) * os.sysconf("SC_CLK_TCK")
    for pid in filter(str.isdigit, os.listdir(proc)):
        try:
            with open(f"{proc}/{pid}/comm", errors="replace") as f:  # cut at 15 bytes, maybe inside a character
                if f.read().strip() not in ("bash", "mover", "mover.old", "age_mover", "glacier-mover.s"):
                    continue  # reading the cmdline of a stuck program can hang
            with open(f"{proc}/{pid}/cmdline", "rb") as f:
                argv = f.read().split(b"\0")  # all are scripts: interpreter, path, arguments
            with open(f"{proc}/{pid}/stat", "rb") as f:
                if int(f.read().rpartition(b")")[2].split()[19]) < oldest:  # its start, in clock ticks since boot
                    continue
        except OSError:
            continue  # process went away
        name = os.path.basename(argv[1]) if len(argv) > 1 else b""
        if (name in (b"mover", b"mover.old", b"age_mover") and b"watchdog" not in argv  # cron, every 5 minutes
                or name == b"glacier-mover.sh" and b"--apply" in argv):  # without it: a dry run
            return name.decode()
    return ""


def _is_symlink_to(path, target) -> bool:
    """path is a symlink into the tierfs mount for this id. Matched on the entry's
    basename (<id><ext>), as promote does, so a mount spelled another way (a
    trailing "/.", a bind alias) still counts as ours."""
    return os.path.islink(path) and os.path.basename(os.readlink(path)) == os.path.basename(
        str(target))


def _norm_mount(p) -> str:
    return os.path.normpath(os.path.abspath(str(p)))


def _path_pairs(path_map):
    if path_map is None:
        path_map = os.environ.get("TIERING_PATH_MAP", "")
    if isinstance(path_map, str):
        return paths.parse_path_map(path_map)
    return list(path_map)


def _resolve_lib(share, path_map):
    """(disk_path, "") or ("", refusal). With no map the path is used as is;
    with one, exactly one existing disk path must come out."""
    try:
        pairs = _path_pairs(path_map)
    except ValueError as e:
        return "", f"bad TIERING_PATH_MAP: {e}"
    if not pairs:
        return str(share), ""
    cands = paths.disk_paths(share, pairs)
    if len(cands) != 1:
        return "", (f"{share}: maps to {len(cands)} disk paths; refusing "
                    "(a file must be on exactly one disk)")
    return cands[0], ""


def _pick_stub_root(lib, stub_root):
    """(stub_root, "") or ("", refusal). A given stub_root is used as is (its
    same-device check stays in _check_fresh). Otherwise TIERFS_STUB_ROOTS is
    matched by st_dev against the directory of the resolved disk path."""
    if stub_root:
        return str(stub_root), ""
    try:
        roots = paths.stub_roots(os.environ.get("TIERFS_STUB_ROOTS", ""))
    except ValueError as e:
        return "", f"bad TIERFS_STUB_ROOTS: {e}"
    if not roots:
        return "", "stub_root not given and TIERFS_STUB_ROOTS unset"
    try:
        dev = _dev(os.path.dirname(lib) or ".")
    except OSError as e:
        return "", f"cannot stat the directory of L: {e}"
    match = []
    for r in roots:
        try:
            if _dev(r) == dev:
                match.append(r)
        except OSError:
            continue
    if len(match) != 1:
        return "", (f"{len(match)} stub roots in TIERFS_STUB_ROOTS are on the same disk as "
                    f"{lib}; need exactly one")
    return match[0], ""


def _record(db, id, step, state, hook):
    """Promote step marker. Like `_record_off` it writes only while the row is still in
    `state`: a row another thread failed (a bad_chunk, the lost-file flow) keeps its mark."""
    if not st.update_if(db, id, state, step=step):
        raise _StateMoved(f"row left state {state} before step {step}")
    if hook is not None:
        hook(step)


class _StateMoved(Exception):
    """The row is no longer in the state this offload expects (someone failed it)."""


def _record_off(db, id, step, hook):
    """Offload step marker. It only writes while the row is still `offloading`, so a
    row another thread set to failed (a bad_chunk) is not overwritten."""
    if not st.update_if(db, id, "offloading", step=step):
        raise _StateMoved(f"row left state offloading before step {step}")
    if hook is not None:
        hook(step)


GIVE_WAY = "give way"  # `urgent()`'s answer for a head start while a watched file is fetched: rebuild what is gone, fetch as if unwatched


def _hot(urgent) -> bool:
    now = urgent and urgent()
    return bool(now) and now != GIVE_WAY


def _fail(db, id, reason, **detail):
    log.error("%s: %s", id, reason)
    st.set_state(db, id, "failed", restore_note=reason[:500])
    st.log_event(db, id, "failed", {"reason": reason, **detail})


def _stall(db, id, kind, reason, state, step):
    """Resumable stop: state is left alone so the same call can retry."""
    log.warning("%s: %s", id, reason)
    st.log_event(db, id, kind, {"reason": reason})
    return Result(False, state, step, reason)


def _stall_players(db, id, fpath, head_len, kind, reason, step):
    """A resumable stop that no player can wait out (the local disk is full or unwritable):
    the waiting players get their error now, as for a read error, not after TIERFS_WAIT_S. The
    line is taken off again after FAILED_HOLD_S so the next read asks for the file again."""
    res = _stall(db, id, kind, reason, "promoting", step)
    _mark_failed(fpath, head_len)
    _sleep(FAILED_HOLD_S)
    _drop_failed_lines(fpath)
    return res


def _no_exchange() -> str:
    return "" if exchange_available() else "renameat2 is unavailable; refusing to swap"


def _lock_dir(db) -> str:
    """The per-id lock files' directory, beside the state db."""
    row = db.execute("PRAGMA database_list").fetchone()
    dbfile = row["file"] if row and row["file"] else ""
    base = os.path.join(os.path.dirname(dbfile) if dbfile else tempfile.gettempdir(), "locks")
    os.makedirs(base, exist_ok=True)
    return base


@contextlib.contextmanager
def _id_lock(db, id):
    """Non-blocking per-id flock, kept beside the state db. Yields True if held."""
    fd = os.open(os.path.join(_lock_dir(db), f"{id}.lock"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                yield False
                return
            raise
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


_BUSY = "busy: another operation holds the lock for this id"


@contextlib.contextmanager
def grab_lock(db, id):
    """Held (shared, so several at once) while a live switch, substitute or restore works
    on `id` and may still move its players onto another file: `sync_fill_failed` writes
    no `failed` line meanwhile, so a player waiting on the stub keeps waiting for it. Any
    process can hold it; the runner checks it with `grab_running`."""
    fd = os.open(os.path.join(_lock_dir(db), f"{id}.grab"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def grab_running(db, id) -> bool:
    """True while some process (this one included) holds `grab_lock` for `id`."""
    try:
        fd = os.open(os.path.join(_lock_dir(db), f"{id}.grab"), os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                return True
            raise
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def fill_has_failed(path) -> bool:
    """The fill file holds a whole `failed` line (tierfs skips a torn last line)."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return False
    return any(ln.startswith(b"failed") for ln in raw.split(b"\n")[:-1])


def sync_fill_failed(db, manifest_dir, id, terminal, offset=0, recheck=None) -> str:
    """Make the fill file say what the runner knows about the row. `terminal` True: nothing
    will fetch it (failed, lost), so a `failed` line goes in and tierfs answers a player
    read of a chunk that is not on disk with EIO at once, as for a missing local file,
    instead of waiting TIERFS_WAIT_S for a promote that never comes. False: it can be
    fetched again (a mark undone, a lost row taken back), so every `failed` line goes out;
    the file is rewritten whole, a new inode, so tierfs's view of it starts over. None:
    nothing to do.

    Only for a row whose manifest is there (no tierfs reader can open one without it, and
    an orphan the cleanup removed is not brought back), and under the id lock, so never
    beside a promote, demote, restore or substitute build of the same id. A `failed` line
    is not written while `grab_lock` is held. `recheck()`, called under the lock, must
    still return `terminal`. Returns "marked", "cleared", "busy" (the id lock is taken),
    "grab" (a switch is moving the players), or "" (nothing changed)."""
    if terminal is None or not manifest_dir:
        return ""
    mpath, fpath = manifest_path(manifest_dir, id), fill_path(manifest_dir, id)
    if fill_has_failed(fpath) == bool(terminal) or not os.path.exists(mpath):
        return ""
    with _id_lock(db, id) as mine:
        if not mine:
            return "busy"
        if not os.path.exists(mpath) or fill_has_failed(fpath) == bool(terminal):
            return ""
        if terminal and grab_running(db, id):
            return "grab"
        if recheck is not None and recheck() != terminal:
            return ""
        if terminal:
            _mark_failed(fpath, offset)
            return "marked" if fill_has_failed(fpath) else ""
        _drop_failed_lines(fpath)
        return "cleared"


# --------------------------------------------------------------------------
# offload / demote


def offload(
    db,
    row: dict,
    *,
    stub_root=None,
    manifest_dir,
    tierfs_mount,
    apply: bool = False,
    open_check: Callable[[str], list] = scan_open_holders,
    open_timeout: float = 60.0,
    open_poll: float = 1.0,
    mount_wait: float = 30.0,
    head_frac: float = 0.20,
    after_step: Callable[[int], None] | None = None,
    path_map=None,
    _demote: bool = False,
    stop: Callable[[], bool] | None = None,
) -> Result:
    """Offload one file. Dry run unless apply=True. Re-run to resume.
    row["lib_path"] is the share path; it is resolved to the disk path here (path_map or
    TIERING_PATH_MAP) and the database keeps the share path. stub_root defaults to the
    TIERFS_STUB_ROOTS entry on the same disk as L."""
    id = row.get("id")
    if not id:
        return Result(False, None, 0, "row has no id")
    with _id_lock(db, id) as held:
        if not held:
            return Result(False, None, 0, _BUSY)
        laps = [("start", time.monotonic())]
        try:
            return _offload(db, row, stub_root, manifest_dir, _norm_mount(tierfs_mount), apply,
                            open_check, open_timeout, open_poll, mount_wait, head_frac,
                            after_step, _demote, path_map, laps, stop)
        except _StateMoved as e:
            return _moved(db, id, str(e))
        except Stopping:  # only the scan raises it, before any local change: the next run resumes
            cur = st.get(db, id) or {}
            return Result(False, cur.get("state"), int(cur.get("step") or 0), STOPPED)
        finally:
            if apply and len(laps) > 1:  # one line: the seconds each step took
                laps.append(("end", time.monotonic()))
                log.info("offload %s %s: %s (%.0fs)", str(id)[:8], "demote" if _demote else "offload",
                         ", ".join(f"{n} {t - p:.0f}s" for (_, p), (n, t) in zip(laps, laps[1:])
                                   if n != "end"), laps[-1][1] - laps[0][1])


def _moved(db, id, reason) -> Result:
    """Stop an offload whose row was changed under it. Nothing is punched or swapped
    back: L stays whatever it is (the tierfs symlink over a whole stub)."""
    cur = st.get(db, id) or {}
    log.error("%s: %s; offload stopped", id, reason)
    st.log_event(db, id, "offload_state_moved", {"reason": reason, "state": cur.get("state")})
    return Result(False, cur.get("state"), int(cur.get("step") or 0),
                  f"{reason}; stopped without punching")


def demote(db, row: dict, **kw) -> Result:
    """Offload a file that already has a verified sha256 and its NZB (nzb_path)."""
    return offload(db, row, _demote=True, **kw)


def relink_to_mount(db, row: dict, tierfs_mount, path_map=None, mount_wait: float = 30.0) -> str:
    """Point an offloaded L at <tierfs_mount>/<id><ext> when its symlink names this id's
    entry in another directory. TIERFS_MOUNT moved to the fs/ subfolder of the directory
    the containers map, so a container created while tierfs is up never holds the FUSE
    mount itself (it kept the dead one after a tierfs restart); links made before point
    one level up. The new link is swapped in with RENAME_EXCHANGE under the id lock, only
    once tierfs serves the entry at the recorded size, and anything but our old symlink
    found at L in that instant is swapped back. Returns "ok" (already there), "relinked"
    or "skip: <why>"; a skip changes nothing."""
    id = row["id"]
    share = row.get("lib_path")
    if not share or not tierfs_mount:
        return "skip: no lib_path or no mount"
    lib, reason = _resolve_lib(share, path_map)
    if reason:
        return "skip: the library path does not map to one disk path"
    name = f"{id}{os.path.splitext(lib)[1]}"
    target = os.path.join(_norm_mount(tierfs_mount), name)
    with _id_lock(db, id) as held:
        if not held:
            return f"skip: {_BUSY}"
        cur = st.get(db, id) or {}
        if cur.get("state") != "offloaded":
            return "skip: not offloaded"
        try:
            got = os.readlink(lib)
        except OSError:
            return "skip: L is not a symlink"
        if os.path.basename(got) != name:
            return "skip: L is not this id's tierfs symlink"
        if os.path.isabs(got) and os.path.normpath(got) == target:
            return "ok"
        if not _wait_for(lambda: _mount_serves(target, cur.get("size")), mount_wait):
            return "skip: tierfs does not serve the entry at the mount yet"
        tmp = lib + TMP_SUFFIX
        if os.path.lexists(tmp):
            if not (os.path.islink(tmp) and os.path.basename(os.readlink(tmp)) == name):
                return f"skip: L{TMP_SUFFIX} exists and is not our symlink"
            os.unlink(tmp)
        os.symlink(target, tmp)
        try:
            _exchange(tmp, lib)
        except OSError as e:
            _rm_our_symlink(tmp, id, lib)
            return f"skip: exchange failed ({e.strerror or type(e).__name__})"
        try:
            old = os.readlink(tmp)
        except OSError:
            old = None
        if old is None or os.path.basename(old) != name:
            try:
                _exchange(tmp, lib)
            except OSError:
                log.error("%s: relink found something new at L and could not swap it back; "
                          "it is at L%s", id, TMP_SUFFIX)
                return f"skip: L changed during the relink; what was there is at L{TMP_SUFFIX}"
            _rm_our_symlink(tmp, id, lib)
            return "skip: L changed during the relink; left as it was"
        os.unlink(tmp)
        st.log_event(db, id, "relinked", {"reason": "tierfs mount moved",
                                          "from": os.path.dirname(got), "to": os.path.dirname(target)})
        return "relinked"


def _abort_offload(db, id, reason, lib, stub, manifest_dir, step, to_whole=False):
    """Back out before the swap: drop the stub link only if it is another name
    for a regular L, and remove the manifest and chunk list. While L is a
    symlink into tierfs the manifest stays (tierfs would drop its entry and L
    would dangle). A stub that is not a name of L is never deleted: it is the
    only copy of the original, and the row and an event name it."""
    ours_link = os.path.islink(lib) and os.path.basename(os.readlink(lib)) == os.path.basename(
        stub)
    orphan = False
    with contextlib.suppress(OSError):
        ls = os.lstat(lib)
        if stat_mod.S_ISREG(ls.st_mode) and os.path.lexists(stub):
            if _same_inode(ls, os.lstat(stub)):
                os.unlink(stub)
            else:
                orphan = True
    _rm_our_symlink(lib + TMP_SUFFIX, id, lib)
    if not ours_link:
        _rm(manifest_path(manifest_dir, id))
        _rm(chunks_path(manifest_dir, id))
        _rm(fill_path(manifest_dir, id))
        subkeep.remove(stub, id)
    if to_whole and not ours_link and not orphan and not os.path.lexists(stub):  # a stub left behind may be the only copy: the row keeps its stub_path
        st.set_state(db, id, "whole", step=0, stub_path=None)
        st.log_event(db, id, "offload_aborted", {"at_step": step, "reason": reason})
        return Result(False, "whole", 0, reason)
    if orphan:
        reason = (f"{reason}; the original is kept at {stub} (nothing else points at it), "
                  "and the file at L is unmanaged")
        st.log_event(db, id, "takeover_orphan", {"stub": stub, "lib": lib, "reason": reason})
    _fail(db, id, reason, **({"orphan_stub": stub} if orphan else {}))
    return Result(False, "failed", step, reason)


def _offload_plan(path, size, head_len, tail_len):
    """(plan, why): the punch's cut and what the single read must keep, from the file's structure
    (no full read). `why` is a refusal that keeps the file local."""
    from . import avistitch, mp4stitch, stitch
    cut = seam_cut(path, size, head_len, tail_len)
    avi = avistitch.is_avi(path)
    mp4 = avi or mp4stitch.is_mp4(path)
    kind = "avi" if avi else "mp4"
    kmod = avistitch if avi else mp4stitch
    if mp4 and not cut:  # punched whole, its index or the bytes beside a lost stretch could be gone
        return None, f"{kind}: no keyframe cut that keeps the index on disk"
    # every GOP of the punch, not only the first keyframe's (rebuild_blockers): a stretch the rebuild would refuse keeps the file local now, not mid-stream
    if avi and (why := avistitch.blockers(path, *cut)):
        return None, f"avi: {why}"
    # the frame times the live rebuild would refuse; TIERING_REBUILD_GATE=0 (the runner's rebuild gate off) skips it
    if cut and not mp4 and os.environ.get("TIERING_REBUILD_GATE", "1").strip() != "0" and (
            why := stitch.lost_blocker(path, *cut)):
        return None, f"mkv: {why}"
    plan = {"cut": cut, "mp4": mp4, "avi": avi, "kind": kind, "spans": [], "atabs": {}, "aspans": (), "hdr": None,
            "subs": subkeep.sub_tracks(path) if cut and not mp4 else {},
            "aud": subkeep.audio_tracks(path) if cut and not mp4 else {}}  # unit hashes of the audio the punch loses
    if mp4:
        try:
            plan["spans"] = kmod.keep_spans(path, *cut)
            if avi:  # the audio of the kinds a lab has proven is rebuilt from another release: its bytes are not kept
                plan["atabs"], holes = avistitch.keep_audio(path, *cut)
                plan["spans"] = sorted(plan["spans"] + holes)
            else:
                plan["aspans"] = mp4stitch.audio_spans(path, *cut)
        except (OSError, ValueError) as e:  # without them a lost stretch could not be rebuilt: it stays local
            return None, f"{kind}: bytes beside the video not kept: {e}"
    if cut and not avi:
        plan["hdr"] = _hdr_plan(path, cut, mp4, mkv_tracks=None if mp4 else subkeep.hevc_tracks(path))
    return plan, ""


def _hdr_plan(path, cut, mp4, mkv_tracks):
    """What the HDR tap needs: {track: NAL length} (Matroska) or (track, NAL length, samples) (MP4) of a file whose
    video is HEVC and may carry HDR10+ / Dolby Vision (PQ transfer or a DV box; an unreadable probe taps it anyway);
    None otherwise. Advisory: nothing here may stop the offload."""
    from . import mp4stitch, stitch
    try:
        got = mp4stitch.hdr_samples(path, *cut) if mp4 else (mkv_tracks or None)
        if not got:
            return None
        try:
            vs = [s for s in stitch.ffprobe_json(path, "-show_streams").get("streams", []) if s.get("codec_type") == "video"]
            if not any(s.get("color_transfer") == "smpte2084" or "dv_profile" in str(s.get("side_data_list")) for s in vs):
                return None
        except Exception:  # noqa: BLE001  # cannot tell: tap it
            pass
        return got
    except Exception as e:  # noqa: BLE001
        log.warning("HDR metadata of the punched range not kept: %s: %s", type(e).__name__, e)
        return None


def _hdr_tap(plan, stub, id):
    """The advisory HDR tap of the plan, or None (also when it cannot open: a warning, the offload goes on)"""
    if not plan.get("hdr"):
        return None
    cut, p = plan["cut"], subkeep.hdrm_path(stub, id)
    try:
        if plan["mp4"]:
            return subkeep.Mp4HdrTap(cut[0], cut[1], *plan["hdr"], p)
        return subkeep.HdrTap(cut[0], cut[1], plan["hdr"], p)
    except Exception as e:  # noqa: BLE001  # advisory
        log.warning("%s: HDR metadata of the punched range not kept: %s", id, e)
        return None


def _offload_tap(plan, stub, id):
    """(tap, why) for the single read: KeepTap for MP4 and AVI, the subtitle and audio-hash taps for MKV."""
    cut = plan["cut"]
    try:
        if plan["mp4"]:
            kt = subkeep.KeepTap(cut[0], cut[1], plan["spans"], subkeep.path_for(stub, id),
                                 plan["aspans"], audio=plan["atabs"])
            return subkeep.TapPair(kt, advisory=_hdr_tap(plan, stub, id)), ""
        subs, aud = plan["subs"], plan["aud"]
        t1 = subkeep.Tap(cut[0], cut[1], subs, subkeep.path_for(stub, id)) if subs else None
        try:
            t2 = subkeep.HashTap(cut[0], cut[1], aud, subkeep.ahash_path(stub, id)) if aud else None
        except BaseException:  # the first tap's open .tmp must not outlive the failed second
            if t1 is not None:
                t1.close()
            raise
        t3 = _hdr_tap(plan, stub, id)  # last: nothing after it can fail and leave its .tmp open
        return (subkeep.TapPair(t1, t2, advisory=t3) if t1 or t2 or t3 else None), ""
    except (OSError, ValueError) as e:
        if plan["mp4"]:
            return None, f"{plan['kind']}: bytes beside the video not kept: {e}"
        log.warning("%s: subtitles or audio hashes of the punched range not kept: %s", id, e)
        return None, ""


_PRESCANS: dict = {}  # id -> PreScan, from the runner's qualify to the offload that follows it


class PreScan:
    """_offload's scan (sums and kept files), collected during the read qualify makes of L anyway.
    qualify calls begin, feed (every 1 MiB block in order) and end; _offload reuses it only when
    prescan_check finds the same file and the same plan. Holds chunk hashes, never file contents."""

    def __init__(self, id, stub, size, head_len, tail_len, plan, tap):
        self.id, self.stub, self.size, self.head_len, self.tail_len = id, stub, size, head_len, tail_len
        self.plan, self.tap, self.acc = plan, tap, _Acc(size, head_len, tail_len)
        self.st = self.sha = self.bad = None
        self.at, self.done = 0, False
        self.sp = None  # the sound print's ffmpeg, started with qualify's read

    def begin(self, s):
        self.st = (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)
        if s.st_size != self.size:
            self.bad = "size differs"

    def feed(self, off, blk):
        if self.bad:
            return
        try:
            if off != self.at or off % MIB or len(blk) > MIB:
                self.bad = "blocks out of order"
                return
            if self.tap is not None:
                self.tap.feed(off, blk)
            self.acc.feed(off, blk)
            self.at = off + len(blk)
        except Exception as e:  # noqa: BLE001  # qualify's read goes on whatever this chokes on
            self.bad = type(e).__name__

    def end(self, sha256, s):
        """The read is whole and the file was the same at its start and its end."""
        if not self.bad and self.at == self.size and (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns) == self.st:
            self.sha, self.done = sha256, True

    def close(self):
        if isinstance(self.sp, soundprint.Job):
            self.sp.abort()
        if self.tap is not None:
            self.tap.close()


def prescan_open(id, disk, size, head_frac, stub_root=None):
    """A PreScan for qualify's read of the file at `disk`, or None when _offload could not take it over
    (no stub root, a plan that refuses, a tap that does not open): it then reads for itself."""
    try:
        sr, why = _pick_stub_root(disk, stub_root)
        lay = plan_layout(disk, size, head_frac, small_tail(disk, size))
        if why:
            return None
        plan, why = _offload_plan(disk, size, lay.head_len, lay.tail_len)
        if why:
            return None
        stub = os.path.join(str(sr), f"{id}{os.path.splitext(disk)[1]}")
        if os.path.lexists(stub):
            return None  # an earlier attempt's: its kept files are not ours to remove
        subkeep.remove(stub, id)  # _offload leaves the names of an open tap alone
        tap, why = _offload_tap(plan, stub, id)
        # a tap that failed to open is no tap: _offload would try again, or keep less
        if why or (tap is None and (plan["subs"] or plan["aud"] or plan["hdr"])) or (
                tap is not None and plan["hdr"] and getattr(tap, "advisory", 1) is None):
            if tap is not None:
                tap.close()
            return None
        _PRESCANS[id] = ps = PreScan(id, stub, size, lay.head_len, lay.tail_len, plan, tap)
        ps.sp = soundprint.start(disk, size)
        return ps
    except Exception as e:  # noqa: BLE001  # nothing here may stop the demote
        log.info("%s: no read shared with qualify: %s", id, e)
        return None


def prescan_drop(id):
    """Whatever the runner is done with: close the taps, which leave nothing behind unless committed."""
    ps = _PRESCANS.pop(id, None)
    if ps is not None:
        try:
            ps.close()
        except OSError as e:  # must not end the worker
            log.warning("%s: closing the kept files of qualify's read: %s", id, e)


def prescan_check(id, stub, size, head_len, tail_len, plan):
    """The PreScan of `id` if _offload may use it instead of reading: qualify's read ended whole on the same
    dev, ino, size and mtime_ns it began with, the stub still has them, and layout and plan are the same."""
    ps = _PRESCANS.get(id)
    if ps is None:
        return None
    try:
        s = os.stat(stub)
        now = (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)
    except OSError:
        now = None
    if ps.done and now == ps.st and (ps.stub, ps.size, ps.head_len, ps.tail_len, ps.plan) == (
            stub, size, head_len, tail_len, plan):
        return ps
    log.info("%s: qualify's read is not used (%s)", id, ps.bad or "not whole" if not ps.done else "file or plan changed")
    prescan_drop(id)
    return None


def _offload(db, row, stub_root, manifest_dir, tierfs_mount, apply, open_check,
             open_timeout, open_poll, mount_wait, head_frac, after_step, _demote,
             path_map=None, laps=None, stop=None) -> Result:
    id = row["id"]

    def lap(step):
        if laps is not None:
            laps.append((step, time.monotonic()))
    dbrow = st.get(db, id) or {}
    cur = {**row, **{k: v for k, v in dbrow.items() if v is not None}}
    state = cur.get("state") or "whole"
    step = int(cur.get("step") or 0)
    share = cur.get("lib_path")  # the share path; the database keeps it
    if not share:
        return Result(False, state, step, "row has no lib_path")
    if state == "offloaded":
        return Result(True, state, step, "already offloaded", dry_run=not apply)
    if state not in ("whole", "offloading"):
        return Result(False, state, step, f"state {state!r} cannot be offloaded")
    lib, reason = _resolve_lib(share, path_map)  # every file operation uses the disk path
    if reason:
        return Result(False, state, step, reason)
    stub_root, reason = _pick_stub_root(lib, stub_root)
    if reason:
        return Result(False, state, step, reason)
    ext = os.path.splitext(lib)[1]
    stub = os.path.join(str(stub_root), f"{id}{ext}")
    target = os.path.join(str(tierfs_mount), f"{id}{ext}")
    tmp = lib + TMP_SUFFIX
    resume = state == "offloading" and step >= 1

    if not cur.get("nzb_path"):
        reason = _torrent_refusal(db, id, cur)
        if reason:
            return Result(False, state, step, reason)
    if not cur.get("sha256"):
        return Result(False, state, step, "offload needs the sha256 that qualify wrote")
    if apply:
        if os.environ.get("TIERING_APPLY") != "1":
            return Result(False, state, step, "TIERING_APPLY=1 is not set; refusing to apply")
        if not os.environ.get("TIERING_PROC_CANARY"):
            return Result(False, state, step, "TIERING_PROC_CANARY is not set; refusing to apply")
        reason = _no_exchange()
        if reason:
            return Result(False, state, step, reason)

    plan = None  # what step 3 needs of the file; a resumed run makes it again from the stub
    if not resume:
        # ---- step 1: preconditions; the full read is step 3's
        reason = _check_fresh(cur, lib, stub_root, manifest_dir)
        if reason:
            return Result(False, state, step, reason)
        lst = os.lstat(lib)
        try:
            lay = plan_layout(lib, lst.st_size, head_frac, small_tail(lib, lst.st_size))
        except LayoutError as e:
            return Result(False, state, step, str(e))
        for k, v in (("size", lst.st_size), ("mtime_ns", lst.st_mtime_ns)):
            if cur.get(k) is not None and cur[k] != v:
                return Result(False, state, step, f"{k} differs from recorded value; file changed")
        reason = _torrent_refusal(db, id, {**cur, "size": lst.st_size}, lay.head_len, lst.st_size - lay.tail_len)
        if reason:
            return Result(False, state, step, reason)
        if not apply:
            log.info("dry run: would offload %s (%s): hash, link stub %s, chunk list, manifest, "
                     "exchange symlink -> %s, punch [%d, %d)", id, lib, stub, target,
                     lay.head_len, lst.st_size - lay.tail_len)
            return Result(True, state, step, "dry run", dry_run=True)
        # Step 1 reads nothing in full: it checks every precondition (cut, kind, blockers) and
        # records the inode it will link. The one full read is step 3's, of the linked stub.
        plan, why = _offload_plan(lib, lst.st_size, lay.head_len, lay.tail_len)
        if why:
            return Result(False, state, step, why)
        facts = {
            **{k: v for k, v in cur.items() if k in st.COLUMNS},
            "id": id, "lib_path": share, "stub_path": stub, "remote_path": cur["remote_path"],
            "size": lst.st_size, "mtime_ns": lst.st_mtime_ns, "sha256": cur["sha256"],
            "head_len": lay.head_len, "tail_len": lay.tail_len,
            # an earlier cycle's facts are stale; step 3 writes the fresh ones from its read
            "head_b3": None, "tail_b3": None, "punch_lo": None, "punch_hi": None, "seams_b3": None,
            "dev": lst.st_dev, "ino": lst.st_ino, "state": "offloading", "step": 1,
        }
        st.upsert(db, facts)
        cur = st.get(db, id)
        step = 1
        lap("check")
        if after_step:
            after_step(1)
    else:
        if cur.get("stub_path") != stub:
            return Result(False, state, step, "stub_path differs from stub_root; refusing to resume")
        if cur.get("dev") is None or cur.get("ino") is None:
            return Result(False, state, step, "row has no recorded inode; refusing to resume")
        if not apply:
            log.info("dry run: would resume offload of %s after step %d", id, step)
            return Result(True, state, step, "dry run", dry_run=True)

    size, mtime_ns = cur["size"], cur["mtime_ns"]
    head_len, tail_len = cur["head_len"], cur["tail_len"]
    orig = (cur["dev"], cur["ino"])

    # ---- step 2: hardlink L to the stub path (the inode step 1 recorded)
    if step < 2:
        livestitch.drop(stub, id)  # a fresh stub has no live stitch; an old record must not apply to it
        lst = os.lstat(lib)
        if not stat_mod.S_ISREG(lst.st_mode):
            return Result(False, state, step, "L is not a regular file at link step")
        if (lst.st_dev, lst.st_ino) != orig:
            # nothing is linked yet (a stub of the old inode keeps the row failed): the file at L is whole
            return _abort_offload(db, id, "L is not the inode that was recorded", lib, stub,
                                  manifest_dir, step, to_whole=True)
        if os.path.lexists(stub):
            if not _same_inode(os.lstat(stub), lst):
                _fail(db, id, "stub path exists and is a different file")
                return Result(False, "failed", step, "stub path exists and is a different file")
        else:
            cl = os.lstat(lib)
            if cl.st_nlink != 1:  # a hardlink appeared (e.g. a cross-seed) while hashing
                reason = f"L has {cl.st_nlink} hardlinks; offload aborted before linking"
                st.set_state(db, id, "whole", step=0, stub_path=None)
                st.log_event(db, id, "offload_aborted", {"at_step": step, "reason": reason})
                return Result(False, "whole", 0, reason)
            os.link(lib, stub)
            _point("offload.linked")
            _fsync_dir(str(stub_root))
        _record_off(db, id, 2, after_step)
        step = 2
        lap("link")

    # ---- step 3: the one full read, then the facts, chunk list and manifest (the stub is still whole)
    if step < 3:
        # One read, of the linked stub, checked against the sha256 qualify wrote (the tie to the
        # Usenet release); the chunk list, head/tail hashes and kept subtitles come from that same read.
        if id not in _PRESCANS:  # else qualify's read holds them, and prescan_open cleared the old ones
            subkeep.remove(stub, id)  # one an earlier cycle left; this read writes a fresh one or none
        from . import stitch
        if why := stitch.keep_cues(stub, stop):  # before the cut and the punch: a punched stub cannot be walked
            if stop is not None and stop():
                raise Stopping()
            return _abort_offload(db, id, why, lib, stub, manifest_dir, step, to_whole=True)
        if plan is None or os.path.exists(stitch.cues_path(stub)):  # a resume, or the cut must come from the kept cues
            plan, why = _offload_plan(stub, size, head_len, tail_len)
            if why:
                return _abort_offload(db, id, why, lib, stub, manifest_dir, step, to_whole=True)
        cut = plan["cut"]
        if not cut and stitch.short_index(stub):  # the gate let it pass for the cut at its last cue (cue_hole_kept)
            return _abort_offload(db, id, "the video cues stop early and the punch has no cut at the last one", lib, stub,
                                  manifest_dir, step, to_whole=True)
        ps = prescan_check(id, stub, size, head_len, tail_len, plan)
        tap, why = (ps.tap, "") if ps else _offload_tap(plan, stub, id)
        if why:
            return _abort_offload(db, id, why, lib, stub, manifest_dir, step, to_whole=True)
        kept = None
        job = ps.sp if ps else soundprint.start(stub, size, cur.get("sha256"))  # beside the hash read
        try:
            try:
                if ps:  # qualify read this very file whole a moment ago
                    log.info("scan %s: from qualify's read", id[:8])
                    sc = ps.acc.facts(ps.sha, *ps.st)
                else:
                    sc = _scan(stub, size, head_len, tail_len, tap=tap, label=id[:8], stop=stop)
            except (OpsError, OSError) as e:  # the stub is linked: back out, as for a sha mismatch
                sc, scan_err = None, (str(e) if isinstance(e, OpsError) else f"read failed: {type(e).__name__}: {e}")
            bad = (scan_err if sc is None
                   else "L changed while hashing" if (sc["dev"], sc["ino"]) != orig
                   else "sha256 differs from the recorded value; file changed" if cur["sha256"] != sc["sha256"]
                   else None)
            # a rebuild leaves picture subtitles out, as before, when they could not be kept
            kept = tap.commit(sc["sha256"]) if tap is not None and bad is None else None
            if bad is None and isinstance(job, soundprint.Job):  # before the punch; a late print is let go
                job.finish(sc["sha256"])
        finally:
            if tap is not None:
                tap.close()
            if isinstance(job, soundprint.Job):
                job.abort()  # an early end keeps no print; after finish it does nothing
        if bad:
            return _abort_offload(db, id, bad, lib, stub, manifest_dir, step, to_whole=True)
        hdr = getattr(tap, "advisory_result", None)  # advisory: its failure never stops the offload
        if hdr and "error" in hdr:
            log.warning("%s: HDR metadata of the punched range not kept: %s", id, hdr["error"])
        if kept and "error" in kept:
            if plan["mp4"]:
                return _abort_offload(db, id, f"{plan['kind']}: bytes beside the video not kept: "
                                      + kept["error"], lib, stub, manifest_dir, step, to_whole=True)
            log.warning("%s: subtitles or audio hashes of the punched range not kept: %s", id, kept["error"])
        try:
            sb3 = seams_b3(stub, size, head_len, tail_len, *cut) if cut else None
        except (OpsError, OSError) as e:
            return _abort_offload(db, id, str(e), lib, stub, manifest_dir, step, to_whole=True)
        mtime_ns = sc["mtime_ns"]  # the mtime the read started from (it was checked unchanged at its end)
        # the row's facts first: a manifest must never outlive the head, tail and cut it was made with
        if not st.update_if(db, id, "offloading", head_b3=sc["head_b3"], tail_b3=sc["tail_b3"],
                            punch_lo=cut[0] if cut else None, punch_hi=cut[1] if cut else None, seams_b3=sb3,
                            mtime_ns=mtime_ns):
            subkeep.remove(stub, id)
            raise _StateMoved("row left state offloading before the facts were written")
        if kept and "error" not in kept and cut:  # the range minus what stays beside the stub: sound of rebuilt codecs counts
            kept["freed"] = cut[1] - cut[0] - sum(  # a file with audio and no subtitles keeps only the hashes
                os.path.getsize(p) for p in (subkeep.path_for(stub, id), subkeep.ahash_path(stub, id), subkeep.hdrm_path(stub, id))
                if os.path.exists(p))
        st.log_event(db, id, "offload_start", {"demote": _demote, "dev": sc["dev"], "ino": sc["ino"],
                                               **({"subs_kept": kept} if kept else {}),
                                               **({"hdr_kept": hdr} if hdr else {})})
        cur = st.get(db, id)
        chunks_blob = sc["chunks"]
        _rm(fill_path(manifest_dir, id))  # a fill file left by an earlier cycle is stale
        write_chunks(manifest_dir, id, chunks_blob)
        _point("offload.chunks_written")
        man = {
            "v": 1, "id": id, "ext": ext, "size": size, "mtime_ns": mtime_ns,
            "head_len": head_len, "tail_len": tail_len, "stub_path": stub,
            "remote_path": cur["remote_path"], "sha256": cur["sha256"],
            "head_b3": cur["head_b3"], "tail_b3": cur["tail_b3"],
            "chunk_size": CHUNK_SIZE, "chunks_b3": blake3.blake3(chunks_blob).hexdigest(),
        }
        man.update(stitch.cue_keys(stub, head_len, CHUNK_SIZE, size - tail_len))
        man.update(short_mark(row.get("play_ms"), size, head_len))
        write_manifest(manifest_dir, man)
        _point("offload.manifest_written")
        _record_off(db, id, 3, after_step)
        step = 3
        lap("scan")

    # ---- step 4: symlink at L.tierfs-tmp, exchange it with L, check what came out
    if step < 4:
        res = _offload_swap(db, cur, lib, stub, tmp, target, manifest_dir, mount_wait, step)
        if res is not None:
            return res
        _fsync_dir(os.path.dirname(lib) or ".")
        _record_off(db, id, 4, after_step)
        step = 4
        lap("swap")

    # ---- step 5: no process may hold the old inode open
    if step < 5:
        if not _is_symlink_to(lib, target):
            _fail(db, id, "L is not the expected symlink after the swap")
            return Result(False, "failed", step, "L is not the expected symlink")
        deadline = time.monotonic() + open_timeout
        while True:
            holders = open_check(stub)
            if not holders:
                break
            if time.monotonic() >= deadline:
                return _stall(db, id, "open_handles",
                              f"old inode still open by pids {sorted(holders)}", "offloading", step)
            time.sleep(open_poll)
        _record_off(db, id, 5, after_step)
        step = 5
        lap("holders")

    # ---- step 6: re-check, punch holes, restore mtime, verify head and tail
    if step < 6:
        if not _is_symlink_to(lib, target):
            return Result(False, "offloading", step, "L is not the tierfs symlink; not punching")
        _require_real_fs(os.path.dirname(lib) or ".", stub, manifest_dir)
        now_state = (st.get(db, id) or {}).get("state")
        if now_state != "offloading":  # failed meanwhile (bad_chunk): the stub stays whole
            raise _StateMoved(f"row is {now_state!r}, not offloading, at the punch step")
        err = _punch_and_verify(db, id, cur, stub)
        if err:
            return Result(False, "offloading", step, err)
        _record_off(db, id, 6, after_step)
        step = 6
        lap("punch")

    # ---- step 7
    if not st.update_if(db, id, "offloading", state="offloaded", step=7,
                        last_ok_ts=time.time()):
        raise _StateMoved("row left state offloading before the final write")
    st.log_event(db, id, "offloaded", {"stub": stub})
    if after_step:
        after_step(7)
    return Result(True, "offloaded", 7)


def _offload_swap(db, cur, lib, stub, tmp, target, manifest_dir, mount_wait, step):
    """Returns None when L is the tierfs symlink and tmp is settled, else a Result."""
    id, size, mtime_ns = cur["id"], cur["size"], cur["mtime_ns"]
    orig = (cur["dev"], cur["ino"])
    if not _is_symlink_to(lib, target):
        try:
            lst = os.lstat(lib)
        except FileNotFoundError:  # renamed or removed during the read: this row's trouble, the night's other offloads go on
            return Result(False, "offloading", step, "L is gone; not swapping")
        if not stat_mod.S_ISREG(lst.st_mode) or (lst.st_dev, lst.st_ino) != orig:
            return _abort_offload(db, id, "L is no longer the file that was linked to the stub",
                                  lib, stub, manifest_dir, step)
        if lst.st_size != size or lst.st_mtime_ns != mtime_ns:
            # L is still the recorded file: back to whole, so the register reads the changed file anew
            return _abort_offload(db, id, "L was modified after hashing; not swapping",
                                  lib, stub, manifest_dir, step, to_whole=True)
        if not _wait_for(lambda: _mount_serves(target, size), mount_wait):
            return _stall(db, id, "mount_wait",
                          "tierfs does not serve the entry yet; not swapping", "offloading", step)
        nl = os.lstat(lib).st_nlink
        if nl != 2:  # L plus the stub link; another name appeared since step 2
            return _abort_offload(db, id, f"L has {nl} links (expected 2) right before the swap; "
                                  "offload aborted, the file stays whole",
                                  lib, stub, manifest_dir, step, to_whole=True)
        if os.path.lexists(tmp):
            if not os.path.islink(tmp):
                return Result(False, "offloading", step, f"{tmp} exists and is not a symlink")
            os.unlink(tmp)
        os.symlink(target, tmp)
        _point("offload.tmp_symlink")
        _try_exchange(tmp, lib)  # atomic: L is the symlink, tmp holds whatever was at L
        _point("offload.exchanged")
    return _settle_offload_tmp(db, cur, lib, stub, tmp, manifest_dir, step)


def _settle_offload_tmp(db, cur, lib, stub, tmp, manifest_dir, step):
    id = cur["id"]
    try:
        ts = os.lstat(tmp)
    except FileNotFoundError:
        return None
    ok = (stat_mod.S_ISREG(ts.st_mode) and (ts.st_dev, ts.st_ino) == (cur["dev"], cur["ino"])
          and ts.st_size == cur["size"] and ts.st_mtime_ns == cur["mtime_ns"])
    if ok:
        try:
            ss = os.lstat(stub)
        except OSError:
            ss = None
        if ss is None or not stat_mod.S_ISREG(ss.st_mode) or (ss.st_dev, ss.st_ino) != (
                cur["dev"], cur["ino"]):
            # the stub no longer holds the original: tmp is its last name, keep it
            _exchange(tmp, lib)
            _rm_our_symlink(tmp, id, lib)
            return _abort_offload(db, id, "stub no longer holds the original; swap undone",
                                  lib, stub, manifest_dir, step)
        os.unlink(tmp)  # one more name for data the stub still holds
        _point("offload.tmp_unlinked")
        return None
    if os.path.islink(tmp):
        return Result(False, "offloading", step, f"{tmp} is an unexpected symlink")
    # not the file we hashed (a new import, or an edit): put it back
    _exchange(tmp, lib)
    if os.path.islink(tmp):
        os.unlink(tmp)
    return _abort_offload(db, id, "L was replaced or modified during the swap; swap undone",
                          lib, stub, manifest_dir, step, to_whole=True)  # whole only for an edit: an import keeps the stub


def _check_fresh(cur, lib, stub_root, manifest_dir) -> str:
    if not cur.get("remote_path"):
        return "row has no remote_path"
    if not os.path.isdir(str(stub_root)) or not os.path.isdir(str(manifest_dir)):
        return "stub_root or manifest_dir is not a directory"
    try:
        lst = os.lstat(lib)
    except OSError as e:
        return f"cannot stat L: {e}"
    if stat_mod.S_ISLNK(lst.st_mode):
        return "L is already a symlink"
    if not stat_mod.S_ISREG(lst.st_mode):
        return "L is not a regular file"
    if lst.st_nlink != 1:
        return f"L has {lst.st_nlink} hardlinks"
    if _dev(str(stub_root)) != lst.st_dev:
        return "stub_root is on a different filesystem than L"
    try:
        _require_real_fs(os.path.dirname(lib) or ".", stub_root, manifest_dir)
    except OpsError as e:  # a refusal like the others, also in a dry run
        return str(e)
    return ""


def _mount_serves(target, size) -> bool:
    try:
        return os.stat(target).st_size == size
    except OSError:
        return False


def _wait_for(pred, timeout, poll=0.2) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if pred():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll)


def _punch_released(used: int, size: int, head_len: int, tail_len: int,
                    lo: int | None = None, hi: int | None = None) -> bool:
    """True when `used` allocated bytes show [lo, hi) of the stub was freed (default: the
    whole middle, [head_len, size - tail_len)).

    Filesystems can keep some blocks past the kept parts. XFS counts its extent-map
    blocks in st_blocks, which comes to a few MiB on a large file. So allow up to
    PUNCH_SLACK over, but never more than half of the punched range, so that a punch
    which freed nothing still fails."""
    if lo is None or hi is None:
        lo, hi = head_len, size - tail_len
    punched = hi - lo
    slack = max(MIB, min(PUNCH_SLACK, punched // 2))
    return used <= size - punched + slack


def _torrent_refusal(db, id, cur, lo=None, hi=None) -> str:
    """"" or why a row with no NZB of its own may not be offloaded: its exact copy is a torrent whose
    verified pieces (the twin's lead and trail are the bytes they leave out) cover every byte of
    [lo, hi) in a file whose sha256 is the row's."""
    if cur.get("nzb_path"):
        return ""
    tw = torrent.twin_of(db, id)
    if not (isinstance(tw, dict) and cur.get("sha256") and tw.get("sha256") == cur["sha256"]):
        return "row has no nzb_path and no verified torrent twin of this file (sha256)"
    lead, trail = tw.get("lead"), tw.get("trail")
    if not (isinstance(lead, int) and isinstance(trail, int) and 0 <= lead and 0 <= trail):
        return "torrent twin has no verified span; not offloading"
    if lo is not None and (lo < lead or hi > cur["size"] - trail):
        return "the cut reaches bytes no torrent piece verified; not offloading"
    return ""


def _punch_and_verify(db, id, cur, stub) -> str:
    """Returns "" on success or a refusal reason (nothing punched)."""
    size, head_len, tail_len = cur["size"], cur["head_len"], cur["tail_len"]
    fd = os.open(stub, os.O_RDWR)
    try:
        fs = os.fstat(fd)
        if not stat_mod.S_ISREG(fs.st_mode) or (fs.st_dev, fs.st_ino) != (cur["dev"], cur["ino"]):
            return "stub is not the inode that was offloaded; not punching"
        if fs.st_nlink != 1:
            return f"stub has {fs.st_nlink} links (a live name still points at it); not punching"
        lo, hi = punch_range(cur)
        reason = _torrent_refusal(db, id, cur, lo, hi)
        if reason:
            return reason
        # written since it was hashed (a process that held L open over the swap): the bytes the
        # punch would drop are no longer the ones the remote holds. A punch that was cut short
        # before the mtime was put back has the range released already, and goes on.
        if fs.st_size != size or (fs.st_mtime_ns != cur["mtime_ns"] and not _punch_released(
                fs.st_blocks * 512, size, head_len, tail_len, lo, hi)):
            return "stub size or mtime differs from the hashed file; not punching"
        punch_hole(fd, lo, hi - lo)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.utime(stub, ns=(cur["mtime_ns"], cur["mtime_ns"]))
    s = os.stat(stub)
    if s.st_size != size:
        raise OpsError("stub size changed while punching")
    if not _punch_released(s.st_blocks * 512, size, head_len, tail_len, lo, hi):
        raise OpsError("hole punching did not release space")
    if (_b3_range(stub, 0, head_len) != cur["head_b3"]
            or _b3_range(stub, size - tail_len, tail_len) != cur["tail_b3"]):
        _fail(db, id, "head/tail hash mismatch after punching holes")
        raise OpsError("head/tail hash mismatch after punching holes")
    if cur.get("seams_b3") and seams_b3(stub, size, head_len, tail_len, lo, hi) != cur["seams_b3"]:
        _fail(db, id, "seam hash mismatch after punching holes")
        raise OpsError("seam hash mismatch after punching holes")
    return ""


# --------------------------------------------------------------------------
# short start: an offloaded row gives up most of its local head

SHORTEN_KEY = "shorten:"  # kv: what a shorten under way changed, so a crash is taken back or finished


def tierfs_head(name) -> int | None:
    """The head_len tierfs has loaded for the entry `name`; None when it cannot say."""
    url = supervise.local_url(os.environ.get("TIERFS_HTTP"), "127.0.0.1:9109").removesuffix("healthz")
    try:
        with urllib.request.urlopen(f"{url}head?name={urllib.parse.quote(name)}", timeout=5) as r:
            return int(r.read(32))
    except (OSError, ValueError):
        return None


def short_mark(play_ms, size, head_len) -> dict:
    """{"short": True} for the manifest of a head of about five minutes: tierfs then asks for the middle at a quarter
    of it, not at three quarters. A chunk more than that is still one (shorten keeps the chunk grid); the normal head
    of any file over half an hour is longer."""
    return {"short": True} if play_ms and play_ms * (head_len - CHUNK_SIZE) <= 310_000 * size else {}


def shorten(db, id, manifest_dir, *, play_ms, head_min_s, ok, apply=False, open_check=None, head_of=None,
            wait_s=60.0, stop=None) -> Result:
    """Cut an offloaded row's local head down to `head_min_s` of play (0: to small_head, a fully remote file) and punch
    what it gives up. The remote is not read: those bytes are hashed from the stub, whose head is checked first. `ok()` says why the row may not be
    touched right now, or ""; it is asked before the read and again right before the punch. The row stays offloaded and
    playable all along; until the punch everything is taken back (_unshorten), and a promote undoes the rest.

    An open tierfs handle keeps the head_len it was opened with and reads below it from the stub unchecked, zeros
    too. So the punch waits until tierfs has the new manifest (`head_of`) and then until no process, tierfs
    included, holds the stub: a later handle takes the new head (tierfs openHandle)."""
    with _id_lock(db, id) as held:
        if not held:
            return Result(False, None, 0, _BUSY)
        try:
            if apply:
                settle_shorten(db, id, manifest_dir)
            return _shorten(db, id, manifest_dir, play_ms, head_min_s, ok, apply,
                            open_check or (lambda p: scan_open_holders(p, ignore_comm=())), head_of or tierfs_head, wait_s, stop)
        except Stopping:
            return Result(False, "offloaded", 7, STOPPED)
        except (OpsError, _StateMoved, OSError, ValueError) as e:
            cur = st.get(db, id) or {}
            return Result(False, cur.get("state"), int(cur.get("step") or 0), str(e) or type(e).__name__)


def _shorten(db, id, manifest_dir, play_ms, head_min_s, ok, apply, open_check, head_of, wait_s, stop) -> Result:
    from . import avistitch, mp4stitch, stitch

    def no(why):
        return Result(False, row["state"] if row else None, int((row or {}).get("step") or 0), why, dry_run=not apply)
    row = st.get(db, id)
    if row is None or row["state"] != "offloaded":
        return no("not an offloaded row")
    if apply and not (os.environ.get("TIERING_APPLY") == "1" and os.environ.get("TIERING_PROC_CANARY")):
        return no("TIERING_APPLY=1 or TIERING_PROC_CANARY is not set; refusing to apply")
    stub, size, head, tail = row["stub_path"], row["size"], row["head_len"], row["tail_len"]
    lo, hi = row.get("punch_lo"), row.get("punch_hi")
    try:
        with open(manifest_path(manifest_dir, id)) as f:
            man = json.load(f)
        with open(chunks_path(manifest_dir, id), "rb") as f:
            blob = f.read()
    except FileNotFoundError:
        return no("no manifest or chunk list (a new release that was never hashed)")
    cs = int(man.get("chunk_size") or 0)
    if (any(man.get(k) != row[k] for k in ("size", "head_len", "tail_len", "head_b3", "tail_b3", "sha256", "stub_path"))
            or blake3.blake3(blob).hexdigest() != man.get("chunks_b3") or not row["sha256"]
            or cs <= 0 or cs % MIB or head % MIB or len(blob) != 32 * -(-(size - tail - head) // cs)):
        return no("the row, its manifest and its chunk list differ")
    if lo is None or hi is None:
        return no("punched without a cue-aligned cut: a lost stretch could not be rebuilt live")
    if os.path.exists(fill_path(manifest_dir, id)) or livestitch.load_state(stub, id):
        return no("a promote or a live rebuild left its state")
    if avistitch.is_avi(stub):  # its sound tables are made from the whole punched range
        return no("AVI is not supported")
    if not play_ms or play_ms <= 0:
        return no("play time unknown")
    want = plan_layout(stub, size, head_share(play_ms, head_min_s)).head_len if head_min_s else small_head(stub, play_ms)
    if not head_min_s and head - want >= cs and (want := heard_head(stub, want, lo)) is None:
        return no("no sound near its start to line up a live rebuild by")
    k = (head - want) // cs  # the chunk grid stays
    cut = seam_cut(stub, size, head - k * cs, tail) if k > 0 else None
    if k <= 0 or cut and cut[0] >= lo:
        return no("the head is short already")
    if not cut or cut[1] != hi:
        return no("no cue-aligned cut at the shorter head")
    short, lo2 = head - k * cs, cut[0]
    if not mp4stitch.is_mp4(stub) and os.environ.get("TIERING_REBUILD_GATE", "1").strip() != "0" and (
            why := stitch.lost_blocker(stub, *cut)):
        return no(f"mkv: {why}")
    s = os.lstat(stub)
    if not stat_mod.S_ISREG(s.st_mode) or (s.st_nlink, s.st_size, s.st_mtime_ns) != (1, size, row["mtime_ns"]):
        return no("the stub is not the file that was offloaded")
    if why := ok():
        return no(why)
    gain = f"{(lo - lo2) / 1e9:.1f} GB"
    if not apply:
        return Result(True, "offloaded", 7, f"would free {gain}", dry_run=True)

    # one read of the local start; nothing the row uses changes here, and a longer kept file is right for both cuts
    taps = subkeep.low_taps(stub, id, lo2, lo)
    try:
        head_b3, digests = _short_facts(stub, row, short, cs, taps.values(), stop)
        for p, t in taps.items():
            if "error" in (got := t.commit(row["sha256"])):
                return no(f"bytes beside the video not kept: {got['error']}")
            subkeep.join(p, lo2, row["sha256"])
    finally:
        for t in taps.values():
            t.close()
    _point("shorten.kept")
    new = b"".join(digests) + blob
    facts = {"head_len": short, "head_b3": head_b3, "punch_lo": lo2, "dev": s.st_dev, "ino": s.st_ino,
             "seams_b3": seams_b3(stub, size, short, tail, lo2, hi)}
    mfacts = {"head_len": short, "head_b3": head_b3, "chunks_b3": blake3.blake3(new).hexdigest(),
              "cue_gap": None, "cue_next": None, **stitch.cue_keys(stub, short, man["chunk_size"], size - tail),
              **(short_mark(play_ms, size, short) if head_min_s else {"small": True, "short": False})}
    if mfacts["cue_gap"] is None:  # the middle is longer now, so the old gap says nothing; tierfs keeps its default lookahead
        for x in ("cue_gap", "cue_next"):
            man.pop(x, None)
            del mfacts[x]
    j = {"k": k, "row": {x: row[x] for x in facts}, "man": {x: man.get(x) for x in mfacts}}

    def soon(done, poll=0.2):  # a play that starts now waits for this row's lock: nothing is waited for then
        def look():
            if stop is not None and stop():
                raise Stopping()
            return done()
        return _wait_for(look, wait_s, poll)
    st.kv_set(db, SHORTEN_KEY + id, j)
    try:
        _point("shorten.journal")
        write_chunks(manifest_dir, id, new)
        _point("shorten.chunks")
        write_manifest(manifest_dir, {**man, **mfacts})
        _point("shorten.manifest")
        if not st.update_if(db, id, "offloaded", **facts):
            raise _StateMoved("the row left state offloaded")
        _point("shorten.facts")
        why = "" if soon(lambda: head_of(os.path.basename(stub)) == short) else \
            "tierfs did not take the shorter head over"
        why = why or ok()
        with open(manifest_path(manifest_dir, id)) as f:
            if json.load(f) != {**man, **mfacts}:  # another writer (a new import path) took the old one back
                why = why or "the manifest changed meanwhile"
        if not why and not soon(lambda: not open_check(stub), poll=1.0):
            why = "the stub is held open"
        if why:
            raise OpsError(why)
    except (Stopping, OpsError, _StateMoved, OSError, ValueError):
        settle_shorten(db, id, manifest_dir)
        raise
    st.kv_set(db, SHORTEN_KEY + id, {**j, "punch": True})  # from here on it is finished, never taken back
    _point("shorten.punch")
    if why := settle_shorten(db, id, manifest_dir):
        return no(f"the head is short, its range was not freed: {why}")
    st.log_event(db, id, "shortened", {"from": head, "to": short, "freed": lo - lo2})
    return Result(True, "offloaded", 7, f"{gain} freed")


def _short_facts(stub, row, short, cs, taps, stop):
    """(blake3 of [0, short), the chunk digests of [short, head_len)) from one read of everything local before the
    punch, which `taps` see too. Refused when the head or the seams are not what the offload recorded."""
    head, lo = row["head_len"], row["punch_lo"]
    h, c, head_b3, digests = blake3.blake3(), None, None, []
    with open(stub, "rb") as f:
        for off in range(0, lo, MIB):  # short, head and the chunks are whole MiB
            if stop is not None and stop():
                raise Stopping()
            b = f.read(min(MIB, lo - off))
            if len(b) != min(MIB, lo - off):
                raise OpsError("short read of the stub")
            if off == short:
                head_b3 = h.hexdigest()
            if off < head:
                h.update(b)
            if short <= off < head:
                c = blake3.blake3() if (off - short) % cs == 0 else c
                c.update(b)
                if (off + MIB - short) % cs == 0:
                    digests.append(c.digest())
            for t in taps:
                t.feed(off, b)
    if h.hexdigest() != row["head_b3"]:
        raise OpsError("the local head is not what the offload recorded")
    if row.get("seams_b3") and seams_b3(stub, row["size"], head, row["tail_len"], lo, row["punch_hi"]) != row["seams_b3"]:
        raise OpsError("the local seams are not what the offload recorded")
    return head_b3, digests


def settle_shorten(db, id, manifest_dir, punch=True) -> str:
    """Under the row's lock: take back a shorten that stopped before its punch, or finish one that got to it
    (no handle with the old head is left then, and every new one has the short head). Each step may run again.
    `punch=False`: a promote fills the range anyway, and a viewer may be waiting for it. Returns why the range
    was not freed, or ""."""
    j, why = st.kv_get(db, SHORTEN_KEY + id), ""
    if not j:
        return ""
    row = st.get(db, id)
    if row is not None and os.path.exists(manifest_path(manifest_dir, id)):  # else the row moved on without it
        if not j.get("punch"):
            _unshorten(db, row, j, manifest_dir)
        elif punch and row["state"] == "offloaded":
            why = _punch_and_verify(db, id, row, row["stub_path"])
    st.kv_del(db, SHORTEN_KEY + id)
    return why


def _unshorten(db, row, j, manifest_dir) -> None:
    id = row["id"]
    with open(chunks_path(manifest_dir, id), "rb") as f:
        blob = f.read()
    if blake3.blake3(blob).hexdigest() != j["man"]["chunks_b3"]:
        blob = blob[32 * j["k"]:]
        if blake3.blake3(blob).hexdigest() != j["man"]["chunks_b3"]:
            raise OpsError("the chunk list is neither the old nor the short one")
        write_chunks(manifest_dir, id, blob)
    _point("shorten.back")
    with open(manifest_path(manifest_dir, id)) as f:
        man = json.load(f)
    write_manifest(manifest_dir, {k: v for k, v in {**man, **j["man"]}.items() if v is not None})
    if not st.update_if(db, id, row["state"], **j["row"]):
        raise _StateMoved("the row moved on while its shorter head was taken back")


# --------------------------------------------------------------------------
# promote


def promote(
    db,
    id,
    reader: RemoteReader,
    *,
    apply: bool = False,
    chunk: int = CHUNK,
    manifest_dir=None,
    after_step: Callable[[int], None] | None = None,
    path_map=None,
    want: Callable[[], int | None] | None = None,
    urgent: Callable[[], bool] | None = None,
    pause: Callable[[], None] | None = None,
    rescue=None,
    torrent=None,
    repair=None,
    stop: Callable[[], bool] | None = None,
) -> Result:
    """Fill the stub's middle from the remote (every chunk checked against the
    chunk list), verify sha256, swap it over L. On a mismatch nothing is
    swapped: state=failed and the symlink stays.

    Chunks are fetched starting at the newest offset `want()` returns (None:
    from the start of the middle), then wrapping round. Each chunk is written,
    fdatasync'd and only then listed in <id>.fill, which is what tierfs's
    waiting players watch. While `urgent()` is true (someone is watching the
    file) TIERING_PROMOTE_STREAM_FETCHES chunks are fetched at once, so the fill
    lines can land out of order; otherwise one at a time, and `pause()` is
    called before each chunk (it blocks while a watched file is being fetched).
    `chunk` is kept for callers; one read is always one list chunk.

    `rescue` (see _fill_middle) rebuilds a stretch whose chunks no copy can give from another
    release (the live stitch). The stitched file then differs from the original inside the
    stretch: step 2 checks every other byte against the manifest and the chunk list, and the
    row takes the new sha256.

    `torrent` (torrent.Hook, or None) is a byte-identical copy in the local torrent client: started
    at the first chunk no Usenet copy has, then read like a twin (see _fill_middle).

    `repair` (repair.Hook, or None): a chunk no copy has is parked while the fill goes on, and the lost
    articles are rebuilt from the release's PAR2 recovery volumes before step 2 (see repair.py)."""
    with _id_lock(db, id) as held:
        if not held:
            return Result(False, None, 0, _BUSY)
        try:
            md = manifest_dir or os.environ.get("TIERFS_MANIFESTS")
            if apply and md:
                settle_shorten(db, id, md, punch=False)
            pend = bool(md) and _unhashed(md, id)
            # a hash build reads the same middle and writes the same records
            with _alive(md, id) if pend else contextlib.nullcontext(), \
                    _id_lock(db, f"{id}.hash") if pend else contextlib.nullcontext(True) as free:
                if not free:
                    cur = st.get(db, id) or {}
                    return Result(False, cur.get("state"), int(cur.get("step") or 0), _BUSY)
                return _promote(db, id, reader, apply, chunk, manifest_dir, after_step, path_map, want,
                                urgent, pause, rescue, torrent, repair, stop=stop)
        except _StateMoved as e:  # someone else failed the row mid-promote: leave their mark
            cur = st.get(db, id) or {}
            return Result(False, cur.get("state"), int(cur.get("step") or 0), str(e))
        except Stopping:  # between chunks or in the step-2 read: the fill file keeps what is done
            cur = st.get(db, id) or {}
            return Result(False, cur.get("state"), int(cur.get("step") or 0), STOPPED)


def _unhashed(manifest_dir, id) -> bool:
    """A swapped or born release whose middle was never read: no chunk list and no sha256 yet."""
    try:
        with open(manifest_path(manifest_dir, id)) as f:
            return json.load(f).get("pending") is True
    except (OSError, ValueError, AttributeError):
        return False


@contextlib.contextmanager
def _alive(manifest_dir, id):
    """Held while the promote of a never hashed row runs: a killed one leaves its fill file behind, and tierfs
    (handle.promoteAlive) must not make a player wait for it. The kernel frees it with the process."""
    with open(manifest_path(manifest_dir, id)) as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # tierfs holds it for an instant when it looks
        yield


def _short_remote(db, id, offset, step):
    """A short read is transient the first times; the same offset SHORT_LIMIT times in a
    row means the remote is permanently short: stop (state=failed) and raise an alert."""
    st.log_event(db, id, "promote_short_read", {"offset": offset})
    run = 0
    for e in reversed(st.events(db, id)):
        if e["kind"] in NO_VERDICT_EVENTS:
            continue
        if e["kind"] == "promote_short_read" and e["detail"].get("offset") == offset:
            run += 1
        else:
            break
    if run < SHORT_LIMIT:
        reason = f"short read at {offset} (attempt {run} of {SHORT_LIMIT})"
        log.warning("%s: %s", id, reason)
        return Result(False, "promoting", step, reason)
    reason = (f"the remote is permanently short at offset {offset} ({run} attempts in a row); "
              "promote cannot finish, use the restore path")
    _fail(db, id, reason, offset=offset)
    st.log_event(db, id, "promote_short_remote", {"offset": offset, "attempts": run})
    return Result(False, "failed", step, REASON_SHORT_REMOTE)


def _strikes(db, id, kind, skip=()):
    """(run, first_ts): how many `kind` events end the row's event log in a row (events of
    the `skip` kinds and NO_VERDICT_EVENTS between them do not break the run), and when the
    first was logged."""
    run, first = 0, None
    for ev in reversed(st.events(db, id)):
        if ev["kind"] in skip or ev["kind"] in NO_VERDICT_EVENTS:
            continue
        if ev["kind"] != kind:
            break
        run += 1
        first = ev["ts"]
    return run, first


def _span_s() -> float:
    try:
        return float(os.environ.get("TIERING_READ_ERROR_SPAN_S", READ_ERROR_SPAN_S))
    except ValueError:
        return READ_ERROR_SPAN_S


def _read_error(db, id, e, step):
    """A reader fault that is not a bad chunk or a short read (the release is gone, the
    server answers EIO, altmount or the network is down). Transient: READ_ERROR_LIMIT promotes
    in a row that end on one, AND the first of them at least READ_ERROR_SPAN_S ago, means the
    remote cannot be read: stop (state=failed). A shorter outage never fails the row."""
    detail = f"{type(e).__name__}: {e}"
    st.log_event(db, id, "promote_read_error", {"reason": detail})
    run, first = _strikes(db, id, "promote_read_error")
    now = time.time()
    span = getattr(e, "span_s", None)  # a test-unreadable row's error (runner.TestUnreadable) needs no 24 h
    if run < READ_ERROR_LIMIT or now - (first or now) < (_span_s() if span is None else span):
        log.warning("%s: %s", id, detail)
        return Result(False, "promoting", step, detail)
    reason = (f"the remote cannot be read ({run} promotes in a row ended on a read error "
              f"over {(now - first) / 3600:.0f} h, last {detail}); promote cannot "
              "finish, use the restore path")
    _fail(db, id, reason, attempts=run)
    st.log_event(db, id, "promote_unreadable_remote", {"attempts": run})
    return Result(False, "failed", step, REASON_UNREADABLE)


def _swapped(lib, stub, state, step) -> bool:
    """The swap is done: only meaningful for a row that is promoting past step 2.
    L is the stub's inode, or (stub already unlinked, step>=4) a regular file."""
    if state != "promoting" or step < 3:
        return False
    try:
        ls = os.lstat(lib)
    except OSError:
        return False
    if not stat_mod.S_ISREG(ls.st_mode):
        return False
    try:
        return _same_inode(ls, os.lstat(stub))
    except OSError:
        return step >= 4


def _retry_budget() -> float:
    try:
        return max(0.0, float(os.environ.get("TIERING_PROMOTE_RETRY_S", DEFAULT_RETRY_S)))
    except ValueError:
        return DEFAULT_RETRY_S


def _stream_fetches() -> int:
    try:
        n = int(os.environ.get("TIERING_PROMOTE_STREAM_FETCHES", DEFAULT_STREAM_FETCHES))
    except ValueError:
        return DEFAULT_STREAM_FETCHES
    return min(max(n, 1), MAX_STREAM_FETCHES)


def _need_fetches() -> int:
    try:
        n = int(os.environ.get("TIERING_PROMOTE_NEED_FETCHES", NEED_FETCHES))
    except ValueError:
        return NEED_FETCHES
    return min(max(n, 1), MAX_STREAM_FETCHES)


def _env_s(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, default)))
    except ValueError:
        return default


def _promote(db, id, reader, apply, chunk, manifest_dir, after_step, path_map=None, want=None,
             urgent=None, pause=None, rescue=None, torrent=None, repair=None, ends_checked=False,
             stop=None) -> Result:
    t_promote = time.monotonic()
    row = st.get(db, id)
    if row is None:
        return Result(False, None, 0, "unknown id")
    state, step = row["state"], int(row.get("step") or 0)
    if state == "whole":
        return Result(True, state, step, "already whole", dry_run=not apply)
    if apply and os.environ.get("TIERING_APPLY") != "1":
        return Result(False, state, step, "TIERING_APPLY=1 is not set; refusing to apply")
    if state not in ("offloaded", "promoting", "failed", "offloading"):
        return Result(False, state, step, f"state {state!r} cannot be promoted")
    manifest_dir = manifest_dir or os.environ.get("TIERFS_MANIFESTS")
    if not manifest_dir:
        return Result(False, state, step, "manifest_dir not given and TIERFS_MANIFESTS unset")
    share, stub = row["lib_path"], row["stub_path"]
    lib, reason = _resolve_lib(share, path_map) if share else ("", "")
    if reason:
        return Result(False, state, step, reason)
    size, head_len, tail_len = row["size"], row["head_len"], row["tail_len"]
    mtime_ns = row["mtime_ns"]
    unhashed = _unhashed(manifest_dir, id)  # this promote makes the chunk list and the sha256 from what it fetches
    if not (lib and stub and (row.get("sha256") or unhashed) and size and head_len and tail_len):
        return Result(False, state, step, "row is missing facts needed to promote")
    ext = os.path.splitext(lib)[1]
    tmp = lib + TMP_SUFFIX
    mpath, cpath = manifest_path(manifest_dir, id), chunks_path(manifest_dir, id)
    fpath = fill_path(manifest_dir, id)

    def ours_symlink():
        return os.path.islink(lib) and os.path.basename(os.readlink(lib)) == f"{id}{ext}"

    # An offload that is stuck before the swap while L is still the original
    # file: abort it cleanly so the file stays whole and can be played.
    if state == "offloading":
        try:
            ls = os.lstat(lib)
        except OSError as e:
            return Result(False, state, step, f"cannot stat L: {e}")
        if stat_mod.S_ISREG(ls.st_mode):
            if (ls.st_dev, ls.st_ino) != (row.get("dev"), row.get("ino")):
                return Result(False, state, step, "L is not the file that was being offloaded")
            if not apply:
                log.info("dry run: would abort the offload of %s; the file stays whole", id)
                return Result(True, state, step, "dry run", dry_run=True)
            if os.path.lexists(stub) and _same_inode(os.lstat(stub), ls):
                os.unlink(stub)
            _rm_our_symlink(tmp, id, lib)
            _rm(mpath)
            _rm(cpath)
            _rm(fpath)
            subkeep.remove(stub, id)
            st.set_state(db, id, "whole", step=0, stub_path=None)
            st.log_event(db, id, "offload_aborted", {"at_step": step})
            return Result(True, "whole", 0, "offload aborted; file is whole")
        if apply and ours_symlink() and os.path.lexists(tmp):
            # died between the exchange and the settle: whatever sits at tmp is
            # either our original (drop the extra link) or an arr upgrade (put it back)
            res = _settle_offload_tmp(db, row, lib, stub, tmp, manifest_dir, step)
            if res is not None:
                return res

    swapped = _swapped(lib, stub, state, step)
    if not swapped:
        if not os.path.isfile(stub) or os.path.islink(stub):
            return Result(False, state, step, "stub is missing")
        if apply and state == "promoting" and step >= 4 and not ours_symlink():
            # the swap is recorded, yet L is gone or is not the stub's inode: it was
            # replaced or deleted since; no retry can change that
            return _promote_takeover(db, id, lib, stub, fpath, head_len, step)
        if (not ours_symlink() and apply and state == "promoting"
                and (not os.path.lexists(lib) or _other_id_link(db, lib, id))):
            # L was renamed or removed (an arr rename), or an arr rename shuffle put another
            # tracked title's link there: not new media, so nothing is failed or orphaned. The
            # fill needs only the stub, so it goes on and the filled stub serves this row's
            # players wherever its own link now is; the swap decides (see _promote_swap)
            pass
        elif not ours_symlink():
            if apply and state == "promoting" and os.path.lexists(lib):
                # the arr put another file at L while the promote was under way (an upgrade or
                # a re-import): no retry can change that; the orphan cleanup frees the stub
                st.log_event(db, id, "takeover_orphan",
                             {"stub": stub, "lib": lib, "reason": "L replaced while promoting"})
                _mark_failed(fpath, head_len)
                _fail(db, id, "L replaced", orphan_stub=stub)
                return Result(False, "failed", step, "L replaced")
            return Result(False, state, step, "L is not the tierfs symlink for this id")
    reason = _no_exchange() if not swapped else ""
    if reason and apply:
        return Result(False, state, step, reason)

    # the chunk list is needed only while filling
    chunk_digests, chunk_size, man = None, CHUNK_SIZE, {}
    if not swapped and (state != "promoting" or step < 1):
        try:
            with open(mpath) as f:
                man = json.load(f)
            blob = b""
            if not unhashed:
                with open(cpath, "rb") as f:
                    blob = f.read()
        except (OSError, ValueError) as e:
            return Result(False, state, step, f"manifest or chunk list unreadable: {e}")
        chunk_size = int(man.get("chunk_size") or 0)
        mid = size - tail_len - head_len
        if chunk_size <= 0 or not unhashed and (blake3.blake3(blob).hexdigest() != man.get("chunks_b3")
                                                or len(blob) != 32 * -(-mid // chunk_size)):
            return Result(False, state, step, "chunk list is missing or does not match the manifest")
        chunk_digests = [blob[i:i + 32] for i in range(0, len(blob), 32)] or [None] * -(-mid // chunk_size)

    if not apply:
        log.info("dry run: would promote %s: fill [%d, %d) from remote, check chunks and sha256, "
                 "exchange over %s", id, head_len, size - tail_len, lib)
        return Result(True, state, step, "dry run", dry_run=True)

    # An offload that has not punched yet: the stub still holds every byte, so there is
    # nothing to fetch. A recorded step below 6 is not proof (a crash between the punch
    # and its record leaves step 5 on a punched stub), so the stub's sha256 decides; a
    # punched stub does not match and is filled from the remote as usual.
    stub_whole = state == "offloading" and step < OFFLOAD_PUNCH_STEP and _stub_is_whole(stub, row)

    if state != "promoting":
        # fill (1) and hash (2) are done for a whole stub: go on at the mtime
        step = 2 if stub_whole else 0
        if not st.update_if(db, id, state, state="promoting", step=step):
            # another writer (auto restore, the runner) moved the row since it was read: its mark stands
            cur = st.get(db, id) or {}
            return Result(False, cur.get("state"), int(cur.get("step") or 0),
                          f"row left state {state} before the promote started")
        st.log_event(db, id, "promote_start", {"from": state, **({"stub_whole": True}
                                                                  if stub_whole else {})})
        state = "promoting"

    # ---- step 1: fill the middle (only that range, chunk by chunk), fsync
    if step < 1:
        # a `failed` line left by a promote that was cut short (a restart during its hold, or
        # the pass before): this one is about to fetch, so the line must not end players' waits
        # or make tierfs skip asking for the file
        made = not swapped and not os.path.exists(fpath)  # this promote makes the file: it removes it on an early exit
        if fill_has_failed(fpath):
            _drop_failed_lines(fpath)
            made = made or (not swapped and os.path.getsize(fpath) == 0)  # it left the file empty: also this promote's to remove
        try:
            waits = not swapped and urgent is not None and urgent()
            if waits:  # a player waits: tierfs must see the promote before the head/tail check
                try:
                    fd = os.open(fpath, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
                    try:
                        os.write(fd, b"wait\n")
                    finally:
                        os.close(fd)
                except OSError:  # a lost write only costs tierfs the early sight of the promote
                    log.warning("promote of %s: the wait line was not written", id[:8])
            if not swapped:  # a player read of a seam chunk must not wait for the head/tail check
                _list_seams_early(stub, fpath, row, head_len, size - tail_len, chunk_size, chunk_digests)
            # the stub's own head and tail must match the manifest before a whole-file fill is spent
            bad = ""
            # a complete fill has nothing to wait for: a resumed promote checks the ends first, as before
            lacks = waits and len(_read_fill(fpath, head_len, chunk_size, len(chunk_digests))) < len(chunk_digests)
            if lacks and not ends_checked:
                # hashing the whole ends would stall the player; step 2's sha256 catches bad ends first
                log.info("promote of %s: head/tail check deferred, a player waits", id[:8])
            elif not ends_checked:
                t_ends = time.monotonic()
                bad = _stub_ends_problem(stub, man, size, livestitch.undo(stub, id))
                log.info("promote of %s: head/tail check %.1f s", id[:8], time.monotonic() - t_ends)
                ends_checked = True
            if bad:
                res = _repair_stub_ends(db, reader, row, man, stub, fpath, bad, step)
                if res is not None:
                    if made and res.state != "failed":  # a permanent failure keeps its line for waiting players
                        _rm(fpath)
                    return res
            # the chunks still to write must fit, with a margin (a full disk stops here): the
            # restore's 1 GiB, or 1% of the volume when that is smaller, so a small disk can still
            # take a promote that fits it
            todo = len(chunk_digests) - len(_read_fill(fpath, head_len, chunk_size, len(chunk_digests)))
            du = shutil.disk_usage(os.path.dirname(stub) or ".")
            # no room is kept for a live rebuild here: most promotes never rebuild, and its replacement cache
            # keeps a piece only while the fill's remaining chunks and livestitch.WORK_MARGIN stay free
            if todo and du.free < todo * chunk_size + min(RESTORE_SPACE_MARGIN, du.total // 100):
                res = _stall_players(db, id, fpath, head_len, "promote_disk_full",
                                     "not enough free space beside the stub to fill the middle", step)
                if made:  # no fill runs: a left file would slow tierfs's failing reads
                    _rm(fpath)
                return res
        except Exception:  # a "wait" line with no failed line would make players wait for good (each retry counts as progress)
            _mark_failed(fpath, head_len)
            _sleep(FAILED_HOLD_S)
            _drop_failed_lines(fpath)
            if made:
                _rm(fpath)
            raise
        log.info("promote of %s: %.1f s from start to the fill", id[:8], time.monotonic() - t_promote)
        # a row with a twin: the chunk's bytes may come from either upload, so no PAR2 repair
        rp = repair if repair is not None and not any(r for r, _ in st.twins(row)) else None  # a twin on the own path is no twin
        try:
            undecided = _fill_middle(
                _Unhashed(reader, row) if unhashed else reader, row, stub, lib, chunk_size, chunk_digests, fpath,
                want, _retry_budget(),
                urgent, pause, rescue, gone_known=_articles_gone(db, id, row) or torrent_row(row), torrent=torrent,
                repair=rp, stop=stop, learn=cpath if unhashed else None)
            if rp is not None and rp.bad:
                res = _repair_chunks(db, id, rp, row, stub, fpath, chunk_size, chunk_digests, step,
                                     learn=cpath if unhashed else None)
                if res is not None:
                    return res
            if undecided:
                # No verdict is no loss: nothing is failed, rebuilt or replaced. The fill stays, so the next play reads
                # only these chunks again, and the promote ends once their articles can be read.
                # shortcut: the stub keeps its middle on disk until then, punch it again when such rows add up
                if not st.update_if(db, id, "promoting", state="offloaded", step=7):
                    raise _StateMoved("row left state promoting before its undecided chunks were noted")
                st.log_event(db, id, "promote_undecided", {"offsets": [head_len + k * chunk_size for k in sorted(undecided)]})
                log.warning("%s: %d chunks hold zeros no article could settle; the row stays offloaded", id, len(undecided))
                return Result(False, "offloaded", 7, REASON_UNDECIDED)
        except Stopping:
            raise
        except ChunkMismatch as e:
            _fail(db, id, f"chunk mismatch from the remote at offset {e.offset}; nothing swapped",
                  offset=e.offset)
            return Result(False, "failed", step, REASON_CHUNK_MISMATCH)
        except OpsError as e:  # a refusal about the stub itself: retrying cannot help
            _mark_failed(fpath, head_len)
            _fail(db, id, f"fill refused: {e}")
            return Result(False, "failed", step, str(e))
        except ShortRead as e:
            res = _short_remote(db, id, e.offset, step)
            if res.state == "failed":  # permanent: waiting players must not hang
                _mark_failed(fpath, e.offset)
            return res
        except LocalWriteError as e:  # the local disk, not the reader: stay resumable
            kind = "promote_disk_full" if e.errno in (errno.ENOSPC, errno.EDQUOT) else "promote_write_error"
            return _stall_players(db, id, fpath, head_len, kind,
                                  f"cannot write the stub, promote waits: {e}", step)
        except Exception as e:  # reader trouble: stay resumable, but tell the waiting players
            # The retry budget for this chunk is spent. A player is waiting at most
            # TIERFS_WAIT_S; give it its error now. The row stays `promoting`, so the
            # line is only a signal for the players waiting at this moment: it is taken
            # off again after FAILED_HOLD_S, or a later read would fail at once and never
            # ask for the file (tierfs sends no `want` while a failed line stands).
            _mark_failed(fpath, head_len)
            res = _read_error(db, id, e, step)
            if res.state == "failed":  # permanent: the line stays, as for a short remote
                return res
            _sleep(FAILED_HOLD_S)
            _drop_failed_lines(fpath)
            return res
        _record(db, id, 1, "promoting", after_step)
        step = 1

    # ---- step 2: whole-file sha256
    if step < 2:
        spans = livestitch.applied(stub, id)  # final here: the fill closed its rebuild
        fill_pause = pause

        def pause():  # the fill's rule: never for a promote a viewer waits on
            if not _hot(urgent):
                fill_pause()
        if fill_pause is None:
            pause = None
        first = not row["sha256"]  # no hash to compare with: the ends and every chunk must be what was written
        got, why = (_sha256_stitched(stub, row, mpath, cpath, spans, livestitch.undo(stub, id),
                                     livestitch.edges(stub, id), stop, pause)
                    if spans or first else (_sha256_file(stub, stop, pause), ""))
        if got == row["sha256"]:
            spans, why = [], ""
        wrong = bool(why) if spans or first else got != row["sha256"]
        if wrong and not ends_checked and not swapped:  # a stitch's own end edits are in undo
            # the up-front ends check was deferred (a player waited): damaged ends are repaired
            # and the middle filled again, once per call
            try:
                with open(mpath) as f:
                    man = man or json.load(f)
                bad = _stub_ends_problem(stub, man, size, livestitch.undo(stub, id)) if man.get("remote_path") else ""
            except (OSError, ValueError):
                bad = ""
            if bad:
                if not st.update_if(db, id, "promoting", step=0):
                    raise _StateMoved("row left state promoting before the ends repair")
                res = _repair_stub_ends(db, reader, row, man, stub, fpath, bad, 0)
                if res is not None:
                    return res
                if (st.get(db, id) or {}).get("state") != "promoting":  # another writer failed the row during the rebuild: its mark stands
                    raise _StateMoved("row left state promoting during the ends repair")
                if repair is not None:
                    repair.bad.clear()  # park() counts stale keys against its cap; the refill re-parks what it still lacks
                return _promote(db, id, reader, apply, chunk, manifest_dir, after_step, path_map, want,
                                urgent, pause, rescue, torrent, repair, ends_checked=True, stop=stop)
        if wrong:
            # The listed chunks cannot be trusted: a retry must refetch them, and
            # players waiting on this file must be told at once.
            # Revert first: a fill file reset while the record still says applied would have a
            # retry keep the stretch's chunks as done and fail the same way again.
            livestitch.revert(stub, id)  # the refetch brings the original back: no stretch stands
            _reset_failed(fpath, head_len)
            _fail(db, id, "sha256 mismatch after filling the stub; nothing swapped",
                  expected=row["sha256"], got=got, **({"stitch": why} if why else {}))
            return Result(False, "failed", step, "sha256 mismatch")
        if spans:
            # a live stitch rebuilt these stretches from another release; everything else is the
            # original's (checked above). The file is now this one and plays correctly, but no
            # release has its hash. The follow-up is queued in kv `stitched_pending`; the runner
            # pass drives it once nobody plays the file (a Plex-idle, no-open-reader background
            # replace swaps a qualifying whole release in, and retries on its cooldown).
            rep = (livestitch.load_state(stub, id) or {}).get("report") or []
            # the follow-up goes in first: a stop between the two writes must not leave the stitched
            # hash kept with no follow-up queued (a resumed step 2 then sees its own hash and no
            # stretch, and the original's hash would be lost). An entry whose row still has `was`
            # is kept while the row is promoting, so a resumed step 2 finds it.
            st.kv_update(db, "stitched_pending",
                         lambda cur: {**(cur or {}), str(id): {"was": row["sha256"], "since": time.time()}},
                         {})
            if not st.update_if(db, id, "promoting", sha256=got):
                raise _StateMoved("row left state promoting before the stitched sha256 was kept")
            st.log_event(db, id, "stitched", {"ranges": spans, "patched": livestitch.patched(stub, id),
                                              "was": row["sha256"], "report": rep})
            row["sha256"] = got
        elif first:
            if not st.update_if(db, id, "promoting", sha256=got):
                raise _StateMoved("row left state promoting before its first sha256 was kept")
            st.log_event(db, id, "substitute_hashed", {"by": "promote", "sha256": True})
            row["sha256"] = got
        _record(db, id, 2, "promoting", after_step)
        step = 2

    # ---- step 3: restore mtime
    if step < 3:
        os.utime(stub, ns=(mtime_ns, mtime_ns))
        _record(db, id, 3, "promoting", after_step)
        step = 3

    # ---- step 4: hardlink stub to L.tierfs-tmp, exchange with L, check what came out
    if step < 4:
        res = _promote_swap(db, row, lib, stub, tmp, ours_symlink)
        if res is not None:
            if res.state == "failed":
                _mark_failed(fpath, head_len)
            return res
        _fsync_dir(os.path.dirname(lib) or ".")
        try:
            _record(db, id, 4, "promoting", after_step)
        except _StateMoved:
            # L is already the verified whole file: another writer's mark (an auto restore, the
            # runner) must not strand a failed row with a whole local file that no tool accepts
            st.log_event(db, id, "promote_swap_state_moved", {})
        step = 4

    # ---- step 5: drop the stub's extra link, the manifest, the chunk list and the fill file
    try:
        ls = os.lstat(lib)
    except FileNotFoundError:
        if os.path.lexists(stub):  # L went away after the swap
            return _promote_takeover(db, id, lib, stub, fpath, head_len, step)
        raise
    if not stat_mod.S_ISREG(ls.st_mode):
        raise OpsError("L is not a regular file after the swap")
    if os.path.lexists(stub):
        if not _same_inode(os.lstat(stub), ls):  # L is another file now; the stub is not ours to unlink
            return _promote_takeover(db, id, lib, stub, fpath, head_len, step)
        os.unlink(stub)
        _point("promote.stub_unlinked")
    _fsync_dir(os.path.dirname(stub) or ".")  # the unlink is durable before state=whole
    livestitch.drop(stub, id)
    _rm(mpath)
    _point("promote.manifest_removed")
    _rm(cpath)
    _rm(fpath)
    subkeep.remove(stub, id)
    _fsync_dir(os.path.dirname(lib) or ".")
    st.set_state(db, id, "whole", step=0, stub_path=None, head_b3=None, tail_b3=None,
                 last_ok_ts=time.time())
    st.log_event(db, id, "promoted", {})
    _drop_restore_leftovers(db, id, lib)
    if after_step:
        after_step(5)
    return Result(True, "whole", 5)


def _repair_chunks(db, id, rp, row, stub, fpath, chunk_size, digests, step, learn=None):
    """The chunks the fill parked (repair.Hook.park), rebuilt from the release's PAR2 volumes, written
    and listed like fetched ones. None when done, else the Result that ends this call."""
    from . import repair as repair_mod  # lazy: it reaches the Usenet reader
    off0 = min(rp.bad)
    try:
        fixed = rp.run(stub, row["size"], chunk_size, row["head_len"], row["size"] - row["tail_len"], digests)
    except repair_mod.RepairFailed as e:
        _mark_failed(fpath, off0)
        if not e.final:  # a Usenet error: resumable, the hook counts the tries
            _sleep(FAILED_HOLD_S)
            _drop_failed_lines(fpath)
            return Result(False, "promoting", step, f"PAR2 repair waits: {e.reason}")
        _fail(db, id, f"chunk mismatch from the remote at offset {off0}; PAR2 repair: {e.reason}; "
                      "nothing swapped", offset=off0)
        return Result(False, "failed", step, REASON_CHUNK_MISMATCH)
    try:
        fd = os.open(stub, os.O_WRONLY)
        ffd = os.open(fpath, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        cfd = os.open(learn or os.devnull, os.O_WRONLY)
        try:
            for off, data in sorted(fixed.items()):
                view, w = memoryview(data), 0
                while w < len(data):
                    w += os.pwrite(fd, view[w:], off + w)
                os.fdatasync(fd)
                if learn:
                    _learn(cfd, digests, (off - row["head_len"]) // chunk_size, data)
                    os.fdatasync(cfd)
                os.write(ffd, f"{off}\n".encode())
            os.fsync(fd)
        finally:
            os.close(fd)
            os.close(ffd)
            os.close(cfd)
    except OSError as e:
        return _stall_players(db, id, fpath, row["head_len"], "promote_write_error",
                              f"cannot write the repaired chunks, promote waits: {e}", step)
    return None


def _stub_ends_problem(stub, man, size, undo=()) -> str:
    """"" when the stub's head and tail hash to the manifest's, else which end differs. A
    stub that cannot be read is left to the fill, which reports it. `undo`: the original
    bytes under a live stitch's patches, put back for the check."""
    try:
        hl, tl = int(man["head_len"]), int(man["tail_len"])
        undo = sorted(undo) or None
        if _b3_range(stub, 0, hl, undo=undo) != man["head_b3"]:
            return "head"
        if _b3_range(stub, size - tl, tl, undo=undo) != man["tail_b3"]:
            return "tail"
    except (KeyError, TypeError, ValueError, OSError, OpsError):
        return ""
    return ""


def _repair_stub_ends(db, reader, row, man, stub, fpath, bad, step):
    """The stub's head or tail was changed on disk: rebuild both from the remote (restub's
    build), drop the fill file (the rebuilt stub has no middle) and go on. None when
    repaired, else the Result that ends this call."""
    from . import restub
    id = row["id"]
    sources = [man["remote_path"]]
    sources += [r for r, _ in st.twins(row) if r and r not in sources]
    st.log_event(db, id, "promote_stub_damaged", {"part": bad})
    try:
        kind, why = restub.rebuild_ends(reader, man, stub, sources, fill=fpath)
    except OSError as e:
        return _stall(db, id, "promote_write_error", f"cannot rebuild the stub, promote waits: {e}",
                      "promoting", step)
    if kind == "down":
        return _stall_players(db, id, fpath, int(man.get("head_len") or 1), "promote_repair_wait",
                              f"stub {bad} is damaged and the remote is down; promote waits", step)
    if kind != "ok":
        # The damage is local; the remote may merely have answered wrongly (a size mismatch, a
        # moved mapping). That never says the release is lost, so it is not REASON_UNREADABLE
        # (which starts the lost-file flow): retry, and only after READ_ERROR_LIMIT in a row
        # give up on the promote and leave the restore path.
        reason = f"stub {bad} is damaged and cannot be rebuilt from the remote: {why}"
        st.log_event(db, id, "promote_stub_unrepairable", {"reason": reason})
        run, _ = _strikes(db, id, "promote_stub_unrepairable", skip=("promote_stub_damaged",))
        if run < READ_ERROR_LIMIT:
            log.warning("%s: %s", id, reason)
            hl = int(man.get("head_len") or 1)
            _mark_failed(fpath, hl)  # no event: the strike count reads the events in a row
            _sleep(FAILED_HOLD_S)
            _drop_failed_lines(fpath)
            return Result(False, "promoting", step, reason[:500])
        _mark_failed(fpath, int(man.get("head_len") or 1))
        _fail(db, id, reason[:500])
        return Result(False, "failed", step, REASON_STUB_DAMAGED)
    st.log_event(db, id, "promote_stub_rebuilt", {"part": bad})
    return None


def _promote_takeover(db, id, lib, stub, fpath, head_len, step):
    """L was replaced or deleted after the swap was recorded, before the stub was unlinked.
    The row fails with the note the orphan cleanup looks for; the stub is left for it."""
    reason = "L replaced"
    st.log_event(db, id, "takeover_orphan",
                 {"stub": stub, "lib": lib, "reason": f"{reason} after the swap, before the stub was unlinked"})
    _mark_failed(fpath, head_len)
    _fail(db, id, reason, orphan_stub=stub)
    return Result(False, "failed", step, reason)


def _stub_is_whole(stub, row) -> bool:
    """The stub is a regular file of the row's size whose bytes hash to the row's sha256."""
    try:
        s = os.lstat(stub)
        if not stat_mod.S_ISREG(s.st_mode) or s.st_size != row["size"]:
            return False
        return _sha256_file(stub) == row["sha256"]
    except OSError:
        return False


def _drop_restore_leftovers(db, id, lib) -> None:
    """A restore that stopped leaves L.restore-tmp (up to a whole file) and its marker. Once
    the row is whole again the restore is moot. The caller holds the id's lock, which a
    running restore of this row holds too, so none is running now."""
    try:
        with contextlib.suppress(OSError):
            tmp = lib + RESTORE_TMP_SUFFIX
            if stat_mod.S_ISREG(os.lstat(tmp).st_mode) and not _same_regular(tmp, lib):
                os.unlink(tmp)
        if st.kv_get(db, _restore_key(id)):
            st.kv_set(db, _restore_key(id), None)
    except Exception as e:  # the promote is done; this is only tidying
        log.warning("%s: could not remove the restore leftovers: %s", id, type(e).__name__)


def _other_id_link(db, lib, id) -> bool:
    """L is the tierfs symlink of another row (an arr rename shuffle between two offloaded
    titles), not a file the arr imported: the stub of that row's link is not ours to orphan."""
    try:
        if not os.path.islink(lib):
            return False
        base = os.path.basename(os.readlink(lib))
    except OSError:
        return False
    other = os.path.splitext(base)[0]
    return other != id and st.get(db, other) is not None


def _other_id_wait(db, id, step):
    """L holds another tracked id's link (an arr rename shuffle). The promote waits, for as
    long as it takes, whatever its step: the row stays `promoting`, where neither the runner's
    reconcile nor the orphan cleanup acts, so nothing is failed or freed. The runner alerts
    once on REASON_OTHER_ID_LINK. Handing the row back to `offloaded` would not get its link
    followed either: the relocate acts only on a missing L, and this L is not missing."""
    return _stall(db, id, "promote_swap_wait", REASON_OTHER_ID_LINK, "promoting", step)


def _promote_swap(db, row, lib, stub, tmp, ours_symlink):
    """None when L is the stub's inode and tmp is settled, else a Result."""
    id = row["id"]
    if not _same_regular(lib, stub):
        if not ours_symlink():
            if not os.path.lexists(lib):
                # L was renamed or removed while the stub filled: the stub is whole and
                # verified, so nothing is failed; the promote waits (the row stays servable)
                # The row goes back to offloaded with the fill kept: the runner follows an
                # arr rename (or calls the delete gone) for offloaded rows only, and the next
                # promote of a relocated L finds the middle already filled.
                if not st.update_if(db, id, "promoting", state="offloaded", step=7):
                    raise _StateMoved("row left state promoting before the swap wait")
                st.log_event(db, id, "promote_swap_wait", {"reason": "L is missing at swap time"})
                log.warning("%s: L is missing at swap time; the filled stub waits as offloaded", id)
                return Result(False, "offloaded", 7, "L is missing at swap time; promote waits")
            if _other_id_link(db, lib, id):
                return _other_id_wait(db, id, 3)
            st.log_event(db, id, "takeover_orphan",
                         {"stub": stub, "lib": lib, "reason": "L replaced before the swap"})
            _fail(db, id, "L replaced", orphan_stub=stub)  # the note the orphan cleanup matches
            return Result(False, "failed", 3, "L changed before the swap")
        _require_real_fs(os.path.dirname(lib) or ".", stub)
        if os.path.lexists(tmp):
            if not os.path.islink(tmp) and not _same_inode(os.lstat(tmp), os.lstat(stub)):
                return Result(False, "promoting", 3, f"{tmp} exists and is not ours")
            os.unlink(tmp)
        os.link(stub, tmp)
        _point("promote.tmp_linked")
        _try_exchange(tmp, lib)  # atomic: L is the stub's inode, tmp holds whatever was at L
        _point("promote.exchanged")
    try:
        ts = os.lstat(tmp)
    except FileNotFoundError:
        return None
    if os.path.islink(tmp) and ours_tmp_symlink(ts, tmp, id, lib):
        os.unlink(tmp)
        _point("promote.tmp_unlinked")
        return None
    if stat_mod.S_ISREG(ts.st_mode) and _same_inode(ts, os.lstat(stub)):
        os.unlink(tmp)
        return None
    # something else was at L (a new import): put it back, keep the stub
    _exchange(tmp, lib)
    if os.path.lexists(tmp) and _same_regular(tmp, stub):
        os.unlink(tmp)
    reason = (f"L was replaced during the swap; swap undone; the original is kept at {stub}, "
              "and the file at L is unmanaged")
    st.log_event(db, id, "takeover_orphan", {"stub": stub, "lib": lib, "reason": reason})
    _fail(db, id, "L replaced", detail=reason, orphan_stub=stub)  # the note the orphan cleanup matches
    return Result(False, "failed", 3, "L replaced during the swap")


def ours_tmp_symlink(ts, tmp, id, lib) -> bool:
    ext = os.path.splitext(lib)[1]
    return stat_mod.S_ISLNK(ts.st_mode) and os.path.basename(os.readlink(tmp)) == f"{id}{ext}"


def _same_regular(a, b) -> bool:
    try:
        sa, sb = os.lstat(a), os.lstat(b)
    except OSError:
        return False
    return stat_mod.S_ISREG(sa.st_mode) and _same_inode(sa, sb)


def _span_done(done, idx, n_chunks, chunk_size) -> bool:
    """The chunk at idx and the rest of the WANT_SPAN after it are all on disk. A want
    there comes from a reader that is not waiting (a new handle's ask for the start of
    the middle, which Plex makes on every seek), so it must not pull the fill away from
    a viewer who is; a reader that runs out of data wants the missing chunk itself."""
    k = max(1, WANT_SPAN // chunk_size)
    return all(i in done for i in range(idx, min(idx + k, n_chunks)))


def _read_fill(path, start, chunk_size, n) -> set[int]:
    """Chunk indexes the fill file lists. Lines that are not a chunk start of
    this middle (a `failed` line, a torn last line) are ignored."""
    done = set()
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return done
    for line in raw.split(b"\n")[:-1]:  # the last piece has no newline: torn
        try:
            off = int(line)
        except ValueError:
            continue
        if off >= start and (off - start) % chunk_size == 0 and (off - start) // chunk_size < n:
            done.add((off - start) // chunk_size)
    return done


def _mark_failed(path, offset) -> None:
    """Tell tierfs's waiting players the promote has given up: a `failed` line,
    on disk before this returns."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
    except OSError:
        log.exception("could not write the failed line to %s", path)
        return
    try:
        size = os.fstat(fd).st_size
        torn = size > 0 and os.pread(fd, 1, size - 1) != b"\n"
        os.write(fd, (b"\n" if torn else b"") + f"failed {offset}\n".encode())  # close a torn last line
        os.fsync(fd)
    except OSError:  # the manifest disk is full or failing: the caller still returns its Result
        log.exception("could not write the failed line to %s", path)
    finally:
        os.close(fd)


def _reset_failed(path, offset) -> None:
    """Replace the fill file with one that holds only a `failed` line: no chunk
    in it can be trusted any more."""
    _write_atomic(path, f"failed {offset}\n".encode())


def _drop_failed_lines(path) -> None:
    """A promote that starts again after a failure must not leave the old
    `failed` line in front of tierfs's waiting readers. A torn last line (a power loss
    mid-append) goes too: the next append would be glued to it, and the digits of two
    offsets run together can name a chunk that was never written."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return
    if b"failed" not in raw and raw[-1:] in (b"", b"\n"):
        return
    keep = b"".join(ln + b"\n" for ln in raw.split(b"\n")[:-1] if not ln.startswith(b"failed"))
    _write_atomic(path, keep)


SHORT_ZERO_RUN = 16 * 1024  # zeros in a chunk without a digest that its articles must explain (_Unhashed)


class _Unhashed:
    """The reader of a row with no chunk list yet. What stands in for a chunk's hash: no run of ZERO_RUN zeros
    touches it, as AltMount answers an article it lacks, or had no time for, with zeros. A chunk with such a run goes
    the way of a wrong hash: its articles are read (read_articles), and their CRC32 tells real zeros from a lost
    article. Other wrong bytes from AltMount cannot be told from right ones here: the next offload's compare with
    the upload finds them."""

    def __init__(self, inner, row):
        self.inner, self.remote, self.size = inner, row["remote_path"], row["size"]

    def read_range(self, remote, off, n):
        from .substitute import ZERO_RUN, has_zero_run  # lazy: substitute imports ops
        b = self.inner.read_range(remote, off, n)
        if remote != self.remote or len(b) != n:  # another copy's bytes were never compared with this release
            return b
        lo = max(0, off - ZERO_RUN + 1) if b[:1] == b"\0" else off  # the chunk's edge may cut an article
        hi = min(self.size, off + n + ZERO_RUN - 1) if b[-1:] == b"\0" else off + n
        ends = [self.inner.read_range(remote, x, y - x) if x < y else b"" for x, y in ((lo, off), (off + n, hi))]
        if has_zero_run(ends[0] + b + ends[1]):
            return b
        # fewer zeros: the last article of a RAR volume, or one the chunk's edge cuts that AltMount had in time for the
        # look past the edge. The articles settle it; when they cannot tell, the zeros are taken for the file's.
        short = has_zero_run(b, SHORT_ZERO_RUN) or not any(b[:16]) or not any(b[-16:])
        got = _from_articles(self.inner, remote, off, n) if short else None
        return Checked(b) if got is None else got

    def __getattr__(self, k):
        return getattr(self.inner, k)


def _right(data, digest) -> bool:
    """Are these the chunk's bytes? `digest` None: the chunk list is being made, only the reader can tell (_Unhashed)."""
    return isinstance(data, Checked) if digest is None else blake3.blake3(data).digest() == digest


def _learn(cfd, digests, idx, data) -> None:
    """A chunk's digest goes into the list that is being made, before the fill file lists the chunk. Only the release's
    own bytes come here: a live rebuild writes its chunks itself, so theirs stay unknown or the release's."""
    digests[idx] = blake3.blake3(data).digest()
    os.pwrite(cfd, digests[idx], 32 * idx)


class _Aborted(Exception):
    """A parallel fetch whose promote has already stopped (never seen by callers)."""


class _Sources:
    """The remote copies of one file (the upload, then its twin), first choice first. A
    copy that fails a chunk goes to the back for the rest of the promote, so the chunks
    after it start on the copy that works."""

    def __init__(self, paths, name=""):
        self.name = name  # the row, for the log
        self._paths = list(dict.fromkeys(p for p in paths if p))
        self._extra = []  # the torrent: after the Usenet copies (before them once lead_extra), never demoted or hedged to
        self._lead = False
        self._lock = threading.Lock()
        self.wrong = set()  # (path, off): this promote read the chunk wrong from that copy, re-reads and all

    def all_wrong(self, off) -> bool:
        """every Usenet copy read the chunk at off wrong already"""
        with self._lock:
            paths = list(self._paths)
        return bool(paths) and all((p, off) in self.wrong for p in paths)

    def __len__(self):
        return len(self._paths)

    def order(self, other_first=False) -> list:
        with self._lock:
            o, x, lead = list(self._paths), list(self._extra), self._lead
        o = o[1:] + o[:1] if other_first else o
        return x + o if lead else o + x

    def demote(self, path) -> bool:
        with self._lock:
            if len(self._paths) < 2 or path not in self._paths or self._paths[-1] == path:
                return False
            self._paths.remove(path)
            self._paths.append(path)
            return True

    def add(self, path) -> None:
        """A copy found mid-promote (the torrent), tried after the others."""
        with self._lock:
            if path and path not in self._paths and path not in self._extra:
                self._extra.append(path)

    def lead_extra(self) -> None:
        """The torrent is complete: read before the Usenet copies (one look, then them)."""
        with self._lock:
            self._lead = True

    def drop(self, path) -> None:
        """The torrent proved unusable: not read again."""
        with self._lock:
            if path in self._extra:
                self._extra.remove(path)


def _is_torrent(path) -> bool:
    return isinstance(path, str) and path.startswith(TORRENT_PREFIX)


def torrent_row(row) -> bool:
    """A row whose only exact copy is a torrent: its remote_path is `/torrent/<info hash>`, which no reader serves."""
    return str(row.get("remote_path") or "").startswith("/torrent/")


def _not_yet(e) -> bool:
    """The torrent copy has not got these bytes yet (torrent.NotYet; not imported: torrent.py stands alone)."""
    return bool(getattr(e, "not_yet", False))


def _fetch_chunk(reader, remote, off, n, digest, retry_s, abort=None, other_first=False, quick=None):
    """One chunk, checked against the chunk list, from the first copy in ``remote`` (a
    _Sources, or one path) that has it; ``other_first`` starts on the second copy (a
    hedge). A copy with another behind it is given TIERING_PROMOTE_SWITCH_S of retries,
    the last copy all of retry_s. The last copy's error is the one raised: a fetch error,
    ShortRead, or ChunkMismatch (its second hash mismatch). `quick`: see _fetch_from."""
    src = remote if isinstance(remote, _Sources) else _Sources([remote])
    order = src.order(other_first)
    switch = min(retry_s, _env_s("TIERING_PROMOTE_SWITCH_S", DEFAULT_SWITCH_S))
    n_real = sum(1 for p in order if not _is_torrent(p))
    err = None  # the Usenet copies' error: what is raised when the torrent has not got it yet either
    for i, path in enumerate(order):
        last = i == len(order) - 1
        if (path, off) in src.wrong:  # the other read of this chunk (a hedge) found this copy wrong: not read again
            err = ChunkMismatch(off)
            if last:
                raise err
            continue
        if not _is_torrent(path):
            budget = retry_s if i >= n_real - 1 else switch  # the last Usenet copy keeps all its time
        elif n_real:
            budget = 0.0  # after a Usenet copy: one look, so a lost chunk is decided at once
        else:  # read from the torrent alone (a chunk waiting for it): poll its pieces
            budget = min(retry_s, _env_s("TIERING_TORRENT_WAIT_S", DEFAULT_TORRENT_WAIT_S))
        try:
            return _fetch_from(reader, path, off, n, digest, budget, abort, quick=quick,
                               patient=not _is_torrent(path) and i >= n_real - 1)
        except _Aborted:
            raise
        except Exception as e:
            if isinstance(e, ChunkMismatch) and not _is_torrent(path):
                src.wrong.add((path, off))
            if not _is_torrent(path) and not isinstance(err, ChunkMismatch):
                err = e  # a mismatch (the chunk is gone) outranks a fetch error
            if last:
                if err is not None and _is_torrent(path):
                    raise err from e
                raise
            if _is_torrent(path):
                continue
            moved = src.demote(path)
            log.warning("chunk at %d of %s: %s from one copy; reading it from the twin%s", off, src.name,
                        type(e).__name__, " (first choice from now on)" if moved else "")
    raise _Aborted()  # no copy at all (not reached: a promote always has remote_path)


MISMATCH_PAUSES = (2.0, 10.0, 30.0)  # waits before the re-reads of a chunk that hashed wrong
# A chunk next to a stretch the live stitch is already rebuilding gets one re-read: the gone run
# goes on, and each neighbour that sat out the whole ladder (about 45 s) kept the stretch growing
# and its plan waiting while the viewer came closer. With nobody watching the first gone chunk still
# gets the ladder: AltMount's zero-fill of a slow fetch heals with time.
QUICK_PAUSES = (2.0,)
# While a player waits on the file every wrong chunk gets QUICK_PAUSES too, the first gone one as well
# (12-22 smoke: the ladder, the probe and the run search took the stretch after 47 s, a stall of 16 s).
# The probe and the run search keep their full time: a probe cut short hears the near picks (wrong) before
# the far ones and calls a short lost stretch a gone release, and a run cut short leaves its far end to
# chunks a begun stretch refuses.
# the wrong read of a chunk at which a rescue picks its release while someone watches (warm): the
# pick takes a minute or more (12-13 L smoke: 74 s, while tierfs held a player's read 62 s), so the
# first wrong read starts it, beside the re-read and the probe
WARM_AT = 1


def _articles_gone(db, id, row) -> bool:
    """Did a check (the nightly one, or a play-screen open's) confirm articles of this row's copy gone
    on every provider since its last complete STAT? Then a wrong chunk is that, not AltMount's
    zero-fill of a slow fetch, and a viewer is not kept waiting through the re-reads (12-13 smoke:
    79 s of them before the stretch was taken, a player's read held 70 s)."""
    try:
        ok, gone = float(row.get("last_stat_ok_ts") or 0), False
        for e in st.events(db, id):  # oldest first
            if e["kind"] in ("offloaded", "articles_back", "lost_recovered"):
                gone = False  # a new upload: new articles; or a later look found the pieces there again
            elif e["kind"] == "articles_gone" and float(e["ts"]) > ok:
                gone = True
        return gone
    except Exception:  # noqa: BLE001  # cannot tell: the ladder, as before
        return False


def _absent(e) -> bool:
    """The copy itself answered that it has no such file or bytes (a 404/410, or fewer bytes than asked: a
    range past its end), not a timeout, a reset or a 5xx. Waiting longer changes none of these."""
    t = str(e)
    return isinstance(e, ShortRead) or "status 404" in t or "status 410" in t


def _five(e) -> bool:
    """The copy's server answered, and failed: a 5xx, or a body cut short (AltMount sends its 206 before it reads
    the articles, so a read that fails there ends the body)."""
    return "status 5" in str(e) or "IncompleteRead" in str(e)


def _rest_gone(absent_at, now) -> bool:
    """Is the copy's file gone, not a chunk of it? `absent_at`: chunk -> when it first answered "no such file",
    emptied whenever a chunk reads right. One chunk, or an answer that has not held ABSENT_GONE_S, is not that."""
    return len(absent_at) >= 2 and now - min(absent_at.values()) >= ABSENT_GONE_S


def _fetch_from(reader, remote_path, off, n, digest, retry_s, abort=None,
                mismatch_pauses=None, quick=None, patient=False):
    """One chunk from one copy, checked against the chunk list. A fetch error is retried
    with backoff for up to retry_s. A hash mismatch is re-read after each of
    `mismatch_pauses` (AltMount zero-fills a segment it did not fetch in time and still
    answers 206, so a wrong read can pass); the one after the last pause raises
    ChunkMismatch. `quick()`, asked at each mismatch: True uses QUICK_PAUSES instead, and the first
    wrong read's articles (_from_articles) are asked beside the pause, not before it.

    `quick.erred(absent)`, asked at each fetch error: None when nobody waits (the budget is the budget);
    else the waiting line is kept up, and True (a second 404 in a row, and a rebuild to hand it to) ends
    the retries as a lost chunk. False on the `patient` (last) copy starts the budget over: a reader
    waits, and an outage of minutes is no reason to fail it. Not without an end when the copy's server fails
    (_five): after FIVE_XX_CAP_S of that, `quick.alive()` is asked (does the release a rebuild would read from
    answer? An outage of our link or of a provider fails that read too). True: the chunk comes straight from its
    articles, or is lost. `quick.srv` (the fill's) then holds "out" until this copy reads right again: the
    chunks after it do not sit the time out one by one."""
    if mismatch_pauses is None:
        mismatch_pauses = MISMATCH_PAUSES
    deadline, delay, bad, arts, absent_n, five_since = None, 1.0, 0, None, 0, None
    started = _mono()
    while True:
        if abort is not None and abort.is_set():
            raise _Aborted()
        if remote_path.startswith("/torrent/"):  # no reader has it: nothing to ask or wait for
            gone = ChunkMismatch(off)
            gone.absent = True
            raise gone
        try:
            data = reader.read_range(remote_path, off, n)
            if len(data) != n:
                raise ShortRead(off, n, len(data))
        except Exception as e:
            now = _mono()
            if five_since is None and _five(e):
                five_since = now  # a timeout after it does not start it over: a failing server gives both
            if deadline is None:
                deadline = now + retry_s
            erred = getattr(quick, "erred", None)
            if erred is not None and not _not_yet(e) and not (abort is not None and abort.is_set()):
                absent_n = absent_n + 1 if _absent(e) else 0
                held = erred(absent_n >= 2)
                if held:
                    gone = ChunkMismatch(off)
                    gone.absent = True
                    raise gone from e
                if held is False and patient:
                    stood = 0.0 if five_since is None else FIVE_XX_CAP_S if quick.srv else now - five_since
                    # asked before the time is up: the first ask starts the pick, which takes a minute or more
                    if stood >= FIVE_XX_CAP_S / 3 and erred(True) and quick.alive() and stood >= FIVE_XX_CAP_S:
                        quick.srv["out"] = True
                        got = _from_articles(reader, remote_path, off, n)
                        if got is not None:
                            return _from_its_articles(got, digest, off)
                        gone = ChunkMismatch(off)
                        gone.absent = True  # as good as not there: no probe of this copy tells more
                        raise gone from e
                    deadline = now + retry_s
            if now + delay > deadline or (abort is not None and abort.is_set()):
                raise
            if not _not_yet(e):  # the torrent's "not yet" is expected while it downloads
                log.warning("chunk at %d: %s: %s; retrying in %.0fs", off, type(e).__name__, e, delay)
            _sleep(delay)
            delay = min(delay * 2, RETRY_MAX_DELAY)
            continue
        if _right(data, digest):
            getattr(quick, "srv", {}).clear()
            return data
        bad += 1
        if _is_torrent(remote_path):
            raise ChunkMismatch(off)  # its pieces were checked: other bytes mean another file, no re-read helps
        q = quick is not None and quick()
        pauses = QUICK_PAUSES if q else mismatch_pauses
        if bad == 1 and q and pauses and not (_mono() - started >= retry_s > 0):
            # a player waits: its articles are asked beside the re-read, not before it (12-22 f3e s3: the
            # answer took 36 s, the six chunks out each waiting behind the one before on its provider link)
            arts = _articles_soon(reader, remote_path, off, n)
        elif bad == 1 and (got := _from_articles(reader, remote_path, off, n)) is not None:
            return _from_its_articles(got, digest, off)  # no re-read left to ask them beside: asked now
        used_up = bad > len(pauses) or _mono() - started >= retry_s > 0  # the re-reads, or this copy's time
        pause = 0.0 if used_up else pauses[bad - 1]
        if retry_s > 0:
            pause = max(0.0, min(pause, retry_s - (_mono() - started)))  # never past this copy's time
        if arts is not None:  # its answer, if back within the pause (at the last wrong read: if back already)
            t0 = _mono()
            for _ in range(int(pause * 10) + 1):  # in 0.1 s slices: a cancelled promote or a twin switch is not held
                if arts.done() or (abort is not None and abort.is_set()):
                    break
                _wait_futures([arts], timeout=min(0.1, pause))
            if arts.done():
                got, arts = arts.result(), None
                if got is not None:
                    return _from_its_articles(got, digest, off)
            if abort is not None and abort.is_set():
                raise _Aborted()
            pause = max(0.0, pause - (_mono() - t0))
        if used_up:
            if digest is None:  # zeros: only the articles can call them lost. With no answer they come back unproven
                got = arts.result() if arts is not None else _from_articles(reader, remote_path, off, n)
                return data if got is None else _from_its_articles(got, digest, off)
            raise ChunkMismatch(off)
        log.warning("chunk at %d: wrong bytes; reading it again in %.0fs", off, pause)
        if abort is not None:
            if abort.wait(pause):  # a cancelled promote or a twin switch does not sit out the pause
                raise _Aborted()
        else:
            _sleep(pause)


def _from_its_articles(got, digest, off):
    """The chunk read straight from its articles: right bytes, or ChunkMismatch (no re-read changes that)."""
    if _right(got, digest):
        log.warning("chunk at %d: not right from the copy, right from its articles", off)
        return got
    log.warning("chunk at %d: its articles hold other bytes (or none) too; no re-reads", off)
    raise ChunkMismatch(off, got)


_ARTS_OUT: set = set()  # (reader, copy) with a straight read out: another would only queue behind it
_ARTS_MU = threading.Lock()


def _articles_soon(reader, remote_path, off, n):
    """_from_articles in a thread of its own: a Future of its answer, or None when the reader has no
    read_articles or one is already out for this copy."""
    if getattr(reader, "read_articles", None) is None:
        return None
    key = (id(reader), remote_path)  # the thread holds the reader: its id is not reused while out
    with _ARTS_MU:
        if key in _ARTS_OUT:
            return None
        _ARTS_OUT.add(key)
    fut = Future()

    def run():
        try:
            fut.set_result(_from_articles(reader, remote_path, off, n))
        finally:
            with _ARTS_MU:
                _ARTS_OUT.discard(key)
    try:
        threading.Thread(target=run, name="promote-articles", daemon=True).start()
    except (RuntimeError, MemoryError):  # no thread to be had: no straight read now, and this copy is not left blocked
        with _ARTS_MU:
            _ARTS_OUT.discard(key)
        return None
    return fut


def _from_articles(reader, remote_path, off, n):
    """The chunk read straight from the providers (`reader.read_articles`, usenet_read: CRC-checked, an
    article no provider has as zeros, like AltMount), or None when that cannot be told (no such reader,
    a packed upload, a provider down). It settles a wrong read at once: AltMount's zero-fill of a slow
    fetch, or articles gone, without re-reads after pauses (12-14 smokes: about 45 s, a player waiting)."""
    fn = getattr(reader, "read_articles", None)
    if fn is None:
        return None
    try:
        b = fn(remote_path, off, n)
    except Exception:  # noqa: BLE001  # cannot tell: the re-reads, as before
        return None
    return b if b is not None and len(b) == n else None


def _beside(idx, owned, suspect) -> bool:
    """Chunk idx is next to a rebuild's chunk (owned), or to a run of chunks being re-read after a wrong
    read (suspect) that is. 12-13 LT smoke: chunks of one gone run, read at once, each sat out its
    ladder until the one before it was taken, so the run was found at one chunk per 7-15 s."""
    for step in (-1, 1):
        k = idx + step
        while k in suspect and k not in owned:
            k += step
        if k in owned:
            return True
    return False


def _gone(right, wrong) -> bool:
    """The release is gone, not one chunk of it: at least 3 of the probed chunks read wrong, and two
    in three of those that could be read at all."""
    return wrong >= 3 and 3 * wrong >= 2 * (right + wrong)


def _probe_picks(idx, n_chunks, skip) -> list:
    """Up to PROBE_CHUNKS chunks after idx to probe: the next, the one after, the fourth, then five
    spread evenly to the last chunk. Each is the first chunk at or after its place that is not in
    `skip` (local, a rebuild's, or being fetched) and not picked yet."""
    last = n_chunks - 1
    places = [idx + 1, idx + 2, idx + 4]
    if last > idx + 4:
        places += [idx + 4 + (last - idx - 4) * i // 5 for i in range(1, 6)]
    picks: list = []
    for k in places:
        while k <= last and (k in skip or k in picks):
            k += 1
        if k <= last:
            picks.append(k)
    return picks[:PROBE_CHUNKS]


_READS = threading.BoundedSemaphore(4 * PROBE_FETCHES)  # provider reads of all searches and probes together
_READ_SLOT_S = 2.0  # no slot by then (hung reads hold theirs): read anyway, a probe must not stay unknown for them


def _probe_chunk(reader, paths, off, n, digest) -> str:
    held = _READS.acquire(timeout=_READ_SLOT_S)
    try:
        return _probe_chunk_read(reader, paths, off, n, digest)
    finally:
        if held:
            _READS.release()


def _probe_chunk_read(reader, paths, off, n, digest) -> str:
    """One read of a chunk from each copy until one has it, checked against the chunk list and
    never read again: "right", "wrong" (a copy answered with other bytes and none with the right
    ones) or "unknown" (every read failed or came short)."""
    wrong = False
    for path in paths:
        try:
            data = reader.read_range(path, off, n)
        except Exception:
            continue
        if len(data) != n:
            continue
        if _right(data, digest):
            return "right"
        wrong = True
    return "wrong" if wrong else "unknown"


def _probe_gone(reader, paths, picks, start, end, chunk_size, digests, tick=None, seen=None) -> bool:
    """Is the whole release gone? Asked when a chunk no copy has is about to go to the live stitch:
    a gone release is rebuilt as one stretch from here on, where finding its chunks one by one
    (each after its re-reads) would never let the rebuild start. `picks` (_probe_picks) are read
    once each, PROBE_FETCHES at a time; `tick()` is called while reads are out (the fill's wait
    lines). Fewer than 3 chunks to probe say nothing. `seen` (a dict) gets each pick's verdict."""
    if len(picks) < 3:
        return False
    pool = ThreadPoolExecutor(max_workers=PROBE_FETCHES, thread_name_prefix="promote-probe")
    try:
        futs = [pool.submit(_probe_chunk, reader, paths, start + k * chunk_size,
                            min(chunk_size, end - (start + k * chunk_size)), digests[k]) for k in picks]
        out, until = set(futs), _mono() + PROBE_S
        stretched = False  # PROBE_S out and nothing told: reads queued behind the fill's own get PROBE_BLIND_X x as long

        def told():
            return any(f.done() and f.exception() is None and f.result() != "unknown" for f in futs)
        while out:
            if _mono() >= until:
                if stretched or told():
                    break
                stretched, until = True, until + PROBE_S * (PROBE_BLIND_X - 1)
            _done, out = _wait_futures(out, timeout=min(1.0, max(0.0, until - _mono())))
            if out and tick is not None:
                tick()
        got = [f.result() if f.done() else "unknown" for f in futs]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if seen is not None:
        seen.update(zip(picks, got))
    right, wrong = got.count("right"), got.count("wrong")
    gone = _gone(right, wrong)
    if not right and not wrong:
        gone = None  # nothing could be told: not "still there" (the caller asks again at the next one)
    log.warning("probe of %d chunks after a gone one: %d right, %d wrong, %d unknown: %s", len(got), right,
                wrong, len(got) - right - wrong, "the release is gone" if gone else "nothing could be told" if gone is None
                else "the release is still there")
    return gone


def _search(reader, paths, idx, n_chunks, skip, start, end, chunk_size, digests, seen, busy=(), abort=None, tick=None,
            lower=None) -> tuple:
    """(gone, run) of a gone chunk idx: _probe_gone and _dead_run read at the same time, not one after
    the other. The probe's verdict comes from its own picks only (a run read never feeds its counts);
    each keeps its own verdicts, merged into `seen` after. `busy`: chunks being fetched, left out of the
    probe's picks but not a run's end. A gone release has no run (as in the sequential path). `tick`
    (the fill's wait lines) is called in the calling thread only: the run read's thread keeps the abort check."""
    run_seen, probe_seen = ChainMap({}, seen), {}  # the run also sees what the fill reads wrong meanwhile

    stop = threading.Event()  # set once the probe says gone: the run's result is thrown away then

    def check():
        if stop.is_set() or (abort is not None and abort.is_set()):
            raise InterruptedError("the promote ended")  # stops both reads between rounds

    def tick_here():
        check()
        if tick is not None:
            tick()
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="promote-search")
    try:
        fut = pool.submit(_dead_run, reader, paths, idx, n_chunks, skip, start, end, chunk_size, digests, run_seen,
                          check, lower)
        gone = _probe_gone(reader, paths, _probe_picks(idx, n_chunks, skip | set(busy)), start, end, chunk_size,
                           digests, tick_here, probe_seen)
        if gone:
            stop.set()  # a gone release does not wait for its run search
            seen.update(probe_seen)
            return gone, set()
        while not fut.done():
            _wait_futures([fut], timeout=0.2)
            tick_here()
        run = fut.result()
    finally:
        stop.set()
        pool.shutdown(wait=False, cancel_futures=True)
    seen.update(run_seen.maps[0])
    seen.update(probe_seen)
    for d in (1, -1):  # read wrong next to the run by the probe or the fill: taken with it, not searched for again
        c = idx + d
        while c in run or (seen.get(c) == "wrong" and c not in skip):
            run.add(c)
            c += d
    return gone, run


def _run_steps(lo, hi, n=PROBE_FETCHES, cap=None) -> list:
    """the next distances from the gone chunk to read on one side, lo the farthest known wrong and hi
    the nearest known not (None: no end found yet): the ladder 1, 2, 4 ... (n of them) at first, then
    up to n spread between lo and hi (cap + 1 while no end is found, cap always read)"""
    cap = RUN_MAX if cap is None else cap
    if hi is None and not lo:
        return sorted({min(cap, 2 ** i) for i in range(n)})
    top = cap + 1 if hi is None else hi
    m = min(n - (hi is None), top - lo - 1)
    return sorted({lo + (top - lo) * j // (m + 1) for j in range(1, m + 1)} | ({cap} if hi is None else set()))


def _dead_run(reader, paths, idx, n_chunks, skip, start, end, chunk_size, digests, seen, tick=None, lower=None) -> set:
    """The chunks next to gone chunk idx, each way, that read wrong from every copy too, so a lost
    stretch of a release that is still there is taken in one go. Taken chunk by chunk, each wanted
    the chunk after it (the rebuild's look-ahead), lost as well (12-21 f3: 27 chunks found over 70 s
    while a player's read waited 142 s). Doubling distances find each end, then spread reads close
    in on it, the pool's slots shared by the sides still open. A chunk in `skip` (local, a rebuild's), out of range,
    right or unknown ends a run; unread chunks between two wrong reads count as wrong (so at thousands of chunks
    the reads are sparse and a right island in an unread gap is rebuilt too; no test compares this with the
    old fill-driven widening's final A and B). `seen`: verdicts
    read already (the probe's), and the new ones go in. RUN_S caps it: what is known by then is taken, unless
    the last round finished and still moved an end: then a round in flight may take up to PROBE_S * PROBE_BLIND_X
    (a second search for the rest read the same ladder again and took 20 s more). `lower(c)` is told once, as
    soon as the lower side is closed by a chunk that read right: c is the lowest chunk of the run, so the
    stretch's start is known before its end is (the rescue's early donor fit)."""
    def verdict(c):
        return "end" if not 0 <= c < n_chunks or c in skip else seen.get(c)

    ends, lim = {}, {}
    for d in (1, -1):
        k = 1
        while verdict(idx + d * k) in (None, "wrong"):  # the file's edge is an "end": it always stops
            k += 1
        ends[d], lim[d] = [0, 1 if k == 1 else None], k  # [farthest wrong, nearest not], in chunks from idx; lim: a known end
    cap = {1: RUN_MAX, -1: RUN_MAX}  # how far each side is looked for now: doubled while its last read is wrong
    told = False

    def tell_lower():
        nonlocal told
        e = ends[-1]
        if lower is not None and not told and e[1] is not None and e[1] - e[0] == 1 and seen.get(idx - e[1]) == "right":
            told = True  # not on an unknown or local neighbour: the start may lie further down
            try:
                lower(idx - e[0])
            except Exception as err:  # noqa: BLE001  # a hint: the search goes on without it
                log.debug("run search: lower side not passed on: %s", type(err).__name__)
    tell_lower()
    pool = ThreadPoolExecutor(max_workers=4 * PROBE_FETCHES, thread_name_prefix="promote-run")
    until = _mono() + RUN_S
    hard, grew = _mono() + PROBE_S * PROBE_BLIND_X, False
    try:
        while _mono() < (limit := hard if grew else until):
            if tick is not None:
                tick()  # rounds under 1 s never reach the one below
            for d, e in ends.items():
                # once per pass is enough: a side's farthest wrong read is at most its old cap. No upper
                # bound: reads past n_chunks come back "end" without being read
                if e[1] is None and e[0] >= cap[d]:
                    cap[d] *= 2
            open_ = [d for d, e in ends.items() if e[0] < cap[d] and (e[1] is None or e[1] - e[0] > 1)]
            if not open_:
                break
            # a closed side hands its slots to the open one: fewer rounds, same pool
            steps = {d: sorted({min(k, lim[d]) for k in _run_steps(*ends[d], 4 * PROBE_FETCHES // len(open_), cap[d])})
                     for d in open_}
            far = sum(e[0] for e in ends.values())
            ask = {idx + d * k for d, ks in steps.items() for k in ks if verdict(idx + d * k) is None}
            futs = {pool.submit(_probe_chunk, reader, paths, start + c * chunk_size,
                                min(chunk_size, end - (start + c * chunk_size)), digests[c]): c for c in ask}
            out = set(futs)
            if grew:  # a hung read holds the hand-over 5 s past the last answer, whatever the round's width
                limit = min(hard, max(until, _mono() + 5.0))
            while out and _mono() < limit:
                _done, out = _wait_futures(out, timeout=min(1.0, max(0.0, limit - _mono())))
                out = {f for f in out if seen.get(futs[f]) is None}  # the fill's own read told it (_search)
                if grew and _done:
                    limit = min(hard, max(until, _mono() + 5.0))
                if out and tick is not None:
                    tick()
            for f, c in futs.items():
                if f.done():
                    v = f.result() if f.exception() is None else "unknown"
                    if v != "unknown" or seen.get(c) is None:
                        seen[c] = v
            for d, ks in steps.items():
                e, near = ends[d], None  # near: the first unknown chunk after the last wrong one
                for k in ks:
                    v = verdict(idx + d * k)
                    if v == "wrong":
                        e[0], near = max(e[0], k), None  # a proven wrong one further out: unknown ones before it do not end the side
                    elif v is None or v == "unknown":
                        if v and near is None:  # still out (None): nothing is told, the side stays open
                            near = k
                    else:
                        near = near or k
                        break
                if near:
                    e[1] = near
            grew = not out and sum(e[0] for e in ends.values()) > far
            tell_lower()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    run = {c for d, (lo, _hi) in ends.items() for j in range(1, lo + 1) if seen.get(c := idx + d * j) != "unknown"}
    if run:
        log.warning("chunks %d to %d around a gone one read wrong from every copy: rebuilt with it",
                    idx - ends[-1][0], idx + ends[1][0])
    return run


def recheck_chunk_verdict(row, reader, offset, manifest_dir, pauses=(0.0,)) -> str:
    """"right" when the chunk of the middle that holds `offset` reads right from the exact
    copy now: one read after each pause, checked against the chunk list. A bad_chunk from
    tierfs can be a passing fault (AltMount serves wrong bytes for a while, then right
    again), so the caller asks this before it gives the copy up. "wrong" when a read
    came back with other bytes than the chunk list holds and none came right. "unknown" when
    nothing can be told: no usable offset, manifest or chunk list, or every read failed
    (an I/O error, a timeout, a short read)."""
    try:
        off = int(offset)
        id, end = row["id"], row["size"] - row["tail_len"]
        with open(manifest_path(manifest_dir, id)) as f:
            man = json.load(f)
        start = int(man.get("head_len") or row["head_len"])  # the list's own start: `row` may have been read before a shorten
        with open(chunks_path(manifest_dir, id), "rb") as f:
            blob = f.read()
        chunk_size = int(man.get("chunk_size") or 0)
        if (chunk_size <= 0 or not start <= off < end
                or blake3.blake3(blob).hexdigest() != man.get("chunks_b3")):
            return "unknown"
    except (OSError, ValueError, TypeError, KeyError):
        return "unknown"
    idx = (off - start) // chunk_size
    if (idx + 1) * 32 > len(blob):
        return "unknown"
    cstart = start + idx * chunk_size
    n = min(chunk_size, end - cstart)
    wrong = False
    for pause in pauses:
        if pause:
            _sleep(pause)
        try:
            _fetch_from(reader, row["remote_path"], cstart, n, blob[idx * 32:idx * 32 + 32], 0.0,
                        mismatch_pauses=())
            return "right"
        except ChunkMismatch:
            wrong = True
        except Exception:  # a read error, a timeout or a short read says nothing about the bytes
            continue
    return "wrong" if wrong else "unknown"


def recheck_chunk(row, reader, offset, manifest_dir, pauses=(0.0,)) -> bool:
    """True only when the chunk reads right now (`recheck_chunk_verdict`); False for wrong and unknown."""
    return recheck_chunk_verdict(row, reader, offset, manifest_dir, pauses) == "right"


def _list_seam_chunks(stub, write, row, start, end, chunk_size, digests, done) -> None:
    """Chunks wholly inside a local seam (outside punch_range) were never punched: the stub's bytes
    are the chunk. Listed from the stub, not fetched, so a copy that lost them cannot fail the file
    (no rebuild can take a chunk with no punched bytes). Bytes that differ (a stretch's patch) are
    fetched as before. A chunk without a digest (a row that was never hashed) gets the stub's, while
    both seams are what was written there."""
    lo, hi = punch_range(row)
    whole = None
    with open(stub, "rb") as f:
        for k in range(len(digests)):
            off = start + k * chunk_size
            n = min(chunk_size, end - off)
            if k in done or lo < off + n and off < hi:
                continue
            f.seek(off)
            got = blake3.blake3(f.read(n)).digest()
            if digests[k] is None and whole is None:
                whole = row.get("seams_b3") == seams_b3(stub, row["size"], start, row["tail_len"], lo, hi)
            if got == digests[k] or digests[k] is None and whole:
                write(f"{off}\n".encode())
                done.add(k)
                digests[k] = got


def _list_seams_early(stub, fpath, row, start, end, chunk_size, digests):
    """List seam chunks before the head/tail check so a player read of one is served from the stub
    at once. Best effort: _fill_middle lists again and reports real errors."""
    ffd = None
    t0 = time.monotonic()

    def write(b):  # the file appears with the first listed chunk: an empty one would slow failing reads
        nonlocal ffd
        if ffd is None:
            ffd = os.open(fpath, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        os.write(ffd, b)
    try:
        done = _read_fill(fpath, start, chunk_size, len(digests))
        n0 = len(done)
        _list_seam_chunks(stub, write, row, start, end, chunk_size, digests, done)
        if len(done) > n0:
            log.info("promote of %s: %d seam chunks listed early in %.1f s", row["id"][:8], len(done) - n0,
                     time.monotonic() - t0)
    except OSError as e:
        log.warning("promote of %s: early seam listing skipped: %s", row["id"][:8], type(e).__name__)
    finally:
        if ffd is not None:
            os.close(ffd)


def _fill_middle(reader, row, stub, lib, chunk_size, digests, fpath, want, retry_s,
                 urgent=None, pause=None, rescue=None, gone_known=False, torrent=None, repair=None,
                 stop=None, learn=None):
    """`stop()` true: the fill ends at the top of its loop (Stopping); what is written is listed.

    `learn` (a path): the row has no chunk list; it is made there, a digest per chunk written (zeros: not known).
    Gives the chunks whose zeros nobody could settle: written and listed as the remote sent them, with no digest.

    `repair` (repair.Hook): a chunk no copy has, with no rebuild owning it, is parked in `repair.bad`
    and counts as done: the fill goes on, and the promote repairs the parked chunks after it.

    `rescue(row, stub, fpath, chunk_size, n_chunks, want)`, when given, makes the live stitch
    (livestitch.Rescue) that rebuilds a stretch whose chunks no copy can give, while someone
    watches. Its chunks are not fetched; the fill ends when it has written them. `gone_known`: a
    check confirmed articles of this copy gone (_articles_gone): a wrong chunk gets one re-read,
    not the ladder, and the release to rebuild from is picked at once.

    `torrent` (torrent.Hook): at the first chunk no copy has, `torrent.start(have, stub)` begins the download
    of the byte-identical torrent (in the background; `have` is what this file holds, so it is never
    downloaded) and its path joins the copies, last. A chunk no copy has then waits for the torrent
    (tor_wait, re-read from it alone) while the torrent will bring it before the viewer reaches it
    (`torrent.eta`), or nobody watches; otherwise it goes to the live stitch as before."""
    start, end = row["head_len"], row["size"] - row["tail_len"]
    n_chunks = len(digests)
    done = _read_fill(fpath, start, chunk_size, n_chunks)
    _drop_failed_lines(fpath)
    fd = ffd = cfd = pool = resc = sx = syx = None
    undecided: set = set()
    t0 = _mono()
    marks: dict = {}  # "submit", "wrong": when the first fetch went out and the first read came back wrong
    abort = threading.Event()
    busy: dict = {}  # future -> chunk index, fetched by the pool, written here
    try:
        fd = os.open(stub, os.O_WRONLY)
        ffd = os.open(fpath, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        fs = os.fstat(fd)
        if not stat_mod.S_ISREG(fs.st_mode) or fs.st_nlink != 1:
            raise OpsError("stub is not a single-link regular file; refusing to write into it")
        try:
            ls = os.lstat(lib)
        except FileNotFoundError:
            ls = None
        if ls is not None and _same_inode(fs, ls):
            raise OpsError("stub is the same inode as L; refusing to write into the library file")
        if learn:
            cfd = os.open(learn, os.O_RDWR | os.O_CREAT, 0o600)
            os.ftruncate(cfd, 32 * n_chunks)
            known = os.pread(cfd, 32 * n_chunks, 0)
            # a listed chunk without a digest is a rebuilt one, which the rescue names again, or an undecided one:
            # that, or a rebuilt one whose record is gone, is fetched like any other
            done = {k for k in done if any(known[32 * k:32 * k + 32])}
            digests[:] = [known[32 * k:32 * k + 32] if k in done else None for k in range(n_chunks)]
        filled = set(done)
        _list_seam_chunks(stub, lambda b: os.write(ffd, b), row, start, end, chunk_size, digests, done)
        for k in done - filled if learn else ():
            os.pwrite(cfd, digests[k], 32 * k)
        t_prog, n_prog = _mono(), len(done)  # after the listing: seam chunks are not throughput
        src = _Sources([row["remote_path"], *(r for r, _ in st.twins(row) if r)], row["id"][:8])
        hedge_s = _env_s("TIERING_PROMOTE_HEDGE_S", DEFAULT_HEDGE_S) if len(src) > 1 else 0.0
        wide = _stream_fetches()
        need_w = max(wide, _need_fetches()) if rescue is not None else wide  # a pool cannot grow later
        tor_w = max(1, wide // 2) if torrent is not None else 0  # its own workers: the others may all hang on a silent provider
        pool = ThreadPoolExecutor(max_workers=(need_w * 2 if hedge_s else need_w) + (tor_w and tor_w + 1),  # 1: tor_beside(k0)
                                  thread_name_prefix="promote-fetch")
        started: dict = {}  # future -> when it was sent
        hedged: set = set()  # chunks also asked of the twin
        cursor, last_want, first = 0, None, True
        place = None  # the chunk a viewer jumped to, until it is listed
        if rescue is not None:
            resc = rescue(row, stub, fpath, chunk_size, n_chunks, want)
            if urgent is not None and urgent() and getattr(resc, "prewarm", None) is not None:
                resc.prewarm()  # the GPU check runs while the fill looks for gone chunks, not after take()
            if gone_known and urgent is not None and urgent() and getattr(resc, "warm", None) is not None:
                resc.warm()  # the pick (a minute or more) runs while the fill reaches the gone stretch
            sx = ThreadPoolExecutor(max_workers=1, thread_name_prefix="promote-search")
            syx = ThreadPoolExecutor(max_workers=1, thread_name_prefix="promote-sync")

        def gave_up(err, final=False):
            """The rebuild gave up. While the torrent copy is counted on, it brings the stretch (resc is
            None after); otherwise the file fails as without a rebuild."""
            nonlocal resc, ffd, owned
            settle()  # the fill file is rewritten below: every chunk in done is durable first
            if not final and torrent is not None and not tor_wrong:
                tor_start(start)
                if tor_usable():
                    bad = resc.finished() | resc.owned()
                    if not resc.abandon():  # nothing rebuilt: what a stretch took is the original, still to list
                        unlisted.update((bad & done) - parked)
                    else:  # rebuilt bytes were in the stub: their lines go
                        done.difference_update(bad)
                        unlisted.difference_update(bad)
                        _write_atomic(fpath, "".join(
                            f"{start + k * chunk_size}\n" for k in sorted(done - unlisted - parked)).encode())
                        os.close(ffd)
                        ffd = os.open(fpath, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
                    resc, owned = None, set()
                    for k in sorted(unlisted):  # no stretch keeps them back now
                        os.write(ffd, f"{start + k * chunk_size}\n".encode())
                    unlisted.clear()
                    tor_wait.update(bad - done)  # no Usenet copy had them
                    log.warning("the rebuild gave up (%s: %s); the torrent copy brings its %d chunks",
                                type(err).__name__, err, len(bad - done))
                    return
            dead = resc.dead_offsets()
            bad = resc.finished() | resc.owned()
            if resc.abandon():  # rebuilt bytes may be in the stub: the chunks of its stretches are not listed
                # every other chunk was fetched and checked: what was fetched is kept for the next promote
                keep = "".join(f"{start + k * chunk_size}\n" for k in sorted(done - parked - bad))
                _write_atomic(fpath, f"{keep}failed {dead[0] if dead else start}\n".encode())
            else:
                for o in dead:
                    os.write(ffd, f"failed {o}\n".encode())
            raise ChunkMismatch(dead[0] if dead else start) from err
        owned: set = set()
        parked: set = set()  # in done, but unwritten: the repair writes them (not local for a torrent or a rescue)
        unlisted: set = set()  # verified and written, not in the fill file yet (a rescue is watching)
        # While a rescue exists, a chunk is synced in groups, not one by one: the rescue reads the page cache
        # at once (seen), the fill file lists a chunk only after the sync that covers it (flush)
        dirty: set = set()  # written, in no sync yet
        flight: list = []  # [(future, chunks)]: the one fdatasync under way
        last_wait = 0.0
        gone = torrent_row(row)  # the release is gone (_probe_gone said so once): a stretch for all the rest
        absent_at: dict = {}  # chunk -> when the copy first said "no such file" for it, since a chunk last read right (_rest_gone)
        srv: dict = {}  # "out": the copy's server failed for FIVE_XX_CAP_S on a chunk, and gave none right since (_fetch_from)
        probe_after = 0.0  # no probe before this (_mono()): the last one found the release there
        seen = {}  # chunk index: what a probe or run search read of it ("right", "wrong", "unknown")
        # chunk -> when a read of it last came back with wrong bytes: its re-reads are under way. Players
        # are kept waiting meanwhile (wait lines): after TIERFS_FILL_STALL_S of no listing they read
        # the remote instead, and a stretch gone from Usenet then reaches them as zeros, or a test's
        # original bytes next to rebuilt ones (smoke LD: a download that matched neither).
        suspect: dict = {}
        wrong_n: dict = {}  # chunk -> its wrong reads so far
        tor_on = False  # torrent.start() was asked
        tor_wrong = False  # a read from the torrent alone failed: it is not asked again
        tor_wait: set = set()  # chunks no Usenet copy has, waiting for the torrent
        tor_t0 = 0.0  # when torrent.start() was asked
        tor_told: set = set()  # chunks whose hand-over to the rebuild was logged
        tor_lead = False  # the torrent is complete: read before the Usenet copies
        late: dict = {}  # future -> chunk: torrent reads beside Usenet reads that are out (never in busy)
        tor_reads: set = set()  # the futures in busy that read the torrent; another one of a tor_wait chunk is an older Usenet read
        tor_right = False  # a chunk read from the torrent checked right in this fill
        right_at = _mono()  # when a Usenet read last came back right
        search: dict = {}  # the extent search started at a first wrong read: idx, fut (one at a time)
        slock = threading.Lock()
        bps = row["size"] * 1000.0 / float(row.get("play_ms") or 7_200_000)  # bytes per second of play

        def tor_start(off, why="is gone from every copy") -> None:
            nonlocal tor_on, tor_t0, tor_wrong
            if tor_on:
                return
            tor_on, tor_t0 = True, _mono()
            mine = done - parked - (resc.finished() | resc.owned()) if resc is not None else done - parked  # rebuilt bytes are not the original
            have = [(0, start), (end, row["size"])] + [
                (start + k * chunk_size, min(end, start + (k + 1) * chunk_size)) for k in sorted(mine)]
            try:
                torrent.start(have, stub)
            except Exception as e:  # noqa: BLE001  # the live stitch, as without a torrent
                log.warning("torrent did not start: %s: %s", type(e).__name__, e)
                tor_wrong = True
                return
            src.add(torrent.path)
            log.warning("chunk at %d %s; the torrent copy starts", off, why)

        def tor_usable() -> bool:
            return torrent is not None and tor_on and not tor_wrong and torrent.alive()

        def tor_can_wait(idx, off, n) -> bool:
            tor_start(off)
            if not tor_usable() or (resc is not None and idx in resc.owned()):
                return False
            if resc is not None and hot and torrent_row(row) and getattr(resc, "warm", None) is not None:
                resc.warm()  # returns at once: the pick takes a minute, the rebuild needs it at the hand-over
            if resc is None or not hot or last_want is None:
                return True  # nobody watches, or no rebuild to hand it to: the torrent is the copy left
            eta = torrent.eta(off, n)
            starting = getattr(torrent, "starting", None)
            if eta is None and starting is not None and starting() and _mono() - tor_t0 < TORRENT_START_GRACE_S:
                warm = getattr(resc, "warm", None)
                if warm is not None:
                    warm()  # returns at once: the pick runs in case the torrent cannot bring it
                return True
            viewer = getattr(torrent, "viewer", None)
            pos = viewer() if viewer is not None else None
            if pos is not None:
                # the picture's position: a stream copy reads minutes ahead of it, so the read position
                # says nothing of how long the viewer has. shortcut: play time from the mean bitrate,
                # off by the file's bitrate swings; read the index if that bites.
                left = off / bps - pos - TORRENT_VIEWER_LAG_S
            else:
                left = (off - last_want) / bps + TORRENT_SLACK_S  # seconds before the reader reaches it
            if torrent_row(row):
                left -= livestitch.LIVE_LEAD_S  # the rebuild needs its lead, and it is the only other copy
            if (TORRENT_UNKNOWN_ETA_S if eta is None else eta) <= left:
                return True
            if idx not in tor_told:
                tor_told.add(idx)
                log.warning("chunk at %d: the torrent brings it in %s s, the viewer is %.0f s from it (%s); "
                            "the rebuild takes it", off, "?" if eta is None else f"{eta:.0f}", left,
                            "picture" if pos is not None else "read position")
            return False

        told: set = set()  # chunks whose failing reads an outage alert covered (erred)

        def quick(idx):  # asked at each wrong read of chunk idx
            asked = _mono()  # not its first error: a read that hangs fails only at the client's own time limit

            def ask():
                r = resc  # bound once: the fill sets it to None when the rebuild gives up, while this runs on a fetch thread
                suspect[idx] = _mono()
                if seen.get(idx) != "right" and len([p for p in src.order() if not _is_torrent(p)]) == 1:
                    seen[idx] = "wrong"  # read once from every copy, as a search's own read: it need not be read for that again
                wrong_n[idx] = wrong_n.get(idx, 0) + 1
                now = _mono()
                if marks.setdefault("wrong", now) == now:
                    log.info("promote: first wrong read %.1f s after the fill began", now - t0)
                hot_now = urgent is not None and urgent()
                if (wrong_n[idx] == WARM_AT and not gone_known and r is not None and urgent is not None
                        and hot_now):
                    warm = getattr(r, "warm", None)
                    if warm is not None:
                        warm()  # returns at once: the pick runs in the rescue's thread
                if (wrong_n[idx] == WARM_AT and hot_now and r is not None and sx is not None and not gone
                        and _mono() >= probe_after and idx not in r.owned()):
                    start_search(idx, r)  # probe and run read now, while this chunk's re-read is out
                # a player waits, or beside a stretch being rebuilt, or a run of wrong reads that is: one re-read, not the ladder
                return gone_known or hot_now or (r is not None and r.active() and (
                    idx in r.needed()  # a chunk the stretch waits for: it joins the stretch after one re-read
                    or _beside(idx, r.owned(), suspect)))

            def erred(absent):  # a read of chunk idx failed without a wrong answer (_fetch_from)
                if urgent is None or not urgent() or (absent and resc is None) or (torrent is not None and idx in done):
                    return None
                now = suspect[idx] = _mono()  # the fill's wait lines go on while it is retried
                if not absent and now - asked >= OUTAGE_ALERT_S:  # absent: the rebuild takes it at once
                    with slock:  # one alert an outage: none while a read already told of is still out
                        new = not told & set(busy.values())
                        told.add(idx)
                    if new:
                        why = (f"no copy has answered the read at {start + idx * chunk_size} for "
                               f"{now - asked:.0f} s and a viewer waits: it is asked again until one does")
                        log.warning("promote: %s", why)
                        tell = getattr(resc, "held", None)  # the rebuild's alert: the fill has no other way out
                        if tell is not None:  # in a thread: an alert never holds up the read
                            threading.Thread(target=tell, args=(why,), name="promote-outage-told", daemon=True).start()
                return absent

            def alive():  # _fetch_from's 5xx cap: this copy's server alone, or an outage?
                answers = getattr(resc, "answers", None)
                return answers is not None and answers()
            ask.erred, ask.alive, ask.srv = erred, alive, srv
            return ask
        listable = getattr(resc, "listable", None)
        lower = getattr(resc, "fit_ahead", None)
        holding = getattr(resc, "holding", None)

        def wait_line():  # players keep waiting while a chunk is re-read, probed or a stretch rebuilt
            nonlocal last_wait
            if _mono() - last_wait >= STITCH_WAIT_LINE_S:
                os.write(ffd, b"wait\n")
                last_wait = _mono()

        def start_search(idx, r):
            with slock:
                if search:
                    return
                skip = set(done) | r.owned()
                search.update(idx=idx, t=_mono(), fut=sx.submit(
                    _search, reader, [p for p in src.order() if not _is_torrent(p)], idx, n_chunks, skip, start,
                    end, chunk_size, digests, seen, set(busy.values()), abort, None, lower))

        def take_search(idx):
            """(gone, run) of the search for chunk idx (or a gone release's, or whose run holds it), waited for; else None"""
            nonlocal probe_after
            if not search:
                return None
            fut, until = search["fut"], _mono() + PROBE_S * PROBE_BLIND_X + RUN_S
            if not fut.done() and search["idx"] != idx:
                log.info("chunk at %d waits for the search of the chunk at %d", start + idx * chunk_size,
                         start + search["idx"] * chunk_size)
            while not fut.done() and _mono() < until:
                _wait_futures([fut], timeout=min(1.0, max(0.1, until - _mono())))
                wait_line()
                if resc is not None:  # the rescue's early fit starts when the chunks before its A are here
                    sync_poll()
                    resc.seen(done - parked, done - parked - unsynced() - unlisted)  # not listed: a stop could lose it under a patch
            if not fut.done():
                return None
            if fut.exception() is not None:
                log.warning("promote search failed: %r", fut.exception())
                with slock:
                    search.clear()  # else no search starts again for this chunk
                return None
            gone_, run_ = fut.result()
            if not gone_ and search["idx"] != idx and idx not in run_:
                if gone_ is False:  # the search probed as it started: this chunk only reads its own run
                    probe_after = max(probe_after, search["t"] + PROBE_AGAIN_S)
                return None
            other = search["idx"]
            with slock:
                search.clear()
            return gone_, run_ | {other} if other != idx else run_

        def sync():
            os.fdatasync(fd)
            if learn:  # a listed chunk has its digest: one lost in a power cut is fetched again, over a rebuild's patch
                os.fdatasync(cfd)

        def sync_poll(wait=False):
            """Ends the sync that is done (or, with `wait`, the one under way) and starts one for `dirty`."""
            if flight and (wait or flight[0][0].done()):
                fut, _ = flight.pop()
                t_w = _mono()
                try:
                    fut.result()
                except OSError as e:  # nothing it covered is listed: this raises before the next flush
                    raise LocalWriteError(e) from e
                finally:
                    resc.sync_wait_s = getattr(resc, "sync_wait_s", 0.0) + _mono() - t_w  # the loop's seconds blocked on a sync (logged at "stretch ready")
            if not flight and dirty:
                flight.append((syx.submit(sync), set(dirty)))
                dirty.clear()

        def unsynced() -> set:
            return dirty | (flight[0][1] if flight else set())

        def settle():
            while flight or dirty:
                sync_poll(wait=True)

        def flush():
            # A chunk goes into the fill file once the chunks through the next video cue are verified:
            # a stretch that starts at a cue inside it takes it first, so no reader has its bytes
            # of a stretch that is rebuilt later. The rebuild lists the chunks it owns.
            held = unsynced()
            for k in sorted(unlisted):
                if k in owned:
                    unlisted.discard(k)
                elif k not in held and (listable is None or listable(k, done)):
                    try:
                        os.write(ffd, f"{start + k * chunk_size}\n".encode())
                    except OSError as e:
                        raise LocalWriteError(e) from e
                    unlisted.discard(k)
        while len(done) < n_chunks or (resc is not None and (resc.pending() or resc.error() is not None)):
            if stop is not None and stop():  # between chunks: what was written is synced and listed first
                if resc is not None:
                    owned = resc.owned()
                    settle()
                    flush()
                raise Stopping()
            needed: list = []
            if resc is not None and (err := resc.error()) is not None:
                gave_up(err)  # raises, unless the torrent copy takes the stretch over (resc is None then)
            if resc is not None:
                owned = resc.owned()  # before finished(): a chunk listed in between is in both
                done |= resc.finished()
                sync_poll()
                resc.seen(done - parked, done - parked - unsynced())
                needed = resc.needed()
                if parked & set(needed):  # a rescue waits for a chunk only the repair writes, after this fill
                    raise ChunkMismatch(start + min(parked & set(needed)) * chunk_size)
                flush()
                if owned - done and not resc.pending():  # never expected: chunks nobody will write
                    raise ChunkMismatch(start + min(owned - done) * chunk_size)
            with slock:
                if search and search["fut"].done() and search["idx"] in done | owned:
                    search.clear()  # its chunk read right, or a stretch has it: nobody takes the result
            rereading = any(i in suspect for i in busy.values())
            tor_wait -= done | owned
            if rereading or tor_wait or late or (resc is not None and resc.pending()):
                wait_line()
            w = want() if want else None
            if w is not None and w != last_want:
                last_want = w
                widx = (w - start) // chunk_size
                if 0 <= widx < n_chunks and (first or (
                        not 0 <= widx - cursor <= wide  # next in line; further on the viewer jumped over what is next
                        and not _span_done(done, widx, n_chunks, chunk_size))):
                    cursor = place = widx
                first = first and w <= start  # the start of the middle is a guess (tierfs wantNow): the first read's own place still counts
            hot = _hot(urgent)
            if not hot and not busy and pause is not None and not (resc is not None and resc.active()):
                pause()  # a promote nobody watches waits while a watched one runs
                hot = _hot(urgent)
            width = wide if hot else 1
            taken = set(busy.values())
            if place in owned or place in done and place not in unlisted:
                place = None
            if hot and (place is not None or any(k not in done and k not in taken and k not in owned for k in needed)):
                width = need_w  # a viewer or the plan waits for these chunks: fetched wider than the rest (job 'need')
            now = _mono()
            if now - t_prog >= 60:
                log.info("promote of %s: %d of %d chunks done, %.1f MB/s over the last %.0f s, width %d%s",
                         row["id"][:8], len(done), n_chunks, (len(done) - n_prog) * chunk_size / 1e6 / (now - t_prog),
                         now - t_prog, width, "" if hot else " (unwatched)")
                t_prog, n_prog = now, len(done)
            todo = n_chunks - len(done | taken | owned | tor_wait)
            tor_slots = max(1, width // 2) - len(tor_reads)  # the rest of the width goes on
            while len(taken) < width:
                first_need = next((k for k in needed if k not in done and k not in taken and k not in owned), None)
                if first_need is None and tor_slots > 0:  # lowest first as the torrent brings them, what the viewer has passed last
                    first_need = min((k for k in tor_wait if k not in taken), default=None, key=lambda k: (
                        last_want is not None and start + (k + 1) * chunk_size <= last_want, k))
                if first_need is not None:
                    idx = first_need  # what the rebuild reads around its stretch comes first
                    if idx in tor_wait:
                        tor_slots -= 1
                    else:
                        todo -= 1
                elif todo > 0:
                    idx = cursor
                    while idx in done or idx in taken or idx in owned or idx in tor_wait:  # first chunk at or after the cursor still to fetch
                        idx = (idx + 1) % n_chunks
                    cursor = (idx + 1) % n_chunks
                    todo -= 1
                else:
                    break
                off = start + idx * chunk_size
                fut = pool.submit(_fetch_chunk, reader, torrent.path if idx in tor_wait else src, off,
                                  min(chunk_size, end - off), digests[idx], retry_s, abort, False, quick(idx))
                if "submit" not in marks:
                    marks["submit"] = _mono()
                    log.info("promote: first fetch %.1f s after the fill began", marks["submit"] - t0)
                if idx in tor_wait:
                    tor_reads.add(fut)
                busy[fut] = idx
                started[fut] = _mono()
                taken.add(idx)
            if hot and hedge_s:
                # someone is watching: a chunk that is slow on one copy is asked of the
                # other too, and whichever brings it first (checked) is kept
                now = _mono()
                for fut, idx in list(busy.items()):
                    if idx not in hedged and idx not in tor_wait and idx not in done and now - started[fut] >= hedge_s:
                        hedged.add(idx)
                        off = start + idx * chunk_size
                        log.info("chunk at %d is slow; asking the twin for it too", off)
                        h = pool.submit(_fetch_chunk, reader, src, off, min(chunk_size, end - off),
                                        digests[idx], retry_s, abort, True, quick(idx))
                        busy[h] = idx
                        started[h] = now
            def tor_beside(idx):
                off = start + idx * chunk_size
                late[pool.submit(_fetch_chunk, reader, torrent.path, off, min(chunk_size, end - off),
                                 digests[idx], retry_s, abort)] = idx
            left = sorted(owned - done) if hot and torrent is not None and not tor_wrong and holding is not None and holding() else []
            if left:
                def tor_eta(k):
                    return torrent.eta(start + k * chunk_size, min(chunk_size, end - start - k * chunk_size))
                tor_start(start + left[0] * chunk_size, "is in a stretch whose rebuild holds")  # on already, unless the stretch was resumed
                k0 = next((k for k in left if last_want is None or start + (k + 1) * chunk_size > last_want), left[0])
                if tor_usable() and tor_eta(k0) == 0.0 and (eta := tor_eta(left[-1])) is not None \
                        and eta <= (left[-1] - k0) * chunk_size / bps:
                    if tor_right:
                        resc.give_way()  # its thread ends with the error it holds with; gave_up() hands the stretch over next turn
                    elif k0 not in late.values() and len(late) <= tor_w:
                        tor_beside(k0)  # the rebuild is let go only for a torrent that gave right bytes, not on its piece list alone
            if torrent is not None and hot and not tor_wrong and not any(f.done() for f in busy):
                # a viewer waits and Usenet is silent: the torrent is read beside it, the viewer's next chunks first.
                # One read that hangs alone does not start it: that is a download of the whole file
                now = _mono()
                out = [(now - started[f], i) for f, i in busy.items() if f not in tor_reads]
                quiet = min(now - right_at, max((t for t, _ in out), default=0.0))
                if quiet >= TORRENT_LATE_S or (tor_on and any(t >= TORRENT_LATE_S and i not in done for t, i in out)):
                    at = 0 if last_want is None else max(0, (last_want - start) // chunk_size)
                    skip = done | owned | set(late.values()) | {busy[f] for f in tor_reads}
                    nxt = [k for k in dict.fromkeys([*needed, *range(at, n_chunks)]) if k not in skip][:max(0, tor_w - len(late))]
                    if nxt and not tor_on:
                        off = start + nxt[0] * chunk_size
                        near = last_want is None or off - last_want <= TORRENT_UNKNOWN_ETA_S * bps
                        viewer = getattr(torrent, "viewer", None)
                        if not near and viewer is not None and (pos := viewer()) is not None:
                            near = off / bps - pos <= TORRENT_UNKNOWN_ETA_S  # the last want may be old: tierfs sends one only for a chunk not listed
                        if near:
                            tor_start(off, f"has not come for {quiet:.0f} s and a viewer waits")
                    for idx in nxt if nxt and tor_usable() else ():  # tor_usable may wait on Deluge
                        tor_beside(idx)
                    if late:
                        wait_line()  # at once: tierfs gives a silent fill file up soon after this
            tick = min(1.0, hedge_s) if hot and hedge_s else 1.0
            if flight:
                tick = min(tick, 0.2)  # the sync's end is told to the rebuild and the fill file on the next turn
            if not busy and not late:
                if resc is not None:
                    resc.idle(tick)  # only the rebuild is left
                continue
            reads = {**busy, **late}
            finished, _ = _wait_futures(list(reads), timeout=tick, return_when=FIRST_COMPLETED)
            for fut in sorted(finished, key=reads.get):
                idx, beside = reads[fut], late.pop(fut, None) is not None
                tor = beside or fut in tor_reads  # what it read, not what idx waits for now
                tor_reads.discard(fut)
                busy.pop(fut, None)
                started.pop(fut, None)
                if idx not in busy.values():
                    suspect.pop(idx, None)
                off, err = start + idx * chunk_size, fut.exception()
                if err is None:  # before the look at done: a hung read that comes back late still says Usenet answers
                    if tor:
                        tor_right = True
                    else:
                        right_at = _mono()
                elif tor and not _not_yet(err) and not tor_wrong:
                    # read from the torrent alone: other bytes there (its verified pieces are another file's)
                    # or its client failed. Not asked again: asking it again would loop on this chunk
                    tor_wrong = True
                    src.drop(torrent.path)
                    log.warning("chunk at %d: %s from the torrent copy; it is not read again", off,
                                type(err).__name__)
                if idx in done:
                    continue  # the other copy brought it first
                n = min(chunk_size, end - off)
                try:
                    data = fut.result()
                    if not beside:
                        absent_at.clear()  # a chunk read right: the file is there
                except Exception as e:
                    if not beside and idx in busy.values() and not (isinstance(e, ChunkMismatch) and src.all_wrong(off)):
                        # its hedge is still out, with a copy not read wrong yet: that one decides
                        log.warning("chunk at %d: %s from one copy; waiting for the other",
                                    off, type(e).__name__)
                        continue
                    if beside:
                        continue  # it never decides the chunk: its Usenet read is still out
                    if _not_yet(e) or tor:  # the torrent has not got it, or cannot: a chunk no copy has
                        e = ChunkMismatch(off)
                    if isinstance(e, ChunkMismatch):
                        if torrent is not None and tor_can_wait(idx, off, n):
                            tor_wait.add(idx)  # read again from the torrent; players are kept waiting
                            continue
                        tor_wait.discard(idx)
                        absent = getattr(e, "absent", False)
                        if absent:  # this chunk goes at once, the whole rest only once the answer has held
                            absent_at.setdefault(idx, _mono())
                            gone = gone or _rest_gone(absent_at, _mono())
                        if resc is not None and (hot or (urgent is not None and urgent()) or resc.active()):
                            found = take_search(idx) if not gone and idx not in resc.owned() else None
                            # no new search for an absent chunk: a probe read that fails is "unknown" and tells nothing
                            if not gone and idx not in resc.owned() and _mono() >= probe_after and (found or not absent):
                                # this chunk, or the whole release? (asked again for a chunk that is not in a
                                # stretch PROBE_AGAIN_S after the release was found there, until it is "gone")
                                found = found or _search(
                                    reader, [p for p in src.order() if not _is_torrent(p)], idx, n_chunks,
                                    done | resc.owned(), start, end, chunk_size, digests, seen,
                                    set(busy.values()), abort, wait_line, lower)
                                gone = found[0]
                                if gone is None:  # every read came back unknown: the next gone chunk asks again
                                    probe_after = 0.0
                                elif not gone:
                                    probe_after = _mono() + PROBE_AGAIN_S
                            run = set()
                            if not gone and idx not in resc.owned():  # the lost run around it, in one stretch
                                run = found[1] if found else set() if absent else _dead_run(
                                    reader, [p for p in src.order() if not _is_torrent(p)], idx, n_chunks,
                                    done | resc.owned(), start, end, chunk_size, digests, seen, wait_line, lower)
                            run = run - {k for f, k in busy.items() if f.done() and f.exception() is None}  # its re-read came right
                            if gone:
                                resc.seen(done - parked, done - parked - unsynced())  # the rest is every chunk that is not local now
                            if resc.take(idx, rest=gone, more=run):
                                # no copy has it: the live stitch rebuilds the stretch around it
                                log.warning("chunk at %d is gone from every copy; rebuilding its stretch", off)
                                owned = resc.owned()
                                done |= resc.finished()
                                continue
                        if resc is not None and idx in resc.owned():
                            continue  # the rebuild writes it: this fetch's error is no one's
                        if tor_usable():
                            tor_wait.add(idx)  # no rebuild for it: the torrent copy is the one left
                            continue
                        if torrent_row(row) and not (hot or (urgent is not None and urgent())):  # no hook, or a stalled torrent: the copy may come back, not a bad chunk
                            raise TimeoutError("the torrent copy has not brought the chunk") from e
                        if (repair is not None and isinstance(e, ChunkMismatch)
                                and (resc is None or not resc.owned()) and repair.park(off, e.data)):
                            done.add(idx)
                            parked.add(idx)  # not listed: players wait for it as for any chunk not there yet
                            continue
                        os.write(ffd, f"failed {off}\n".encode())
                    elif resc is not None and idx in resc.owned():
                        continue  # a read error of a chunk a rebuild took while it was out
                    elif idx in tor_wait and tor_usable():
                        continue  # an older Usenet read of a chunk handed to the torrent: that one brings it
                    raise e
                if idx in owned or (resc is not None and (idx in resc.owned() or idx in resc.finished())):
                    continue  # a rebuild took this chunk while it was out: the rebuild writes it
                try:
                    view = memoryview(data)
                    w_ = 0
                    while w_ < n:
                        w_ += os.pwrite(fd, view[w_:], off + w_)
                    if learn and _right(data, None):
                        _learn(cfd, digests, idx, data)
                    elif learn:
                        undecided.add(idx)
                    if resc is None:
                        sync()
                        os.write(ffd, f"{off}\n".encode())
                except OSError as e:  # the local stub or fill file, not the reader
                    raise LocalWriteError(e) from e
                done.add(idx)
                if resc is not None:
                    unlisted.add(idx)
                    dirty.add(idx)
                    sync_poll()
                    if len(unsynced()) >= SYNC_GROUP_MAX:
                        resc.seen(done - parked, done - parked - unsynced())  # the rebuild learns of the last chunks before the wait
                    while len(unsynced()) >= SYNC_GROUP_MAX:  # in steps: the fill file keeps its wait lines
                        if flight:
                            _wait_futures([flight[0][0]], timeout=1.0)
                        wait_line()
                        sync_poll()
                if tor and not tor_lead and torrent.eta(0, row["size"]) == 0.0:
                    tor_lead = True  # every piece is in: a local read beats a Usenet miss per chunk
                    src.lead_extra()
                    log.warning("the torrent copy is complete: read first from now on")
        if resc is not None:
            settle()
            flush()
            if (err := resc.error()) is not None:
                gave_up(err, final=True)  # after its last chunk was listed: the patch at B or the cues failed
        try:
            os.fsync(fd)
        except OSError as e:
            raise LocalWriteError(e) from e
    finally:
        abort.set()  # fetches still running stop at their next retry; their data is dropped
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
        if sx is not None:
            sx.shutdown(wait=False, cancel_futures=True)
        if resc is not None:
            resc.close()
        if syx is not None:
            syx.shutdown(wait=True)  # a sync under way ends before its fd closes
        for x in (fd, ffd, cfd):
            if x is not None:
                os.close(x)
    return undecided


# --------------------------------------------------------------------------
# restore path: bring a file back as a different release

RESTORED_NOTE = "restored from the restore path"
RESTORE_TMP_SUFFIX = ".restore-tmp"
RESTORE_IMPORTED, RESTORE_COPIED, RESTORE_VERIFIED, RESTORE_SWAPPED = 101, 102, 103, 104
RESTORE_SYNC_EVERY = 128 * MIB  # the copy is fsynced and its offset noted this often
RESTORE_ZERO_RUN = 64 * 1024  # a run of zeros this long is a zero-filled hole (as in qualify)
RESTORE_SPACE_MARGIN = 1024 * MIB
RESTORE_READ_TRIES = 3
_RESTORE_STATES = ("offloaded", "failed")


class _RestoreStop(Exception):
    """A restore step stopped. `hard` ends the attempt (the temp file is dropped, the row
    keeps its old step); otherwise the same call resumes later."""

    def __init__(self, reason, hard=True, **detail):
        super().__init__(reason)
        self.reason, self.hard, self.detail = reason, hard, detail


def _restore_key(id) -> str:
    return f"restore:{id}"


def _restore_name(remote, lib, keep_name) -> str:
    """File name for the restored file. keep_name: L's base name with the restore file's
    extension, so the arr's naming (the episode numbers in it) and Plex's path for the item
    stay as they were. Otherwise the restore release's own file name."""
    own = os.path.basename(str(remote).replace("\\", "/"))
    ext = os.path.splitext(own)[1]
    if keep_name:
        return os.path.splitext(os.path.basename(lib))[0] + ext
    return own


def _restore_name_ok(name, lib) -> str:
    if not name or name in (".", "..") or "/" in name or "\x00" in name or name.startswith("."):
        return f"unusable file name {name!r}"
    if len(name.encode()) > 240:
        return "file name too long"
    if name.endswith(RESTORE_TMP_SUFFIX) or name.endswith(TMP_SUFFIX):
        return "file name clashes with a temp suffix"
    if not os.path.splitext(name)[1]:
        return "restore file has no extension"
    return ""


def _read_restore_nzb(path: str) -> bytes:
    """The restore NZB as AltMount takes it: plain XML. The archive keeps NZBs gzipped
    (``<name>.<sha256>.nzb.gz``), and AltMount reads gzip bytes as broken XML."""
    with open(path, "rb") as f:
        raw = f.read()
    return gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw


def restore_from_path(db, id, importer, reader, *, apply: bool = False, path_map=None,
                      keep_name: bool = True, notify=None, after_step=None,
                      chunk: int = CHUNK, stat_nzb=None, fix_nzb=None,
                      tierfs_mount=None, stop=None) -> Result:
    """Replace an offloaded file by its restore path: the different release in `nzb_path2`.

    0. `fix_nzb(raw)` -> (raw, info), when given, puts a mislabelled RAR set in header order
       before the import; it never stops a restore.
    1. STAT the articles of `nzb_path2` (`stat_nzb(path)` -> "ok", "missing" or "unchecked",
       qualify's check; None skips it), then import it through AltMount
       (`importer.import_nzb`), find its media file;
    2. copy it through the WebDAV `reader` into `<L>.restore-tmp` (same directory, so the
       same file system), fsynced, its offset noted every 128 MiB so a crash resumes;
    3. verify: the local file is the remote size, holds no long run of zeros (a segment
       AltMount could not fetch is zero-filled and still answered 206), and its SHA-256
       equals that of a second, independent full read of the remote;
    4. put it in place under `_restore_name` and drop the symlink L. Same name: one atomic
       RENAME_EXCHANGE, the symlink that comes out is checked before it is dropped (an arr
       file that appeared meanwhile is put back). New name: hard link, then drop the symlink;
    5. the row becomes `failed` with restore_note RESTORED_NOTE. The stub, manifest, chunk
       list and fill file stay: a player that opened L through tierfs keeps reading the old
       release until it stops, and the orphan cleanup removes them after its grace days.
    6. `notify(row, new_share_path)` (best effort, never fails the restore) tells the arr and
       Plex.

    Nothing is deleted or replaced before the verified file is in hand. Any failure up to the
    swap leaves L, the stub and the row as they were (the temp file goes, except after a
    transient read error, which keeps it for the same call to resume). Events:
    restore_start, restore_done, restore_failed.

    The whole attempt holds the id's lock, the one promote, demote and relink take: a promote
    that a player starts meanwhile is busy (the player reads through tierfs until the restore is
    done), so the two never write the row's step at the same time."""
    with _id_lock(db, id) as mine:
        if not mine:
            return Result(False, None, 0, _BUSY)
        try:
            return _restore(db, id, importer, reader, apply, path_map, keep_name, notify,
                            after_step, chunk, stat_nzb, fix_nzb, tierfs_mount, stop)
        except Stopping:  # in the copy or the verify: the temp file and the marker stay, the next run resumes
            cur = st.get(db, id) or {}
            return Result(False, cur.get("state"), int(cur.get("step") or 0), STOPPED)


def _drop_made_link(lib, id, ext) -> None:
    """Take the tierfs symlink a restore of a lost row put at L off again (only ours)."""
    with contextlib.suppress(OSError):
        if os.path.islink(lib) and os.path.basename(os.readlink(lib)) == f"{id}{ext}":
            os.unlink(lib)


def _restore_fail(db, id, row, reason, hard=True, **detail):
    log.error("%s: restore: %s", id, reason)
    st.log_event(db, id, "restore_failed", {"reason": reason, "resumable": not hard, **detail})
    return Result(False, row["state"], int(row.get("step") or 0), reason)


def _restore(db, id, importer, reader, apply, path_map, keep_name, notify, after_step, chunk,
             stat_nzb=None, fix_nzb=None, tierfs_mount=None, stop=None):
    row = st.get(db, id)
    if row is None:
        return Result(False, None, 0, "unknown id")
    state, step = row["state"], int(row.get("step") or 0)
    marker = st.kv_get(db, _restore_key(id)) or None
    if state not in _RESTORE_STATES:
        return Result(False, state, step, f"state {state!r} cannot be restored")
    if apply and os.environ.get("TIERING_APPLY") != "1":
        return Result(False, state, step, "TIERING_APPLY=1 is not set; refusing to apply")
    share, stub = row.get("lib_path"), row.get("stub_path")
    nzb2 = row.get("nzb_path2")
    if not (share and stub and row.get("size")):
        return Result(False, state, step, "row is missing facts needed to restore")
    lib, reason = _resolve_lib(share, path_map)
    if reason:
        return Result(False, state, step, reason)
    ext = os.path.splitext(lib)[1]
    tmp = lib + RESTORE_TMP_SUFFIX

    def ours():
        return os.path.islink(lib) and os.path.basename(os.readlink(lib)) == f"{id}{ext}"

    if marker and marker.get("final"):  # swapped and the row written: only the notify is left
        if not apply:
            log.info("dry run: would finish the notify of the restore of %s", id)
            return Result(True, state, step, "dry run", dry_run=True)
        return _restore_final(db, id, row, share, marker, notify, after_step)

    # from verified on, L may already have been swapped; the swap checks for itself
    done_swap = bool(marker) and step >= RESTORE_VERIFIED
    made_link = False
    if not done_swap:
        mount = tierfs_mount or os.environ.get("TIERFS_MOUNT")
        # a lost row: the arr's delete removed L, but the stub, manifest and NZB are kept
        lost_gone = (not ours() and not os.path.lexists(lib) and bool(mount) and state == "failed"
                     and str(row.get("restore_note") or "").startswith(LOST_RELINK_NOTES)
                     and os.path.isfile(stub) and not os.path.islink(stub))
        if lost_gone and apply:
            # put the tierfs symlink back (os.symlink never replaces anything) so the restore
            # below runs as for any offloaded row
            try:
                os.symlink(os.path.join(_norm_mount(mount), f"{id}{ext}"), lib)
                _fsync_dir(os.path.dirname(lib) or ".")
            except OSError as e:
                return Result(False, state, step, f"cannot put the tierfs symlink back: {e}")
            made_link = True
            st.log_event(db, id, "restore_relink_lost", {"lib": lib})
        if not ours() and not lost_gone:
            return Result(False, state, step, "L is not the tierfs symlink for this id")
        if not os.path.isfile(stub) or os.path.islink(stub):
            return Result(False, state, step, "stub is missing")
        if not nzb2 or not os.path.isfile(nzb2):
            if made_link:
                _drop_made_link(lib, id, ext)
            return Result(False, state, step, "no restore path: nzb_path2 is empty or not on disk")
    if not apply:
        log.info("dry run: would restore %s from %s", id, "the restore path")
        return Result(True, state, step, "dry run", dry_run=True)

    if not marker:
        marker = {"orig_step": step, "keep_name": bool(keep_name)}
        step = 0  # a step left over from an earlier attempt has no marker to go with it
        st.log_event(db, id, "restore_start", {"from": state, "keep_name": bool(keep_name)})
    else:
        st.log_event(db, id, "restore_start", {"from": state, "resume_step": step})

    def note(**kw):
        marker.update(kw)
        st.kv_set(db, _restore_key(id), marker)

    def mark(n):
        cur = (st.get(db, id) or {}).get("state")
        if cur in _RESTORE_STATES:
            st.update_if(db, id, cur, step=n)
        if after_step:
            after_step(n)

    try:
        if step < RESTORE_SWAPPED:
            # ---- import (a crash before the path is noted imports once more: harmless)
            if step < RESTORE_IMPORTED or not marker.get("remote"):
                if stat_nzb is not None:  # nothing is imported or copied for a release that is gone
                    try:
                        verdict = stat_nzb(nzb2)
                    except Exception:
                        verdict = "unchecked"
                    if verdict == "missing":
                        raise _RestoreStop("articles of the restore NZB are missing; not used")
                    if verdict != "ok":
                        raise _RestoreStop("articles of the restore NZB could not be checked",
                                           hard=False)
                try:
                    raw = _read_restore_nzb(nzb2)
                    if fix_nzb is not None:  # a failure here never stops the restore
                        try:
                            raw, info = fix_nzb(raw)
                        except Exception as e:
                            info = {"changed": False, "why": type(e).__name__}
                        st.log_event(db, id, "restore_nzb_order", dict(info))
                    name = (row.get("release_name") or row.get("title") or "restore") + " restore"
                    remote = importer.import_nzb(raw, name)
                except Exception as e:
                    raise _RestoreStop(f"import failed: {type(e).__name__}") from None
                size = reader.size(remote) if remote else 0
                new_name = _restore_name(remote, lib, marker["keep_name"])
                bad = _restore_name_ok(new_name, lib)
                if bad or size <= 0:
                    raise _RestoreStop(bad or "restore file is empty")
                target = os.path.join(os.path.dirname(lib), new_name)
                if target != lib and os.path.lexists(target):
                    raise _RestoreStop(f"{new_name} already exists beside L; not overwriting")
                note(remote=remote, name=new_name, size=size, copied=0)
                mark(RESTORE_IMPORTED)
                step = RESTORE_IMPORTED
                _point("restore.imported")
            # ---- copy
            if step < RESTORE_COPIED:
                _restore_copy(reader, marker, tmp, stub, note, chunk, stop)
                mark(RESTORE_COPIED)
                step = RESTORE_COPIED
                _point("restore.copied")
            # ---- verify
            if step < RESTORE_VERIFIED:
                ino = _restore_verify(reader, marker, tmp, stop)
                note(ino=ino)
                mark(RESTORE_VERIFIED)
                step = RESTORE_VERIFIED
                _point("restore.verified")
            # ---- swap
            _restore_swap(db, id, lib, tmp, ext, marker)
            _point("restore.swapped")
            mark(RESTORE_SWAPPED)
            step = RESTORE_SWAPPED
    except BaseException as e:
        if not isinstance(e, (_RestoreStop, OSError, OpsError)):
            # anything else (a reader bug, an interrupt): the made link must not outlive it
            if made_link and step < RESTORE_SWAPPED:
                _drop_made_link(lib, id, ext)
            raise
        if made_link and step < RESTORE_SWAPPED:
            _drop_made_link(lib, id, ext)  # the restore did not happen: L is missing as before
        if not isinstance(e, _RestoreStop):
            e = _RestoreStop(f"{type(e).__name__}: {e}"[:300])
        if e.hard:
            with contextlib.suppress(OSError):
                if os.path.lexists(tmp) and not os.path.islink(tmp):
                    os.unlink(tmp)
            st.kv_set(db, _restore_key(id), None)
            cur = st.get(db, id)
            if cur and cur.get("state") in _RESTORE_STATES \
                    and int(cur.get("step") or 0) >= RESTORE_IMPORTED:
                st.update_if(db, id, cur["state"], step=marker.get("orig_step", 0))
        return _restore_fail(db, id, st.get(db, id) or row, e.reason, hard=e.hard, **e.detail)

    return _restore_final(db, id, row, share, marker, notify, after_step)


def _restore_final(db, id, row, share, marker, notify, after_step) -> Result:
    """The row, then the arr and Plex. The marker stays until the notify is done, flagged
    `final`, so a crash in between is finished by the next run (a second rescan, if the crash
    came after the notify, is harmless) instead of losing the rescan."""
    final = marker
    new_share = os.path.join(os.path.dirname(share), final["name"])
    first = not final.get("final")
    if first:
        final["final"] = True
        st.kv_set(db, _restore_key(id), final)
    for cur_state in _RESTORE_STATES:
        if st.update_if(db, id, cur_state, state="failed", restore_note=RESTORED_NOTE, step=0):
            break
    _point("restore.final_row")
    if first:
        st.log_event(db, id, "restore_done", {"name": final["name"], "size": final["size"],
                                              "same_name": new_share == share})
        log.warning("%s: restored from the restore path as %s", id, final["name"])
    if notify is not None:
        try:
            res = notify(st.get(db, id) or row, new_share)
        except Exception as e:
            res = {"error": type(e).__name__}
        st.log_event(db, id, "restore_notify", dict(res or {}))
    st.kv_set(db, _restore_key(id), None)
    if after_step:
        after_step(105)
    return Result(True, "failed", RESTORE_SWAPPED, RESTORED_NOTE)


def _restore_copy(reader, marker, tmp, stub, note, chunk, stop=None):
    remote, size = marker["remote"], int(marker["size"])
    off = int(marker.get("copied") or 0)
    d = os.path.dirname(tmp) or "."
    if off == 0 or not os.path.isfile(tmp):
        off = 0
        if shutil.disk_usage(d).free < size + RESTORE_SPACE_MARGIN:
            raise _RestoreStop("not enough free space beside L for the restore file")
    elif os.path.getsize(tmp) < off:
        off = 0
    _require_real_fs(d)
    sst = os.stat(stub)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT, 0o644)
    try:
        os.ftruncate(fd, off)
        with contextlib.suppress(OSError):
            os.fchown(fd, sst.st_uid, sst.st_gid)
        with contextlib.suppress(OSError):
            os.fchmod(fd, stat_mod.S_IMODE(sst.st_mode) | 0o444)
        since = 0
        while off < size:
            if stop is not None and stop():  # between chunks: keep what is written, resume from here
                os.fsync(fd)
                note(copied=off)
                raise Stopping()
            n = min(chunk, size - off)
            data = b""
            for attempt in range(RESTORE_READ_TRIES):
                try:
                    data = reader.read_range(remote, off, n)
                except Exception:
                    data = b""
                if len(data) == n:
                    break
                _sleep(min(RETRY_MAX_DELAY, 2.0 ** attempt))
            if len(data) != n:
                raise _RestoreStop(f"restore copy stopped at offset {off}: remote read failed",
                                   hard=False, offset=off)
            livestitch._pwrite_all(fd, data, off)  # a short write would leave a hole the verify blames on the release
            off += n
            since += n
            if since >= RESTORE_SYNC_EVERY:
                os.fsync(fd)
                note(copied=off)
                since = 0
        os.fsync(fd)
    finally:
        os.close(fd)
    note(copied=size)
    _fsync_dir(d)


def _restore_verify(reader, marker, tmp, stop=None) -> int:
    """Size, no zero-filled hole, and the SHA-256 of a second full read of the remote."""
    remote, size = marker["remote"], int(marker["size"])
    try:
        ls = os.lstat(tmp)
    except OSError:
        raise _RestoreStop("restore temp file is gone") from None
    if not stat_mod.S_ISREG(ls.st_mode) or ls.st_size != size:
        raise _RestoreStop(f"restore file is {ls.st_size} bytes, expected {size}")
    h, carry, worst, got = hashlib.sha256(), 0, 0, 0
    with open(tmp, "rb") as f:
        while True:
            if stop is not None and stop():
                raise Stopping()
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
            got += len(b)
            best, carry = _scan_zeros(b, carry)
            worst = max(worst, best)
    if got != size:
        raise _RestoreStop("restore file changed while it was read back")
    if worst >= RESTORE_ZERO_RUN:
        raise _RestoreStop(f"restore file holds a run of {worst} zero bytes (a hole); not used")
    from .altmount import ReadStopped  # here, not at the top: ops loads without altmount
    try:
        again = reader.sha256_full(remote, **({"stop": stop} if stop is not None else {}))
        size2 = reader.size(remote)
    except ReadStopped:
        raise Stopping() from None
    except Exception as e:
        raise _RestoreStop(f"second read of the remote failed: {type(e).__name__}",
                           hard=False) from None
    if size2 != size:
        raise _RestoreStop(f"remote size changed from {size} to {size2}")
    if again != h.hexdigest():
        raise _RestoreStop("the copy differs from a second read of the remote; not used")
    return ls.st_ino


_ZERO_RUN = re.compile(b"\x00{4096,}")


def _scan_zeros(b: bytes, carry: int):
    """(longest run of zero bytes seen in this block, counting the `carry` zeros the last
    block ended with; zeros this block ends with). Runs under 4 KiB are not counted."""
    lead = len(b) - len(b.lstrip(b"\x00"))
    if lead == len(b):
        return carry + lead, carry + lead
    best = carry + lead if carry + lead >= 4096 else 0
    for m in _ZERO_RUN.finditer(b, lead):
        best = max(best, m.end() - m.start())
    return best, len(b) - len(b.rstrip(b"\x00"))


def _restore_swap(db, id, lib, tmp, ext, marker) -> None:
    """Put the verified temp file in place and drop the symlink L. Idempotent: a resume
    after a crash at any point in here finishes the job or finds it done."""
    target = os.path.join(os.path.dirname(lib), marker["name"])
    ino = marker.get("ino")

    def ours(p):
        return os.path.islink(p) and os.path.basename(os.readlink(p)) == f"{id}{ext}"

    def is_new(p):
        try:
            s = os.lstat(p)
        except OSError:
            return False
        return stat_mod.S_ISREG(s.st_mode) and s.st_ino == ino

    def unlink_linked(p):
        try:
            os.unlink(p)
        except OSError as e:
            # the restored file stands beside L: a stop here must keep the marker (as after a crash
            # here), or every later restore is refused because the name is taken
            raise _RestoreStop(f"removing a name after the link failed ({type(e).__name__}); "
                               "the next run finishes the restore", hard=False) from None

    if True:  # the caller holds the id's lock (restore_from_path)
        cur = st.get(db, id) or {}
        if cur.get("state") not in _RESTORE_STATES:
            raise _RestoreStop(f"row is now {cur.get('state')!r}; not swapping")
        same = target == lib
        if same:
            if ours(tmp):  # crashed after the exchange: the symlink came out, drop it
                os.unlink(tmp)
            if is_new(lib):
                return
            if not ours(lib):
                raise _RestoreStop("L is no longer the tierfs symlink; not swapping")
            if not is_new(tmp):
                raise _RestoreStop("restore temp file is gone or changed")
            if not exchange_available():
                raise _RestoreStop("renameat2 is unavailable; refusing to swap")
            _try_exchange(tmp, lib)
            _point("restore.exchanged")
            if not ours(tmp):  # what came out is not our symlink (an arr file): put it back
                _exchange(tmp, lib)
                raise _RestoreStop("a file appeared at L meanwhile; swapped back, nothing changed")
            os.unlink(tmp)
        else:
            if os.path.lexists(tmp) and is_new(tmp):
                if os.path.lexists(target) and not is_new(target):
                    raise _RestoreStop(f"{marker['name']} appeared beside L; not overwriting")
                if not is_new(target):
                    if not (ours(lib) or not os.path.lexists(lib)):  # an arr upgrade landed
                        raise _RestoreStop("L is no longer the tierfs symlink; not linking "
                                           "the restored file beside it")
                    os.link(tmp, target)
                    _point("restore.linked")
                unlink_linked(tmp)
            if not is_new(target):
                raise _RestoreStop("restore file is gone or changed")
            if ours(lib):
                unlink_linked(lib)
            elif os.path.lexists(lib):
                # L changed after the link: the file this restore made must not stay beside the
                # arr's file (unless L itself is that file)
                if not _same_regular(lib, target):
                    os.unlink(target)
                raise _RestoreStop("L is no longer the tierfs symlink; the restored file was "
                                   "removed, nothing else touched")
        try:
            _fsync_dir(os.path.dirname(lib) or ".")
        except OSError as e:
            # the swap is done: a stop here must keep the marker, so the next run finishes
            raise _RestoreStop(f"directory fsync failed after the swap ({type(e).__name__}); "
                               "the next run finishes the restore", hard=False) from None
