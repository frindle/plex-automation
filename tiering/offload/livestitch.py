"""Live stitch: a watched promote meets a chunk that no copy of the upload can give (AltMount
answers with the wrong bytes after every re-read: the articles are gone). Instead of failing the
file and switching the player to another release, the stretch around the dead chunks is rebuilt
from that other release, in the original's own codec and byte layout (stitch.py), and written
into the stub in place. The player keeps reading the same file. It waits only if it reaches the
stretch before the rebuild does.

One Rescue per promote. The promote's fill loop (ops._fill_middle) calls:

    take(idx)      chunk idx is unobtainable: True when the rescue writes it instead
    owned()        chunks the fill must not fetch or write (a rebuild writes them)
    needed()       chunks a rebuild needs local first (the original around the stretch)
    seen(done)     the chunks that are local now
    finished()     chunks a rebuild wrote and listed in the fill file
    pending()      a rebuild is under way (the fill does not end before it)
    error()        the rebuild gave up: the fill fails the file as before
    abandon()      after error(): the original bytes go back under the patches
    idle(s)        wait up to s seconds for news
    close()         no rebuild writes after it returns

A stretch runs from the last video cue at or before the first dead chunk (A) to the first video
cue at or after the last one (B). Its clusters keep their places and sizes, so the bytes outside
[A, B) stay the original's. The rebuild reads the original for LOOK_BACK_S before A and
LOOK_AHEAD_S after B (to line the replacement up), so those chunks are fetched first. take()
places the stretch at once. Two stretches that share a chunk, or where one waits for a chunk the
other writes, become one while neither has begun; once one has begun, the second chunk is not
taken and the file fails as before. So no rebuild waits for a chunk only a later one writes.

The record of a rebuild (<work>/state.json, beside the stub) is written before the first
rebuilt byte. A promote that restarts finishes the same rebuild instead of mixing original and
rebuilt bytes, and the promote's sha256 step knows the file is meant to differ. It also keeps
the original bytes under every patch and the hash of the original bytes beside each stretch, so
that step checks every byte outside the stretches.
"""

from __future__ import annotations

import bisect
import contextlib
import json
import logging
import os
import secrets
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import quote

import blake3

from . import gpu as gpu_setup
from . import stitch as sx
from . import subkeep

log = logging.getLogger("tiering.livestitch")

LOOK_BACK_S = 95.0  # the plan lines audio up over 90 s before A
LOOK_AHEAD_S = 30.0  # and over 20 s after B
MAX_GAP_S = 900.0  # more damage than this: the whole-file switch instead
MAX_JOBS = 4  # separate stretches in one file
SERVE_PIECE = 4 << 20
SERVE_AHEAD = 8  # pieces read at once ahead of the reader
SERVE_KEEP = 16 << 30  # most bytes of the replacement kept on disk during one rebuild
SERVE_BAD_S = 60.0  # a piece that came back cut is not read ahead again for this long
ZERO_RUN = bytes(64 * 1024)  # AltMount zero-fills a segment it could not fetch
STATE = "state.json"


class RescueError(Exception):
    pass


def work_dir(stub, id) -> str:
    return os.path.join(os.path.dirname(stub) or ".", f".stitch-{id}")


