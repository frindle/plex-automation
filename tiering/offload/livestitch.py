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
    idle(s)        wait up to s seconds for news
    close()

A stretch runs from the last video cue at or before the first dead chunk (A) to the first video
cue at or after the last one (B). Its clusters keep their places and sizes, so the bytes outside
[A, B) stay the original's. The rebuild reads the original for LOOK_BACK_S before A and
LOOK_AHEAD_S after B (to line the replacement up), so those chunks are fetched first.

The record of a rebuild (<work>/state.json, beside the stub) is written before the first
rebuilt byte. A promote that restarts finishes the same rebuild instead of mixing original and
rebuilt bytes, and the promote's sha256 step knows the file is meant to differ.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import quote

from . import stitch as sx

log = logging.getLogger("tiering.livestitch")

LOOK_BACK_S = 95.0  # the plan lines audio up over 90 s before A
LOOK_AHEAD_S = 30.0  # and over 20 s after B
MAX_GAP_S = 900.0  # more damage than this: the whole-file switch instead
MAX_JOBS = 4  # separate stretches in one file
SERVE_PIECE = 4 << 20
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
    """[(position, original byte)] under the patches of every stretch of this stub"""
    s = load_state(stub, id)
    return [(int(p), int(b)) for j in (s or {}).get("jobs") or [] for p, b in j.get("undo") or []]


def drop(stub, id) -> None:
    shutil.rmtree(work_dir(stub, id), ignore_errors=True)


_ENC_CACHE: dict = {}


def pick_encoder(codec: str, run=subprocess.run) -> tuple:
    """(encoder, preset): the GPU's when ffmpeg can open it, else the CPU's at a fast preset."""
    hevc = codec == "V_MPEGH/ISO/HEVC"
    if codec not in _ENC_CACHE:
        gpu = "hevc_nvenc" if hevc else "h264_nvenc"
        try:
            ok = run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=s=256x144:d=0.2",
                      "-c:v", gpu, "-f", "null", "-"], capture_output=True, timeout=30).returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        _ENC_CACHE[codec] = (gpu, None) if ok else (("libx265", "veryfast") if hevc else ("libx264", "veryfast"))
    return _ENC_CACHE[codec]