def load_state(stub, id) -> dict | None:
    """The rebuild record of this stub, or None."""
    try:
        with open(os.path.join(work_dir(stub, id), STATE)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def applied(stub, id) -> list:
    """[(A, B)] of the stretches rebuilt into this stub, when every one is done; [] otherwise."""
    s = load_state(stub, id)
    jobs = (s or {}).get("jobs") or []
    if jobs and all(j.get("state") == "applied" for j in jobs):
        return [(j["A"], j["B"]) for j in jobs]
    return []


def undo(stub, id) -> list:
    """sorted [(position, original byte)] under the patches of every stretch of this stub"""
    s = load_state(stub, id)
    return _first_wins((s or {}).get("jobs") or [])


def edges(stub, id) -> dict:
    """{(lo, hi): blake3 hex} of the original bytes beside each stretch, in the chunks it shares
    with them"""
    s = load_state(stub, id)
    return {(int(p), int(q)): str(h) for j in (s or {}).get("jobs") or [] for p, q, h in j.get("edges") or []}


def revert(stub, id) -> bool:
    """The original bytes go back under every patch of this stub and its record goes. True when
    there was a record: the stub may hold rebuilt bytes, so no chunk the fill listed can stand."""
    s = load_state(stub, id)
    if s is None:
        drop(stub, id)
        return False
    try:
        back = _first_wins(s.get("jobs") or [])
    except (KeyError, TypeError, ValueError):  # an unreadable record: the ends check repairs the ends
        back = []
    if back:
        sx.write_patches(stub, back)
        _fsync_path(stub)
    drop(stub, id)
    return True


def drop(stub, id) -> None:
    shutil.rmtree(work_dir(stub, id), ignore_errors=True)


_ENC_CACHE: dict = {}  # codec -> (monotonic time, (encoder, preset))
ENC_RECHECK_S = 60.0  # the GPU is shared (Plex transcodes on it too): look again this often
GPU_TRIES = 3  # a GPU encode of a piece that fails is tried this many times in all,
GPU_WAIT_S = 5.0  # this far apart (a busy GPU frees its encode sessions as transcodes end)


def pick_encoder(codec: str, run=subprocess.run, now=time.monotonic) -> tuple:
    """(encoder, preset): the GPU's when ffmpeg can open it now, else the CPU's at a fast preset."""
    hevc = codec == "V_MPEGH/ISO/HEVC"
    hit = _ENC_CACHE.get(codec)
    if hit is None or now() - hit[0] >= ENC_RECHECK_S:
        if os.environ.get("TIERING_GPU_LIBS") and gpu_setup.missing():
            gpu_setup.prepare(os.environ, log.warning)  # nvidia-uvm loaded after tiering started: make its nodes now
        gpu = "hevc_nvenc" if hevc else "h264_nvenc"
        try:
            ok = run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=s=256x144:d=0.2",
                      "-c:v", gpu, "-f", "null", "-"], capture_output=True, timeout=30).returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        hit = _ENC_CACHE[codec] = (now(), (gpu, None) if ok else
                                   (("libx265", "veryfast") if hevc else ("libx264", "veryfast")))
    return hit[1]


class _Pieces:
    """The replacement's bytes in SERVE_PIECE pieces, kept in a sparse file once fetched and
    fetched SERVE_AHEAD at a time ahead of the reader. The plan decodes the same minutes of the
    replacement several times; read from Usenet one 4 MiB request after another, a 2160p
    plan took 23 minutes in a live test while the viewer waited."""

    def __init__(self, reader, remote, size, path):
        self.reader, self.remote, self.size, self.path = reader, remote, size, path
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
        self.have: set[int] = set()
        self.kept = 0
        self.nokeep = False  # the disk refused a write: serve straight from the release
        self.bad: dict[int, float] = {}  # piece -> when it last came back cut: not read ahead for SERVE_BAD_S
        self.lock = threading.Lock()
        self.busy: dict[int, list] = {}  # piece -> [Event, its bytes or None] while one thread fetches it
        self.users, self.closed = 0, False  # the fd closes after its last use, never under one
        self.pool = ThreadPoolExecutor(SERVE_AHEAD, thread_name_prefix="stitch-ahead")

    def _len(self, k):
        return min(SERVE_PIECE, self.size - k * SERVE_PIECE)

    def _disk(self, fn, *a):
        with self.lock:
            if self.closed:
                return None
            self.users += 1
        try:
            return fn(self.fd, *a)
        except OSError as e:  # a full disk: serve without keeping
            log.warning("replacement cache: %s", type(e).__name__)
            return None
        finally:
            with self.lock:
                self.users -= 1
                last = self.closed and self.users == 0
            if last:
                self._shut()

    def _fetch(self, k):
        """Piece k from the release, kept on disk; None when it is cut or holds zeros
        (AltMount zero-fills a segment it could not fetch)."""
        n = self._len(k)
        try:
            data = self.reader.read_range(self.remote, k * SERVE_PIECE, n)
        except Exception as e:  # noqa: BLE001  # the caller fails this answer only
            log.warning("replacement read of piece %d failed: %s", k, type(e).__name__)
            data = None
        if data is not None and (len(data) != n or ZERO_RUN in data):
            log.warning("replacement read of piece %d is short or holds missing segments", k)
            data = None
        with self.lock:
            if data is None:
                self.bad[k] = time.monotonic()
                return None
            self.bad.pop(k, None)
            keep = not self.nokeep and k not in self.have and self.kept + n <= SERVE_KEEP
            if keep:
                self.kept += n
        if keep:
            ok = self._disk(os.pwrite, data, k * SERVE_PIECE) == n
            with self.lock:
                if ok:
                    self.have.add(k)
                else:
                    self.kept -= n
                    self.nokeep = not self.closed
        return data

    def _get(self, k, wait=True):
        n = self._len(k)
        with self.lock:
            if self.closed:
                return None
            hit = k in self.have
            slot = None if hit else self.busy.get(k)
            mine = not hit and slot is None
            if mine:
                slot = self.busy[k] = [threading.Event(), None]
        if hit:
            data = self._disk(os.pread, n, k * SERVE_PIECE)
            if data is not None and len(data) == n:
                return data
            return None if self.closed else self._fetch(k)
        if mine:
            try:
                slot[1] = self._fetch(k)
                return slot[1]
            finally:
                with self.lock:
                    self.busy.pop(k, None)
                slot[0].set()
        if not wait:
            return None
        slot[0].wait()
        return slot[1]  # the fetch this thread waited on: its bytes, or None when it came back cut

    def piece(self, k):
        """Piece k, or None when the release cannot give it whole. Starts the next pieces while
        they can be kept."""
        last = (self.size - 1) // SERVE_PIECE
        now = time.monotonic()
        for j in range(k + 1, min(last, k + SERVE_AHEAD) + 1):
            with self.lock:
                if self.closed or self.nokeep or self.kept + SERVE_PIECE > SERVE_KEEP:
                    break  # what is read ahead would not be kept
                skip = j in self.have or j in self.busy or now - self.bad.get(j, -SERVE_BAD_S) < SERVE_BAD_S
            if not skip:
                with contextlib.suppress(RuntimeError):  # closed
                    self.pool.submit(self._get, j, False)
        return self._get(k)

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
        with self.lock:
            if self.closed:
                return
            self.closed = True
            last = self.users == 0
        if last:
            self._shut()

    def _shut(self):
        os.close(self.fd)
        with contextlib.suppress(OSError):
            os.unlink(self.path)