class _Serve:
    """The replacement, served read-only on 127.0.0.1 under a random path, so ffmpeg reads it
    with Range requests and never sees a credential."""

    def __init__(self, reader, remote, size):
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
                        n = min(SERVE_PIECE, hi - pos + 1)
                        data = reader.read_range(remote, pos, n)
                        if len(data) != n or ZERO_RUN in data:
                            log.warning("replacement read at %d is short or holds missing segments", pos)
                            return  # a cut answer: ffmpeg fails instead of taking zeros
                        self.wfile.write(data)
                        pos += n
                except (BrokenPipeError, ConnectionResetError):
                    pass  # ffmpeg seeks by dropping the connection
                except Exception as e:  # noqa: BLE001  # reader trouble ends this answer only
                    log.warning("replacement read at %d failed: %s", pos, type(e).__name__)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}{path}"
        threading.Thread(target=self.srv.serve_forever, name="stitch-serve", daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class Rescue:
    """See the module text. `pick()` -> (reader, remote path) of the release to rebuild from
    (it runs in the rescue's thread and may take minutes: search, import, probe). `want()` is the
    promote's player offset, for the build order."""

    def __init__(self, row, stub, fpath, chunk_size, n_chunks, pick, want=None, encoder=None,
                 plan=None, build=None):
        self.id, self.stub, self.fpath = row["id"], stub, fpath
        self.cs, self.n = chunk_size, n_chunks
        self.start, self.end = row["head_len"], row["size"] - row["tail_len"]
        self.size = row["size"]
        self.local_head = row.get("punch_lo") or self.start  # seams beside the head and tail are local
        self.local_tail = row.get("punch_hi") or self.end
        self._pick, self._want, self._enc = pick, want, encoder
        self._plan, self._build = plan or sx.plan, build or sx.build_chunk
        self.work = work_dir(stub, self.id)
        self._cv = threading.Condition()
        self._local: frozenset = frozenset()
        self._fin: set = set()
        self._jobs: list = []  # dicts: dead (chunk indexes), A, B, nb, interior, state
        self._err = None
        self._stop = threading.Event()
        self._thread = None
        self._serve = None
        self._src = None  # (reader, remote)
        self._cues = None
        self.report: list = []
        old = load_state(stub, self.id)
        if old and any(j.get("state") != "applied" for j in old.get("jobs") or []):
            # a promote that stopped mid-rebuild: the same stretches, from the same release
            self._src_remote = old.get("remote")
            for j in old["jobs"]:
                self._jobs.append(self._job_at(j["A"], j["B"], j.get("state") == "applied"))
                self._jobs[-1]["undo"] = j.get("undo") or []
            self._start()
        else:
            self._src_remote = None

    # ---- what the fill asks
    def take(self, idx) -> bool:
        with self._cv:
            if self._err is not None:
                return False
            off = self.start + idx * self.cs
            for j in self._jobs:
                if j["A"] is not None and j["A"] <= off < j["B"]:
                    j["dead"].add(idx)
                    return True
                if j["state"] == "wait" and j["nb"] and j["nb"][0] <= off < j["nb"][1]:
                    j["dead"].add(idx)  # inside a stretch's surroundings before it is planned: widen it
                    j["redo"] = True
                    self._cv.notify_all()
                    return True
            if len(self._jobs) >= MAX_JOBS:
                return False
            self._jobs.append({"dead": {idx}, "A": None, "B": None, "nb": None, "interior": set(),
                               "need": set(), "state": "wait", "redo": True})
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
        if self._thread is not None:
            self._thread.join(timeout=5)
        if self._serve is not None:
            self._serve.close()
            self._serve = None

    # ---- the rebuild
    def _start(self):
        with self._cv:
            if self._thread is not None:
                return
            self._thread = threading.Thread(target=self._main, name=f"stitch-{self.id[:8]}", daemon=True)
        self._thread.start()

    def _main(self):
        try:
            while not self._stop.is_set():
                with self._cv:
                    job = next((j for j in self._jobs if j["state"] != "applied"), None)
                    if job is None:
                        self._cv.wait(1.0)
                        continue
                self._one(job)
        except Exception as e:  # noqa: BLE001  # any fault: the fill fails the file as before
            log.warning("live stitch of %s gave up: %s: %s", self.id[:8], type(e).__name__, e)
            with self._cv:
                self._err = e
                self._cv.notify_all()

    def _vcues(self):
        if self._cues is None:
            m = sx.open_layout(self.stub)
            self._cues = [(t, p) for t, p in m.vcues()]
            self._scale = m.scale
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

    def _job_at(self, A, B, done=False) -> dict:
        cues = self._vcues()
        s = self._scale / 1e9
        ta = next(t for t, p in cues if p == A)
        tb = next(t for t, p in cues if p == B)
        before = [p for t, p in cues if t * s <= ta * s - LOOK_BACK_S]
        nb_lo = before[-1] if before else cues[0][1]
        after = [p for t, p in cues if t * s >= tb * s + LOOK_AHEAD_S]
        nb_hi = after[0] if after else self.size
        interior = {k for k in self._chunks(A, B)
                    if self.start + k * self.cs >= A and min(self.start + (k + 1) * self.cs, self.end) <= B}
        need = (self._middle_chunks(nb_lo, A) | self._middle_chunks(B, nb_hi)) - interior
        return {"dead": set(), "A": A, "B": B, "nb": (nb_lo, nb_hi), "interior": interior, "need": need,
                "state": "applied" if done else "wait", "redo": False, "t": (ta * s, tb * s)}

    def _range(self, job):
        """A and B around the job's dead chunks"""
        cues = self._vcues()
        lo = self.start + min(job["dead"]) * self.cs
        hi = min(self.start + (max(job["dead"]) + 1) * self.cs, self.end)
        a = [p for _t, p in cues if p <= lo]
        b = [p for _t, p in cues if p >= hi]
        if not a or not b:
            raise RescueError("the lost stretch has no video cue on both sides")
        j = self._job_at(a[-1], b[0])
        if j["t"][1] - j["t"][0] > MAX_GAP_S:
            raise RescueError("the lost stretch is %.0f s long; switching the whole file instead" % (
                j["t"][1] - j["t"][0]))
        return j

    def _one(self, job):
        # 1. the stretch, widened while dead chunks turn up in its surroundings
        while True:
            with self._cv:
                if job["redo"] and job["dead"]:
                    job.update({k: v for k, v in self._range(job).items() if k != "dead"})
                    job["redo"] = False
                missing = job["need"] - self._local
                if not missing and not job["redo"]:
                    break
                if self._stop.is_set():
                    return
                self._cv.wait(1.0)
        # 2. the release to rebuild from (one for every stretch of this file), and the plan
        reader, remote = self._source()
        if job.get("undo"):
            # a rebuild that stopped while patching: the bytes outside the stretch go back to the
            # original's first, so the plan reads the cues and the picture at B as they were
            sx.write_patches(self.stub, [(p, b) for p, b in job["undo"]])
            _fsync_path(self.stub)
            with self._cv:
                job["undo"] = []
        if self._enc:
            enc, preset = self._enc
        else:
            m = sx.open_layout(self.stub)
            enc, preset = pick_encoder(m.tracks[m.vtrack]["codec"])
        a = SimpleNamespace(orig=self.stub, repl=self._serve.url, lost=True, synth_lost=False, synth_shift=None,
                            synth_copy=False, t0=None, len=None, at=job["A"], to=job["B"], video_encoder=enc,
                            video_preset=preset, out=self.work)
        os.makedirs(os.path.join(self.work, "work"), exist_ok=True)
        rep: dict = {}
        t0 = time.monotonic()
        S = self._plan(a, rep, os.path.join(self.work, "work"))  # may refuse: nothing written yet
        S.placed_v = []
        # 3. the record first: from here on the stub holds rebuilt bytes
        with self._cv:
            job["state"] = "building"
        self._save(remote)
        # 4. the chunks, from the player's place on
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
                if self._stop.is_set():
                    return
                pos, blob, _per = self._build(S, c)
                _pwrite_all(fd, blob, pos)
                os.fdatasync(fd)
                index += sx.block_index(blob, pos)
                written.append((pos, pos + len(blob)))
                self._list(ffd, job, written)
            # 5. what changes outside the stretch: the picture at B, the cues
            index.sort()
            patches, cpatch, cue_rep = sx.end_patches(S, index)
        finally:
            os.close(fd)
            os.close(ffd)
        # the patched bytes (the picture at B, the cues) must be the original's before they change, or a
        # later fill of their chunk would undo the patch
        spots = {p for p, _ in patches + cpatch}
        if cpatch and S.orig.cues_crc:
            spots |= {S.orig.cues_crc[1], S.orig.cues_crc[2] - 1}
        self._wait_local(job, {k for p in spots for k in self._middle_chunks(p, p + 1)})
        # the original bytes under every patch, kept before the patch: the checks of the file
        # (its ends, its chunks outside the stretches) read the stub with these put back
        at = sorted({p for p, _ in patches + cpatch} | (set(range(S.orig.cues_crc[0], S.orig.cues_crc[1]))
                                                         if cpatch and S.orig.cues_crc else set()))
        with open(self.stub, "rb") as f:
            undo = []
            for p in at:
                f.seek(p)
                undo.append([p, f.read(1)[0]])
        with self._cv:
            job["undo"] = undo
        self._save(remote)
        sx.write_patches(self.stub, patches + cpatch)
        if cpatch and S.orig.cues_crc:
            sx.write_patches(self.stub, sx.crc_patch(self.stub, S.orig.cues_crc))
        _fsync_path(self.stub)
        wall = time.monotonic() - t0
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

    def _wait_local(self, job, chunks):
        """wait until these chunks (outside every stretch) are local"""
        with self._cv:
            chunks = set(chunks) - set().union(*(j["interior"] for j in self._jobs))
            if any(k in j["dead"] for j in self._jobs for k in chunks):
                raise RescueError("a byte to patch lies in a lost chunk")
            job["need"] |= chunks
            while chunks - self._local:
                if self._stop.is_set():
                    raise RescueError("stopped")
                self._cv.wait(1.0)

    def _list(self, ffd, job, written):
        """list the interior chunks whose bytes are all written"""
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
            if self._src_remote:  # resume: the same release, or another one when it is gone
                reader, remote = self._pick(remote=self._src_remote)
            else:
                reader, remote = self._pick()
            size = int(reader.size(remote))
            self._serve = _Serve(reader, remote, size)
            self._src = (reader, remote)
        return self._src

    def _save(self, remote):
        with self._cv:
            body = {"id": self.id, "remote": remote,
                    "jobs": [{"A": j["A"], "B": j["B"], "state": j["state"], "undo": j.get("undo", [])}
                             for j in self._jobs if j["A"] is not None and j["state"] != "wait"],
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