class _Serve:
    """The replacement, served read-only on 127.0.0.1 under a random path, so ffmpeg reads it
    with Range requests and never sees a credential. Reads go through _Pieces."""

    def __init__(self, reader, remote, size, cache_dir):
        os.makedirs(cache_dir, exist_ok=True)
        pieces = self.pieces = _Pieces(reader, remote, size, os.path.join(cache_dir, "replacement.part"))
        token = secrets.token_hex(16)
        name = quote(os.path.basename(str(remote).replace("\\", "/")) or "r.mkv")
        path = f"/{token}/{name}"

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _range(self):
                if self.path != path:
                    self.send_error(404)
                    return None
                rg = self.headers.get("Range", "")
                lo, hi = 0, size - 1
                if rg.startswith("bytes="):
                    a, _, b = rg[6:].split(",")[0].partition("-")
                    try:
                        if a:
                            lo = int(a)
                            hi = min(size - 1, int(b)) if b else size - 1
                        elif b:
                            lo = max(0, size - int(b))
                    except ValueError:
                        self.send_error(400)
                        return None
                    if lo >= size or hi < lo:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.end_headers()
                        return None
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {lo}-{hi}/{size}")
                else:
                    self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(hi - lo + 1))
                self.end_headers()
                return lo, hi

            def do_HEAD(self):
                self._range()

            def do_GET(self):
                r = self._range()
                if r is None:
                    return
                pos, hi = r
                try:
                    while pos <= hi:
                        k, off = divmod(pos, SERVE_PIECE)
                        data = pieces.piece(k)
                        if data is None:
                            return  # a cut answer: ffmpeg fails instead of taking zeros
                        data = data[off:off + hi - pos + 1]
                        self.wfile.write(data)
                        pos += len(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # ffmpeg seeks by dropping the connection
                except Exception as e:  # noqa: BLE001  # trouble ends this answer only
                    log.warning("replacement read at %d failed: %s", pos, type(e).__name__)

        try:
            self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        except BaseException:
            pieces.close()
            raise
        self.srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}{path}"
        threading.Thread(target=self.srv.serve_forever, name="stitch-serve", daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.pieces.close()


class _Stopped(Exception):
    """close() came: the rebuild writes nothing more"""


class Rescue:
    """See the module text. `pick()` -> (reader, remote path) of the release to rebuild from
    (it runs in the rescue's thread and may take minutes: search, import, probe). `want()` is the
    promote's player offset, for the build order.

    A job is one stretch: dead (the chunks no copy gives), A and B (the video cues around them),
    nb (what its plan reads around it), interior (the chunks it writes whole), need (the chunks
    that must be local first), state (wait, planning, building, applied), undo (the bytes under
    its patches before it patched, seq the order it patched in) and edges (blake3 of the original bytes beside the stretch in the
    chunks it shares with them). take() makes and widens the stretches in the fill's thread; the
    rescue's thread rebuilds one ready stretch at a time. Two stretches that wait on each other
    are made one, so none waits for a chunk only a later one writes."""

    def __init__(self, row, stub, fpath, chunk_size, n_chunks, pick, want=None, encoder=None,
                 plan=None, build=None, on_error=None):
        self.id, self.stub, self.fpath = row["id"], stub, fpath
        self.cs, self.n = chunk_size, n_chunks
        self.start, self.end = row["head_len"], row["size"] - row["tail_len"]
        self.size = row["size"]
        self.sha = row.get("sha256")
        self.local_head = row.get("punch_lo") or self.start  # seams beside the head and tail are local
        self.local_tail = row.get("punch_hi") or self.end
        self._pick, self._want, self._enc = pick, want, encoder
        self._on_error = on_error  # told why when the rebuild gives up (an alert), never raises into it
        self._plan, self._build = plan or sx.plan, build or sx.build_chunk
        self.work = work_dir(stub, self.id)
        self._cv = threading.Condition()
        self._wlock = threading.Lock()  # held for every write to the stub, the fill file, the record
        self._local: frozenset = frozenset()
        self._fin: set = set()
        self._jobs: list = []
        self._err = None
        self._stop = threading.Event()
        self._thread = None
        self._serve = None
        self._src = None  # (reader, remote)
        self._src_remote = None
        self._cues = None
        self._scale = 1e9
        self.report: list = []
        old = load_state(stub, self.id)
        if old is None:
            return
        # an earlier run of this promote: its stretches stand (applied) or are finished from the
        # same release (building)
        try:
            self._src_remote = old.get("remote")
            self.report = list(old.get("report") or [])
            self._jobs = [_job_from(j) for j in old.get("jobs") or []]
        except (KeyError, TypeError, ValueError) as e:
            self._jobs = []
            self._err = RescueError(f"the rebuild record is unreadable: {e}")
            return
        for j in self._jobs:
            if j["state"] == "applied":
                self._fin |= j["interior"]
            elif j["undo"]:
                # it stopped while patching: the bytes outside its stretch go back to what they were
                # before its patches, so its plan reads the cues and the picture at B as they were
                sx.write_patches(self.stub, [(p, b) for p, b in j["undo"]])
                _fsync_path(self.stub)
                j["undo"], j["seq"] = [], 0
        if any(j["state"] != "applied" for j in self._jobs):
            self._start()

    # ---- what the fill asks
    def take(self, idx) -> bool:
        try:
            self._vcues()  # read once, outside the lock
        except Exception as e:  # noqa: BLE001  # no cues to cut at: the file fails as before
            log.warning("live stitch of %s: no layout to cut at (%s)", self.id[:8], type(e).__name__)
            return False
        with self._cv:
            if self._err is not None or self._stop.is_set():
                return False
            lo, hi = self._remote_part(idx)
            if hi <= lo:
                return False
            for j in self._jobs:
                if j["A"] <= lo and hi <= j["B"]:  # inside a stretch: its rebuild writes this chunk
                    j["dead"].add(idx)
                    return True
            group, dead = [], {idx}
            try:
                while True:
                    new = self._range(dead)
                    more = [j for j in self._jobs if not _among(j, group) and self._tied(new, j)]
                    if not more:
                        break
                    if any(j["state"] != "wait" for j in more):
                        raise RescueError("it lies beside a stretch whose rebuild has begun")
                    group += more
                    for j in more:
                        dead |= j["dead"]
            except RescueError as e:
                log.warning("live stitch of %s: chunk %d not taken: %s", self.id[:8], idx, e)
                return False
            if not group and len(self._jobs) >= MAX_JOBS:
                return False
            new["dead"] = dead
            self._jobs = [j for j in self._jobs if not _among(j, group)] + [new]
            self._cv.notify_all()
        self._start()
        return True

    def owned(self) -> set:
        with self._cv:
            out = set()
            for j in self._jobs:
                out |= j["interior"] | j["dead"]
            return out - self._fin

    def needed(self) -> list:
        with self._cv:
            out = set()
            for j in self._jobs:
                if j["state"] != "applied":
                    out |= j["need"]
            return sorted(out - self._local)

    def seen(self, done) -> None:
        with self._cv:
            self._local = frozenset(done)
            self._cv.notify_all()

    def finished(self) -> set:
        with self._cv:
            return set(self._fin)

    def pending(self) -> bool:
        with self._cv:
            return self._err is None and any(j["state"] != "applied" for j in self._jobs)

    def active(self) -> bool:
        with self._cv:
            return bool(self._jobs)

    def error(self):
        with self._cv:
            return self._err

    def dead_offsets(self) -> list:
        with self._cv:
            return sorted(self.start + i * self.cs for j in self._jobs for i in j["dead"])

    def idle(self, s) -> None:
        with self._cv:
            self._cv.wait(s)

    def close(self) -> None:
        self._stop.set()
        with self._cv:
            self._cv.notify_all()
        with self._wlock:  # a write under way ends first; none starts after this
            serve, self._serve = self._serve, None
        if serve is not None:
            serve.close()  # a plan or build reading the replacement fails at once
        if self._thread is not None:
            self._thread.join(timeout=5)

    def abandon(self) -> bool:
        """After error(): the original bytes go back under every patch and the record goes. True
        when the stub may hold rebuilt bytes (the fill file's lines for them cannot stand)."""
        self.close()
        return revert(self.stub, self.id)

    # ---- the stretches
    def _remote_part(self, k) -> tuple:
        """the part of chunk k that is not a local seam"""
        lo = self.start + k * self.cs
        return max(lo, self.local_head), min(lo + self.cs, self.end, self.local_tail)

    def _vcues(self):
        if self._cues is None:
            m = sx.open_layout(self.stub)
            self._scale = m.scale
            self._cues = [(t, p) for t, p in m.vcues()]
        return self._cues

    def _chunks(self, lo, hi) -> range:
        """chunk indexes with bytes in [lo, hi)"""
        lo, hi = max(lo, self.start), min(hi, self.end)
        if hi <= lo:
            return range(0)
        return range((lo - self.start) // self.cs, (hi - 1 - self.start) // self.cs + 1)

    def _middle_chunks(self, lo, hi) -> set:
        """chunks in [lo, hi) that are not already local as seams"""
        return set(self._chunks(max(lo, self.local_head), min(hi, self.local_tail)))

    def _range(self, dead) -> dict:
        """the job for these dead chunks: from the last video cue at or before the first to the
        first at or after the last"""
        parts = [self._remote_part(k) for k in dead]
        lo, hi = min(p[0] for p in parts), max(p[1] for p in parts)
        a = [p for _t, p in self._cues if p <= lo]
        b = [p for _t, p in self._cues if p >= hi]
        if not a or not b:
            raise RescueError("the lost stretch has no video cue on both sides")
        if a[-1] < self.start or b[0] > self.end:
            raise RescueError("the lost stretch reaches into the local head or tail")
        j = self._job_at(a[-1], b[0])
        if j["t"][1] - j["t"][0] > MAX_GAP_S:
            raise RescueError("the lost stretch is %.0f s long; switching the whole file instead" % (
                j["t"][1] - j["t"][0]))
        return j

    def _job_at(self, A, B) -> dict:
        cues, s = self._cues, self._scale / 1e9
        ta = next(t for t, p in cues if p == A) * s
        tb = next(t for t, p in cues if p == B) * s
        before = [p for t, p in cues if t * s <= ta - LOOK_BACK_S]
        after = [p for t, p in cues if t * s >= tb + LOOK_AHEAD_S]
        nb = (before[-1] if before else cues[0][1], after[0] if after else self.size)
        interior = set()
        for k in self._chunks(A, B):
            lo, hi = self._remote_part(k)
            if lo < hi and A <= lo and hi <= B:
                interior.add(k)
        need = (self._middle_chunks(nb[0], A) | self._middle_chunks(B, nb[1])) - interior
        return {"dead": set(), "A": A, "B": B, "nb": nb, "interior": interior, "need": need,
                "chunks": set(self._chunks(A, B)), "state": "wait", "t": (ta, tb), "undo": [], "seq": 0,
                "edges": []}

    @staticmethod
    def _tied(new, x) -> bool:
        """the stretch `new` cannot be rebuilt on its own beside job x"""
        if new["A"] <= x["B"] and x["A"] <= new["B"]:
            return True  # they overlap or touch (the patch at one's B would land in the other)
        if new["chunks"] & x["chunks"]:
            return True  # one chunk holds bytes of both: neither could check it
        if x["state"] == "applied":
            return any(new["A"] <= p < new["B"] for p, _b in x["undo"])  # it would rebuild over x's patches
        if new["interior"] & x["need"]:
            return True  # x waits for a chunk only `new` writes
        return x["state"] == "wait" and bool(x["interior"] & new["need"])  # waiting stretches never wait on each other

    def _undo_all(self) -> list:
        """[(position, original byte)] of every patch, the first stretch's where two patched one byte"""
        return _first_wins(self._jobs)

    # ---- the rebuild
    def _start(self):
        with self._cv:
            if self._thread is not None:
                return
            self._thread = threading.Thread(target=self._main, name=f"stitch-{self.id[:8]}", daemon=True)
        self._thread.start()

    @contextlib.contextmanager
    def _writing(self):
        with self._wlock:
            if self._stop.is_set():
                raise _Stopped()
            yield

    def _main(self):
        try:
            # the release to rebuild from first: its search, import and probe take minutes, and
            # the promote spends that time filling what the stretch reads around it (`need`)
            self._source()
            while not self._stop.is_set():
                with self._cv:
                    job = next((j for j in self._jobs if j["state"] in ("wait", "building")
                                and not j["need"] - self._local), None)
                    if job is None:
                        self._cv.wait(1.0)
                        continue
                    if job["state"] == "wait":
                        job["state"] = "planning"  # take() widens it no more
                self._one(job)
        except _Stopped:
            pass
        except Exception as e:  # noqa: BLE001  # any fault: the fill fails the file as before
            if self._stop.is_set():
                return  # closed under a step (its server went, ffmpeg failed): not a failure
            log.warning("live stitch of %s gave up: %s: %s", self.id[:8], type(e).__name__, e)
            with self._cv:
                self._err = e
                self._cv.notify_all()
            if self._on_error is not None:
                try:
                    self._on_error(e)
                except Exception as e2:  # noqa: BLE001  # a lost alert never hides the failure
                    log.warning("live stitch alert not sent: %s", type(e2).__name__)

    def _one(self, job):
        # 1. the release to rebuild from (one for every stretch of this file)
        _reader, remote = self._source()
        if self._enc:
            enc, preset = self._enc
        else:
            m = sx.open_layout(self.stub)
            try:
                enc, preset = pick_encoder(m.tracks[m.vtrack]["codec"])
            finally:
                m.f.close()
        try:  # the original's subtitle packets of the stretch, kept at offload (picture ones cannot be remade)
            subs = subkeep.load(subkeep.path_for(self.stub, self.id), job["A"], job["B"], self.sha)
        except (OSError, ValueError) as e:
            log.warning("kept subtitles of %s unusable: %s", self.id[:8], e)
            subs = None
        a = SimpleNamespace(orig=self.stub, repl=self._serve.url, lost=True, synth_lost=False, synth_shift=None,
                            synth_copy=False, t0=None, len=None, at=job["A"], to=job["B"], video_encoder=enc,
                            video_preset=preset, out=self.work, subs=subs)
        os.makedirs(os.path.join(self.work, "work"), exist_ok=True)
        t0 = time.monotonic()
        S = self._plan(a, {}, os.path.join(self.work, "work"))  # may refuse: nothing written yet
        S.placed_v = []
        log.info("live stitch of %s: planned in %.0f s, %s", self.id[:8], time.monotonic() - t0,
                 "; ".join("%s %s %s%s" % (t.get("type"), t.get("codec"), t.get("strategy"),
                                           " (%s)" % ", ".join(t["notes"]) if t.get("notes") else "")
                           for t in getattr(S, "strat", {}).values()) or "no tracks")
        with self._cv:
            for x in self._jobs:
                if x is not job and x["state"] == "applied" and any(job["A"] <= p < job["B"] for p, _b in x["undo"]):
                    raise RescueError("the stretch covers bytes another stretch patched")
            undo_all = self._undo_all()
        edges = job["edges"] if job["state"] == "building" else self._edges(job, undo_all)
        # 2. the record first: from here on the stub holds rebuilt bytes
        with self._writing():
            with self._cv:
                job["edges"], job["state"] = edges, "building"
            self._save(remote)
        # 3. the chunks, from the player's place on
        w = self._want() if self._want else None
        order = list(range(len(S.chunks)))
        if w is not None and job["A"] <= w < job["B"]:
            c0 = next((c for c in order if sx.chunk_span(S, c)[1] > w), 0)
            order = order[c0:] + order[:c0]
        index, written = [], []
        fd = os.open(self.stub, os.O_WRONLY)
        ffd = os.open(self.fpath, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            for c in order:
                pos, blob, _per = self._build_piece(S, c, enc)
                if pos < job["A"] or pos + len(blob) > job["B"]:
                    raise RescueError("a rebuilt piece falls outside its stretch")
                with self._writing():
                    _pwrite_all(fd, blob, pos)
                    os.fdatasync(fd)
                    written.append((pos, pos + len(blob)))
                    self._list(ffd, job, written)
                index += sx.block_index(blob, pos)
            # 4. what changes outside the stretch: the picture at B, the cues
            index.sort()
            patches, cpatch, cue_rep = sx.end_patches(S, index)
        finally:
            os.close(fd)
            os.close(ffd)
        crc = S.orig.cues_crc if cpatch else None
        with self._cv:
            for p, _b in patches + cpatch:
                if any(x is not job and x["A"] <= p < x["B"] for x in self._jobs):
                    raise RescueError("a byte to patch lies in another rebuilt stretch")
        # every patched byte, and the whole cues body the new CRC covers, must be the original's
        # (local) first, or a later fill of its chunk would undo the patch
        spots = {k for p, _ in patches + cpatch for k in self._middle_chunks(p, p + 1)}
        if crc:
            spots |= self._middle_chunks(crc[0], crc[2])
        self._wait_local(job, spots)
        # the bytes under every patch, kept before the patch: the checks of the file read the stub
        # with these put back (the earliest stretch's where two patched one byte: the original)
        at = sorted({p for p, _ in patches + cpatch} | (set(range(crc[0], crc[1])) if crc else set()))
        undo = []
        with open(self.stub, "rb") as f:
            for p in at:
                f.seek(p)
                undo.append([p, f.read(1)[0]])
        with self._writing():
            with self._cv:
                job["undo"], job["seq"] = undo, 1 + max(x["seq"] for x in self._jobs)
            self._save(remote)
            sx.write_patches(self.stub, patches + cpatch)
            if crc:
                sx.write_patches(self.stub, sx.crc_patch(self.stub, crc))
            _fsync_path(self.stub)
        wall = time.monotonic() - t0
        with self._writing():
            with self._cv:
                job["state"] = "applied"
                self.report.append({"A": job["A"], "B": job["B"], "seconds": round(S.gap_s, 1),
                                    "wall_s": round(wall, 1), "encoder": enc,
                                    "x_realtime": round(S.gap_s / wall, 2) if wall else None,
                                    "cues": cue_rep, "loses": sorted({x for t in S.strat.values()
                                                                      for x in t.get("loses", [])})})
                self._cv.notify_all()
            self._save(remote)
        shutil.rmtree(os.path.join(self.work, "work"), ignore_errors=True)

    def _build_piece(self, S, c, enc):
        """piece c; a GPU encode that fails is tried again a little later (Plex may hold all of the
        shared GPU's encode sessions for a moment), and the stretch gives up only after that"""
        for i in range(GPU_TRIES):
            try:
                return self._build(S, c)
            except sx.ToolError:
                if not enc.endswith("_nvenc") or i == GPU_TRIES - 1:
                    raise
                log.info("live stitch of %s: GPU encode failed, again in %.0f s", self.id[:8], GPU_WAIT_S)
                if self._stop.wait(GPU_WAIT_S):
                    raise _Stopped() from None
        raise AssertionError("unreachable")

    def _edges(self, job, undo) -> list:
        """[lo, hi, blake3] of the original bytes beside the stretch in the chunks it shares with
        them (local now: seams, or chunks the fill checked), for the promote's check of the file"""
        out = []
        A, B = job["A"], job["B"]
        with open(self.stub, "rb") as f:
            for k in self._chunks(A, B):
                lo = self.start + k * self.cs
                hi = min(lo + self.cs, self.end)
                for p, q in ((lo, min(hi, A)), (max(lo, B), hi)):
                    if p < q:
                        f.seek(p)
                        data = f.read(q - p)
                        if len(data) != q - p:
                            raise RescueError("short read beside the stretch")
                        out.append([p, q, blake3.blake3(put_back(data, p, undo)).hexdigest()])
        return out

    def _wait_local(self, job, chunks):
        """wait until these chunks (outside the stretch) are local"""
        with self._cv:
            chunks = set(chunks) - job["interior"]
            job["need"] |= chunks
            while True:
                if any(k in x["interior"] for x in self._jobs if x is not job and x["state"] != "applied"
                       for k in chunks):
                    raise RescueError("a byte to patch lies in a stretch still to rebuild")
                if not chunks - self._local:
                    return
                if self._stop.is_set():
                    raise _Stopped()
                self._cv.wait(1.0)

    def _list(self, ffd, job, written):
        """list the interior chunks whose bytes in the stretch are all written (the rest of an
        interior chunk is a local seam)"""
        spans = sorted(written)
        new = []
        with self._cv:
            for k in job["interior"] | job["dead"]:
                if k in self._fin:
                    continue
                lo = self.start + k * self.cs
                hi = min(lo + self.cs, self.end)
                lo, hi = max(lo, job["A"]), min(hi, job["B"])
                if _covered(spans, lo, hi):
                    new.append(k)
        for k in sorted(new):
            os.write(ffd, f"{self.start + k * self.cs}\n".encode())
        with self._cv:
            self._fin |= set(new)
            self._cv.notify_all()

    def _source(self):
        if self._src is None:
            t0 = time.monotonic()
            if self._src_remote:  # resume: the same release, or another one when it is gone
                reader, remote = self._pick(remote=self._src_remote)
            else:
                reader, remote = self._pick()
            size = int(reader.size(remote))
            log.info("live stitch of %s: the release to rebuild from is ready in %.0f s", self.id[:8],
                     time.monotonic() - t0)
            with self._writing():
                self._serve = _Serve(reader, remote, size, self.work)
                self._src = (reader, remote)
        return self._src

    def _save(self, remote):
        with self._cv:
            body = {"id": self.id, "remote": remote,
                    "jobs": [_job_record(j) for j in self._jobs if j["state"] in ("building", "applied")],
                    "report": list(self.report)}
        os.makedirs(self.work, exist_ok=True)
        tmp = os.path.join(self.work, STATE + ".tmp")
        with open(tmp, "w") as f:
            json.dump(body, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, os.path.join(self.work, STATE))
        dfd = os.open(self.work, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


def _among(j, group) -> bool:
    return any(j is g for g in group)


def _job_record(j) -> dict:
    return {"A": j["A"], "B": j["B"], "nb": list(j["nb"]), "t": list(j["t"]), "state": j["state"],
            "interior": sorted(j["interior"]), "need": sorted(j["need"]), "dead": sorted(j["dead"]),
            "chunks": sorted(j["chunks"]), "undo": j["undo"], "seq": j["seq"], "edges": j["edges"]}


def _job_from(r) -> dict:
    if r["state"] not in ("building", "applied"):
        raise ValueError(f"state {r['state']!r}")
    return {"A": int(r["A"]), "B": int(r["B"]), "nb": tuple(int(x) for x in r["nb"]),
            "t": tuple(float(x) for x in r["t"]), "state": r["state"],
            "interior": {int(k) for k in r["interior"]}, "need": {int(k) for k in r["need"]},
            "dead": {int(k) for k in r.get("dead") or []}, "chunks": {int(k) for k in r["chunks"]},
            "undo": [[int(p), int(b)] for p, b in r.get("undo") or []], "seq": int(r.get("seq") or 0),
            "edges": [[int(p), int(q), str(h)] for p, q, h in r.get("edges") or []]}


def _first_wins(jobs) -> list:
    """[(position, original byte)]: where two stretches patched one byte, the earlier one's undo
    holds the original"""
    seen: dict = {}
    for j in sorted((j for j in jobs if j.get("undo")), key=lambda j: int(j.get("seq") or 0)):
        for p, b in j["undo"]:
            seen.setdefault(int(p), int(b))
    return sorted(seen.items())


def put_back(b: bytes, pos: int, undo) -> bytes:
    """b (read at pos) with the undo bytes that fall in it put back. undo: sorted, one per position"""
    i = bisect.bisect_left(undo, (pos, -1))
    if i >= len(undo) or undo[i][0] >= pos + len(b):
        return b
    out = bytearray(b)
    while i < len(undo) and undo[i][0] < pos + len(b):
        out[undo[i][0] - pos] = undo[i][1]
        i += 1
    return bytes(out)


def _pwrite_all(fd, data, pos):
    view, w = memoryview(data), 0
    while w < len(data):
        w += os.pwrite(fd, view[w:], pos + w)


def _covered(spans, lo, hi) -> bool:
    """[lo, hi) lies inside the union of the sorted spans"""
    at = lo
    for a, b in spans:
        if a > at:
            break
        at = max(at, b)
        if at >= hi:
            return True
    return at >= hi


def _fsync_path(path):
    fd = os.open(path, os.O_WRONLY)
    try:
        os.fdatasync(fd)
    finally:
        os.close(fd)
