"""Live stitch: a watched promote meets a chunk that no copy of the upload can give (AltMount
answers with the wrong bytes after every re-read: the articles are gone). Instead of failing the
file and switching the player to another release, the stretch around the dead chunks is rebuilt
from that other release, in the original's own codec and byte layout (stitch.py), and written
into the stub in place. The player keeps reading the same file. It waits only if it reaches the
stretch before the rebuild does.

One Rescue per promote. The promote's fill loop (ops._fill_middle) calls:

    take(idx, rest=False)
                   chunk idx is unobtainable: True when the rescue writes it instead. `rest`: the
                   whole release is gone (the fill's probe says so), see below
    owned()        chunks the fill must not fetch or write (a rebuild writes them)
    needed()       chunks a rebuild needs local first (the original around the stretch)
    seen(done)     the chunks that are local now
    finished()     chunks a rebuild wrote and listed in the fill file
    pending()      a rebuild is under way (the fill does not end before it)
    error()        nothing is left to try (see _again): the fill fails the file as before, and
                   the whole file is switched after the stream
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

A stretch has no longest length: the plan makes what it needs block by block (stitch.AUX_BLOCK_S),
so its first piece does not wait for the rest. When the release is gone, take(idx, rest=True) makes
one stretch for idx and every chunk that is not local yet, from the video cue at or before the
first of them to the tail seam (punch_hi, a video cue: what the plan reads after B, the patch at B
and the cues are local). Stretches that wait inside it join it. Its limits:

  - A file without cue-aligned seams (no punch_lo / punch_hi) has chunks before its first and
    after its last video cue that no stretch can hold. The fill still fetches those, and the
    file fails as before when one is gone.
  - A stretch whose rebuild has begun stays as it is. The rest stretch takes only the chunks on
    idx's side of it, outside what it writes, reads and patches; a chunk that still touches it is
    refused as before.
  - Chunks that are local inside the rest stretch (the release died part way through the fill) are
    rebuilt with it. A reader inside them waits for the rebuild and reads on at the next rebuilt
    byte: one seam inside a cluster, as when two stretches become one.

No reader sees a chunk of a stretch before its rebuilt bytes are final. take() puts a `hold` line
in the fill file for every chunk that holds bytes of the stretch, and for the chunks the patch at B and
the cue patches land in; tierfs treats a held chunk as not listed and keeps a reader waiting at it
(it never reads the remote for it). An `open` line releases it: the rebuild writes the lines for a
chunk after the bytes are written and synced, and for the chunks of the late patches after the
patches. The fill lines are synced like the record.

The record of a rebuild (<work>/state.json; <work> lies on the SSD of the state DB, or beside the
stub when that has no room or the record of an older version lies there) is written before the first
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
import re
import secrets
import shutil
import statistics
import subprocess
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import quote

import blake3

from . import copied, pacing
from . import stitch as sx
from . import subkeep

log = logging.getLogger("tiering.livestitch")

LOOK_BACK_S = 95.0  # the plan lines audio up over 90 s before A
LOOK_AHEAD_S = 30.0  # and over 20 s after B
FIT_BEFORE_S = 25.0  # the donor fit reads the original this far before A (the quick alignment 22 s, the picture area 20 s)
MAX_JOBS = 4  # separate stretches in one file being rebuilt at once
ANSWERS_LEN = 64 * 1024  # read of the replacement to see whether it answers (Rescue.answers): one article or two
WIDEN_S = 30.0  # a stretch whose end picture cannot be joined (open GOP) ends at a later cue, this far at most
PICK_TRIES = 6  # picks of a release that fail in a row (the first pick, _first_source) before the error stands
GIVE_UP_S = 3600.0  # a stretch that has found no way for this long (no release left, or the host cannot encode) fails
HOLD_PAUSES = (30.0, 60.0, 120.0, 300.0)  # between rounds once every release was tried or the host cannot encode: at most 12 rounds an hour
FAILURES_KEPT = 24  # why-lines of the tries kept for the alert
RETRY_PAUSES = (10.0, 30.0)  # a stretch whose build failed is tried again with the same release after each
PROGRESS_S = 60.0  # a rebuild that builds pieces for minutes says how far it is at least this often
LIVE_LEAD_S = 30.0  # one CHUNK_S of built picture kept ahead of the viewer, taken as playing at 1x from when they waited: pessimistic, real playback starts later and players read ahead
SERVE_PIECE = 4 << 20
SERVE_AHEAD = 8  # pieces read at once ahead of the reader
SERVE_KEEP = 16 << 30  # most bytes of the replacement kept on disk during one rebuild
SLOW_READ_S = 5.0  # a read of one piece of the release slower than this is counted
SLOW_PIECE_S = 8.0  # a piece slower than this and than twice the usual says why in the log
SERVE_BAD_S = 60.0  # a piece that came back cut is not read ahead again for this long
ZERO_RUN = bytes(64 * 1024)  # AltMount zero-fills a segment it could not fetch
FETCH_PAUSES = (1.0, 3.0)  # a piece that came back cut or zero-filled is read again after each of these
WORK_MARGIN = 2 << 30  # free space the rebuild's own files (ffmpeg's pieces) need beyond the fill
STATE = "state.json"
SSD_RESERVE = 200 << 30  # free space the state SSD keeps for the server's containers: a rebuild never takes it


def _carry_fit(new, olds) -> None:
    """a stretch cut again or widened keeps the early donor fit it began: the fit does not depend on B"""
    for j in olds:
        if "fit_pre" in j and j["A"] == new["A"]:
            new["fit_pre"] = j["fit_pre"]


class RescueError(Exception):
    pass


class _NoGpu(RescueError):
    """no GPU encoder opened at this look and the CPU may not encode video: the rebuild holds and
    looks again (_machine)"""


class _NoChip(RescueError):
    """the built-in video chip is not there (or the named node is another device's): no release changes that and
    waiting an hour does not either, so the rebuild ends at once and the next way is tried"""


class _NoRelease(Exception):
    """the pick found no release to rebuild from at this ask: it is asked again (_first_source, _again)"""


def _ssd_base() -> str | None:
    db = os.environ.get("TIERING_DB")
    return os.path.join(os.path.dirname(os.path.abspath(db)), "stitch-work") if db else None


def _on_ssd(path) -> bool:
    b = _ssd_base()
    return b is not None and os.path.abspath(path).startswith(b + os.sep)


def work_dir(stub, id) -> str:
    """The rebuild folder: where a record already lies (the newest, were there two), else the state SSD
    when it has room above its reserve (the record's save waits on this disk), else beside the stub.
    Only a folder without a record is a free choice, so every call finds an existing record."""
    old = os.path.join(os.path.dirname(stub) or ".", f".stitch-{id}")
    base = _ssd_base()
    if base is None:
        return old
    new = os.path.join(base, id)
    found = []
    for d in (new, old):
        try:  # any other error raises: a record that cannot be looked at is not "none"
            found.append((os.stat(os.path.join(d, STATE)).st_mtime, d))
        except (FileNotFoundError, NotADirectoryError):
            pass
    if found:
        return max(found)[1]
    try:
        return new if shutil.disk_usage(os.path.dirname(base)).free - SSD_RESERVE >= WORK_MARGIN + SERVE_KEEP else old
    except OSError:
        return old


def load_state(stub, id) -> dict | None:
    """The rebuild record of this stub, or None when it has none. One that is there and cannot be read
    now (EIO, no descriptor free) raises: it is the only copy of the bytes under the patches, and "none"
    would have the caller drop it (revert) or write a new one over it (Rescue); the promote tries again."""
    try:
        with open(os.path.join(work_dir(stub, id), STATE)) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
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


def patched(stub, id) -> list:
    """[[lo, hi)] that hold every byte of `undo` (the cues, the picture and the sound beside a stretch)"""
    return _merged((p, p + (1 << 16)) for p, _b in undo(stub, id))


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
    shutil.rmtree(os.path.join(os.path.dirname(stub) or ".", f".stitch-{id}"), ignore_errors=True)
    if _ssd_base():
        shutil.rmtree(os.path.join(_ssd_base(), id), ignore_errors=True)


_ENC_CACHE: dict = {}  # codec -> (monotonic time, (encoder, preset))
ENC_RECHECK_S = 60.0  # the GPU is shared (Plex transcodes on it too): look again this often
_ENC_LOCK = threading.Lock()
GPU_TRIES = 3  # a GPU encode of a piece that fails is tried this many times in all,
GPU_WAIT_S = 5.0  # this far apart (a busy GPU frees its encode sessions as transcodes end)
HEVC = "V_MPEGH/ISO/HEVC"
# An HEVC picture up to this size is rebuilt by libx265 with the original's SPS (stitch.share_sps): Plex's
# GPU transcode stops at an SPS that changes mid-stream (exit 218 in a live test, 12-12), and the GPU's
# encoder cannot write the original's. Its intervals encode side by side (stitch.enc_intervals): about
# 3x realtime at 1080p, 1.15x at 2160p on the host with Plex idle (12-13). Up to DCI 4K.
X265_LIVE_MAX_PX = 4096 * 2160
X265_LIVE_PRESET = "superfast"  # 0.93x realtime per encode, ultrafast 1.10x (12-13): the better picture


_GPUS: dict = {}  # codec -> every GPU encoder that opened at the last look, fastest first


def open_gpus(codec: str) -> tuple:
    return _GPUS.get(codec, ())


def pick_encoder(codec: str, run=subprocess.run, now=time.monotonic) -> tuple:
    """(encoder, preset): the GPU's when ffmpeg can open it now, else the CPU's at a fast preset
    (only with TIERING_CPU_ENCODE=1; else RescueError)."""
    hevc = codec == "V_MPEGH/ISO/HEVC"
    fam = "av1" if codec == "V_AV1" else "mpeg2" if codec == "V_MPEG2" else "vp9" if codec == "V_VP9" else "hevc" if hevc else "h264"
    with _ENC_LOCK:  # a prewarm() under way: wait for its answer, not a second probe
        hit = _pick_locked(codec, fam, hevc, run, now)
    enc = hit[1][0]
    if not enc or (sx.is_cpu_enc(enc) and not sx.cpu_encode()):
        raise _NoGpu("no GPU encoder opens and " + sx.CPU_OFF)
    return hit[1]


def _pick_locked(codec, fam, hevc, run, now):
    hit = _ENC_CACHE.get(codec)
    # "none opens" is not kept as long: one probe that failed on the busy GPU would refuse every rebuild for a minute
    if hit is None or now() - hit[0] >= (ENC_RECHECK_S if hit[1][0] else GPU_WAIT_S):
        try:
            gpus = [(fam + "_qsv", sx.qsv_device_args(), ["-pix_fmt", "nv12"])] if sx.qsv_on() else []  # the only encoder there is
        except sx.NoIntelChip as e:
            sx.chip_alert(e)
            raise _NoChip("no video rebuild is possible: " + str(e)) from None
        found, opened = None, []
        # the fastest first; the one that keeps the original's SPS is found in share_sps (AV1: stitch.av1_fit,
        # which also picks libsvtav1's preset)
        for gpu, pre, post in gpus:
            try:
                ok = run(["ffmpeg", "-nostdin", "-v", "error"] + pre + [
                    "-f", "lavfi", "-i", "color=s=256x144:d=0.2"] + post + [
                    "-c:v", gpu, "-f", "null", "-"], capture_output=True, timeout=30).returncode == 0
            except (OSError, subprocess.SubprocessError):
                ok = False
            if ok:
                found = found or gpu
                opened.append(gpu)
        _GPUS[codec] = tuple(opened)
        hit = _ENC_CACHE[codec] = (now(), (found, None) if found else ("libsvtav1", None) if fam == "av1" else (None, None) if fam == "vp9" else
                                   (("libx265", X265_LIVE_PRESET) if hevc else ("libx264", "veryfast")))
        if not found and (not sx.cpu_encode() or fam == "mpeg2"):  # MPEG-2 has no software path
            hit = _ENC_CACHE[codec] = (now(), (None, None))  # nothing the rule allows: the caller refuses
    return hit


def live_encoder(codec: str, w: int, h: int, pick=None) -> tuple:
    """(encoder, preset, encoder when the SPS cannot be kept) of a live rebuild: libx265 first for an
    HEVC picture up to X265_LIVE_MAX_PX, so the stretch keeps the original's SPS; the GPU's encoder when
    it cannot (the stretch then has its own sets either way) or for anything else, the CPU's without one.
    """
    enc, preset = (pick or pick_encoder)(codec)
    if codec == HEVC and w and h and w * h <= X265_LIVE_MAX_PX and sx.cpu_encode():
        return "libx265", X265_LIVE_PRESET, (enc if enc.endswith("_qsv") else None)
    return enc, preset, None


def _gop_text(g, fps):
    """the progress line's tail: an mp4's seconds a GOP (its own wall time, decode, encode), passes a GOP and the GOPs' speed"""
    if not g["gops"]:
        return ""
    return ", %d GOPs: %.1f s each (decode %.1f, encode %.1f), %.1f passes each, %.1fx real time a session" % (
        g["gops"], g["gop_s"] / g["gops"], g["dec_s"] / g["gops"], g["enc_s"] / g["gops"], g["passes"] / g["gops"],
        g["frames"] / max(g["gop_s"], 1e-9) / float(fps))


class _Pieces:
    """The replacement's bytes in SERVE_PIECE pieces, kept in a sparse file once fetched and
    fetched SERVE_AHEAD at a time ahead of the reader. The plan decodes the same minutes of the
    replacement several times; read from Usenet one 4 MiB request after another, a 2160p
    plan took 23 minutes in a live test while the viewer waited."""

    def __init__(self, reader, remote, size, path, floor=None):
        self.reader, self.remote, self.size, self.path = reader, remote, size, path
        self.floor = floor  # () -> bytes of the disk that must stay free; pieces are kept only above it
        self._gone = threading.Event()  # set by close(): a piece is not read again
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
        self.have: set[int] = set()
        self.kept = 0
        self.nokeep = False  # the disk refused a write: serve straight from the release
        self.holed = {}  # piece -> when it still came back short or zero-filled at its last try: the release misses data
        self.bad: dict[int, float] = {}  # piece -> when it last came back cut: not read ahead for SERVE_BAD_S
        self.lock = threading.Lock()
        self.busy: dict[int, list] = {}  # piece -> [Event, its bytes or None] while one thread fetches it
        self.stat = {"wait_s": 0.0, "slow": 0, "longest": 0.0}  # source-read timing, under self.lock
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

    def _room(self, n) -> bool:
        if self.floor is None:
            return True
        try:  # [(dir, free it must keep)]: the piece takes room on the first only
            return all(shutil.disk_usage(d).free - (n if i == 0 else 0) >= fl
                       for i, (d, fl) in enumerate(self.floor()))
        except OSError:
            return False

    def _fetch(self, k):
        """Piece k from the release, kept on disk; None when it is cut or holds zeros
        (AltMount zero-fills a segment it could not fetch). One bad read is not the answer: it is
        read again after each pause of FETCH_PAUSES (the fill reads the same release at the same time)."""
        for pause in (*FETCH_PAUSES, None):
            data = self._read_once(k)
            if data or pause is None or self._gone.wait(pause):
                break
        if data == b"" and pause is None:
            with self.lock:
                self.holed[k] = time.monotonic()
        return self._keep(k, data or None)

    def stats(self):
        """(seconds piece() callers waited on pieces not yet on disk, reads slower than SLOW_READ_S, longest read)"""
        with self.lock:
            return self.stat["wait_s"], self.stat["slow"], self.stat["longest"]

    def _read_once(self, k):
        """piece k, None when the read failed, b"" when the answer was short or holds missing segments"""
        n = self._len(k)
        t0 = time.monotonic()
        try:
            pacing.ask(n, True)  # a viewer waits for this piece: the viewers' line
            data = self.reader.read_range(self.remote, k * SERVE_PIECE, n)
        except Exception as e:  # noqa: BLE001  # the caller fails this answer only
            log.warning("replacement read of piece %d failed: %s", k, type(e).__name__)
            data = None
        dt = time.monotonic() - t0
        with self.lock:
            self.stat["slow"] += dt > SLOW_READ_S
            self.stat["longest"] = max(self.stat["longest"], dt)
        if data is not None and (len(data) != n or ZERO_RUN in data):
            log.warning("replacement read of piece %d is short or holds missing segments", k)
            data = b""
        return data

    def _keep(self, k, data):
        n = self._len(k)
        room = data is not None and self._room(n)
        with self.lock:
            if data is None:
                self.bad[k] = time.monotonic()
                return None
            self.bad.pop(k, None)
            self.holed.pop(k, None)
            keep = room and not self.nokeep and k not in self.have and self.kept + n <= SERVE_KEEP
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
        ahead = self._room(SERVE_PIECE)
        for j in range(k + 1, min(last, k + SERVE_AHEAD) + 1 if ahead else 0):
            with self.lock:
                if self.closed or self.nokeep or self.kept + SERVE_PIECE > SERVE_KEEP:
                    break  # what is read ahead would not be kept
                skip = j in self.have or j in self.busy or now - self.bad.get(j, -SERVE_BAD_S) < SERVE_BAD_S
            if not skip:
                with contextlib.suppress(RuntimeError):  # closed
                    self.pool.submit(self._get, j, False)
        with self.lock:
            cold = k not in self.have
        t0 = time.monotonic()
        try:
            return self._get(k)
        finally:
            if cold:
                with self.lock:
                    self.stat["wait_s"] += time.monotonic() - t0

    def close(self):
        self._gone.set()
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

    def __init__(self, reader, remote, size, cache_dir, floor=None):
        os.makedirs(cache_dir, exist_ok=True)
        pieces = self.pieces = _Pieces(reader, remote, size, os.path.join(cache_dir, "replacement.part"), floor)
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


class _GpuGaveUp(Exception):
    """the GPU could not encode a piece in GPU_TRIES tries: the stretch is planned again for the CPU;
    `why` is the last encode error"""

    def __init__(self, enc, why=""):
        super().__init__(enc)
        self.why = why


_DEVICE = re.compile(r"(?i)device failed|no capable device|OpenEncodeSession|out of memory|cannot allocate|"
                     r"temporarily unavailable|no such device|device or resource busy|too many (?:open )?(?:encode )?sessions")
_BAD_DATA = re.compile(r"(?i)invalid data found|error while decoding|moov atom not found|truncated|corrupt|"
                       r"frames still bigger than their slots")  # the last: every encode of these pictures ends the same
_BLOCK = "fails in its block"  # aux_block's: the release's sound, or a read of it that failed this once


def _blame(e) -> str:
    """who a failure is the fault of: "orig" (no other release helps), "donor" (the next release, at
    once: the same one fails the same way) or "machine" (the GPU or the host: another encoder, then
    wait and look again). "" when it is not known: the same release is tried again first."""
    if isinstance(e, sx.OrigRefuse):
        # CPU_OFF and no more: the file needs a software encode (its codec has no GPU encoder), which no wait
        # changes, so the viewer is not held an hour for it. With more text a GPU encoder did not open now
        return "machine" if sx.CPU_OFF in str(e) and str(e) != sx.CPU_OFF else "orig"
    if isinstance(e, (_NoGpu, _GpuGaveUp)):
        return "machine"
    if isinstance(e, sx.Refuse):
        return "donor"
    if isinstance(e, sx.ToolError):
        t = str(e)
        return "machine" if _DEVICE.search(t) else "donor" if _BAD_DATA.search(t) or _BLOCK in t else ""
    return ""


_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://\S+")
_IP = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_SECRET = re.compile(r"(?i)\b(?:api[-_ ]?key|token|passw(?:or)?d|secret|auth\w*)\b\s*[=:]\s*\S+|\bbearer\s+\S+")


def _why(e, n=400, tail=False) -> str:
    """an error's text for a log or an alert: no URL, address or token (paths and names may stay)"""
    t = " ".join(str(e).split())
    for rx, rep in ((_SECRET, "<secret>"), (_URL, "<url>"), (_IP, "<ip>")):
        t = rx.sub(rep, t)
    return t[-n:] if tail else t[:n]  # a tool's last words say why: tail


def _why_ends(e, n=200) -> str:
    """_why with a long text kept at both ends: a tool's first words are often a harmless warning, its last say why"""
    t = _why(e, 1 << 30)
    return t if len(t) <= 2 * n + 5 else t[:n] + " ... " + t[-n:]


class Rescue:
    """See the module text. `pick()` -> (reader, remote path) of the release to rebuild from
    (it runs in the rescue's thread and may take minutes: search, import, probe). `want()` is the
    promote's player offset, for the build order: the start of the chunk a player last waited at
    (tierfs sends it while a read waits and after a seek), or None. It stays when the player reads
    on, so it is where the viewer was, never ahead of them.

    A job is one stretch: dead (the chunks no copy gives), A and B (the video cues around them),
    nb (what its plan reads around it), interior (the chunks it writes whole), need (the chunks
    that must be local first), state (wait, planning, building, applied), undo (the bytes under
    its patches before it patched, seq the order it patched in) and edges (blake3 of the original bytes beside the stretch in the
    chunks it shares with them). take() makes and widens the stretches in the fill's thread; the
    rescue's thread rebuilds one ready stretch at a time. Two stretches that wait on each other
    are made one, so none waits for a chunk only a later one writes."""

    def __init__(self, row, stub, fpath, chunk_size, n_chunks, pick, want=None, encoder=None,
                 plan=None, build=None, on_error=None, on_take=None, on_hold=None, alone=None, pictures=copied.on):
        self.id, self.stub, self.fpath = row["id"], stub, fpath
        self.cs, self.n = chunk_size, n_chunks
        self.start, self.end = row["head_len"], row["size"] - row["tail_len"]
        self.size = row["size"]
        self.sha = row.get("sha256")
        self.local_head = row.get("punch_lo") or self.start  # seams beside the head and tail are local
        self.local_tail = row.get("punch_hi") or self.end
        self._pick, self._want, self._enc = pick, want, encoder
        self._on_error = on_error  # told why when the rebuild gives up (an alert), never raises into it
        self._on_take = on_take  # told once, in a thread of its own, when the first stretch is taken (an alert)
        self._alone = alone  # () -> nobody has the file open: a stretch may then take in whole bytes beside it (_move_out)
        self._pictures = pictures  # () -> may the release's own pictures be taken, without an encode (copied.py)
        self._on_hold = on_hold  # told at a stretch's first hold, once until it moves again (an alert)
        self._bad_enc: set = set()  # GPU encoders that failed this file: another of the family is tried
        self._told = False
        self._plan, self._build = plan or sx.plan, build or sx.build_chunk
        self.work = work_dir(stub, self.id)
        self._cv = threading.Condition()
        self._wlock = threading.Lock()  # held for every write to the stub, the fill file, the record
        self._local: frozenset = frozenset()
        self._synced: frozenset = frozenset()  # the local chunks whose bytes are on disk (a patch waits for these)
        self._fin: set = set()
        self._held: set = set()  # chunks this rescue holds in the fill file (under _wlock)
        self._cue_pos = None  # sorted video cue positions, for listable()
        self._jobs: list = []
        self._err = None
        self._stop = threading.Event()
        self._thread = None
        self._serve = None
        self._t0 = 0.0  # when the current try of a stretch or piece began (_holed)
        self._src = None  # (reader, remote)
        self._src_remote = None
        self._tried: list = []  # the releases (remote paths) given up on for this file
        self.failures: list = []  # why each try failed, for the alert when none is left
        self._cues = None
        self.sync_wait_s = 0.0  # seconds the fill loop was blocked on a sync (ops adds to it)
        self._ahead: dict = {}  # A -> the stretch the search of a lost run gave a start for, before it was taken (fit_ahead)
        self._scale = 1e9
        self.report: list = []
        old = load_state(stub, self.id)
        if old is None:
            self._sync_file()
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
        self._sync_file()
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
    def take(self, idx, rest=False, more=()) -> bool:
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
            new = None
            if rest:  # the release is gone: one stretch for all that is not local yet
                try:
                    new, group = self._group(self._rest(idx))
                except RescueError as e:
                    log.info("live stitch of %s: no stretch for the rest at chunk %d (%s); the chunk alone",
                             self.id[:8], idx, e)
            if new is None and more:  # the lost run around it (ops._dead_run): one stretch for all of it
                try:
                    new, group = self._group({idx} | (set(more) & self._rest(idx)))
                except RescueError as e:
                    log.info("live stitch of %s: no stretch for the run at chunk %d (%s); the chunk alone",
                             self.id[:8], idx, e)
            if new is None:
                try:
                    new, group = self._group({idx})
                except RescueError as e:
                    log.warning("live stitch of %s: chunk %d not taken: %s", self.id[:8], idx, e)
                    return False
            if not group and sum(j["state"] != "applied" for j in self._jobs) >= MAX_JOBS:  # done ones take no slot
                return False
            _carry_fit(new, group + list(self._ahead.values()))
            self._ahead = {a: x for a, x in self._ahead.items() if "fit_pre" in x}  # no fit started: no other A waits behind it
            self._jobs = [j for j in self._jobs if not _among(j, group)] + [new]
            tell, self._told = not self._told and self._on_take is not None, True
            if len(new["dead"]) > 1:
                log.info("live stitch of %s: a stretch of %.0f s for %d chunks", self.id[:8],
                         new["t"][1] - new["t"][0], len(new["dead"]))
            self._cv.notify_all()
        try:  # no reader may get a chunk of the stretch from now on, listed already or not
            with self._wlock:
                self._hold(new["chunks"])
        except OSError as e:
            with self._cv:
                self._err = RescueError(f"the fill file could not be written: {type(e).__name__}")
                self._cv.notify_all()
        if tell:  # an alert never holds up the fill
            threading.Thread(target=self._tell, name=f"stitch-told-{self.id[:8]}", daemon=True).start()
        self._start()
        return True

    def fit_ahead(self, k) -> None:
        """The search of a lost run found chunk k to be its lowest, with a chunk that read right below it: the
        stretch starts at A, though B is not known yet. Its donor fit does not depend on B, so _early starts it
        once the chunks before A are local. Nothing is taken, held, listed or recorded; take() adopts the fit
        for a stretch with the same A (_carry_fit), any other A is fitted afresh. Called from the search's thread."""
        try:
            self._vcues()
            with self._cv:
                if self._err is not None or self._stop.is_set():
                    return
                j = self._range({k})
                self._ahead.setdefault(j["A"], j)
                self._cv.notify_all()
            self._start()  # the worker picks the release and runs the fit; it takes no stretch by itself
        except Exception as e:  # noqa: BLE001  # the stretch is fitted when it is taken, as without this
            log.debug("fit ahead of %s: %s", self.id[:8], _why(e, 120))

    def _tell(self):
        try:
            self._on_take()
        except Exception as e:  # noqa: BLE001  # a lost alert never stops the rebuild
            log.warning("live stitch alert not sent: %s", type(e).__name__)

    def prewarm(self) -> None:
        """Someone watches: pick_encoder's GPU check (driver links, a probe encode per GPU: 5 s of the 30 s a
        player's read waited in the 12-21 f3 smoke, 2960) runs now, beside the fill's search for the gone
        stretch, and not after take(). Nothing else starts; a file that never loses a chunk only cost the probe."""
        if self._enc:
            return

        def go():
            try:
                m = sx.open_layout(self.stub)
                try:
                    codec = m.tracks[m.vtrack]["codec"]
                finally:
                    m.f.close()
                pick_encoder(codec)
            except Exception as e:  # noqa: BLE001  # the rebuild asks again itself and reports what it finds
                log.debug("encoder prewarm of %s: %s", self.id[:8], e)
        threading.Thread(target=go, name=f"encwarm-{self.id[:8]}", daemon=True).start()

    def warm(self) -> None:
        """A chunk came back wrong again while someone watches: the release to rebuild from is
        picked now, in the rescue's thread, while the fill still re-reads the chunk (about 45 s)
        and probes the release, so a stretch taken after that is planned at once. The pick takes
        a minute or more (search, article checks, imports). No stretch is made here: if the chunk
        reads right after all, nothing more happens, and the import goes with the promote's."""
        with self._cv:
            if self._err is not None or self._stop.is_set() or self._src is not None:
                return
        self._start()

    def answers(self) -> bool:
        """Can the release to rebuild from be read now? The fill asks before it gives up on a copy whose server
        fails: when this one does not read either, it is an outage. None picked yet: the pick starts, and no."""
        src = self._src
        if src is None:
            self.warm()
            return False
        try:
            size = int(src[0].size(src[1]))
            n = min(ANSWERS_LEN, size)
            got = src[0].read_range(src[1], secrets.randbelow(size - n + 1), n)  # anywhere: not from AltMount's cache
        except Exception:  # noqa: BLE001
            return False
        return len(got) == n and any(got)  # AltMount answers zeros for an article it did not get

    def listable(self, k, done) -> bool:
        """May the fill list chunk k? Only once the chunks through the one that holds the first video
        cue at or after its end are verified: a stretch that starts at a cue inside this chunk then
        takes the chunk first (take() holds it), and no reader has got its bytes of the stretch."""
        if self._cue_pos is None:
            try:
                self._cue_pos = sorted(p for _t, p in self._vcues())
            except Exception:  # noqa: BLE001  # no cues: nothing is held back (take() refuses as well)
                self._cue_pos = []
        end = self.start + (k + 1) * self.cs
        i = bisect.bisect_left(self._cue_pos, end)
        if i >= len(self._cue_pos) or end >= self.end:
            return True
        last = min(self.n - 1, (self._cue_pos[i] - self.start) // self.cs)
        return all(c in done for c in range(k + 1, last + 1))

    def owned(self) -> set:
        with self._cv:
            out = set()
            for j in self._jobs:
                out |= j["interior"] | j["dead"]
                if self._err is not None and j["state"] in ("building", "applied"):
                    # given up: the chunks it shares with the original hold rebuilt bytes that abandon() does
                    # not put back, so the fill keeps no line of theirs (ops gave_up)
                    out |= j["chunks"]
            return out - self._fin

    def needed(self) -> list:
        """the chunks just before A (nearest first) come first: the early donor fit and the plan's first reads use them;
        then those from B up, then the far look-back"""
        try:
            if self._jobs:  # asked on every pass of the fill, mostly with nothing lost
                self._vcues()  # a promote resumed from a record has none yet; read outside the lock
        except Exception:
            pass  # unreadable: the order just loses its near-first part
        with self._cv:
            rank = {}
            for j in self._jobs:
                if j["state"] != "applied":
                    near, b = self._near(j), (j["B"] - self.start) // self.cs
                    for k in j["need"] - self._local:
                        rank[k] = min(rank.get(k, (3, 0)), (0, k) if k in near else (1, k) if k >= b else (2, -k))
            return sorted(rank, key=rank.get)

    def _near(self, job) -> set:
        """the chunks of the original that the donor fit reads: the FIT_BEFORE_S before A (under _cv)"""
        s = self._scale / 1e9
        lo = next((p for t, p in reversed(self._cues or ()) if t * s <= job["t"][0] - FIT_BEFORE_S), 0)
        return self._middle_chunks(lo, job["A"]) - job["interior"]

    def seen(self, done, synced=None) -> None:
        """`done`: the chunks local now (in the page cache at least); `synced`: those a sync made durable"""
        with self._cv:
            self._local = frozenset(done)
            self._synced = self._local if synced is None else frozenset(synced)
            self._cv.notify_all()

    def finished(self) -> set:
        with self._cv:
            # with the chunks a begun stretch shares with original bytes: rebuilt bytes are in them too, and
            # the fill takes this set and owned() for the chunks whose lines go when the rebuild gives up
            # (one kept failed the whole file's hash after the refill). Local ones only: the fill counts
            # what it gets here as done
            shared = {k for j in self._jobs if j["state"] in ("building", "applied") for k in j["chunks"] - j["interior"]}
            return self._fin | (shared & self._local)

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

    _sitting = _give = False  # in a hold; told to end it with its error (both under _cv)

    def holding(self) -> bool:
        with self._cv:
            return self._sitting

    def give_way(self) -> None:
        """The torrent copy has the stretch: a hold ends now with the error it holds with. Nothing while it works."""
        with self._cv:
            self._give |= self._sitting
            self._cv.notify_all()

    def _sit(self, pause, e) -> None:
        with self._cv:
            self._sitting = True
            self._cv.wait_for(lambda: self._stop.is_set() or self._give, pause)
            self._sitting = False
        if self._stop.is_set():
            raise _Stopped() from None
        if self._give:
            raise e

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
        had = revert(self.stub, self.id)
        if not had:  # nothing was rebuilt: the original chunks under the holds are good
            try:
                self._open(sorted(self._held))
            except OSError:
                pass
        return had

    # ---- the fill file: hold and open lines (callers hold _wlock)
    def _foff(self, k) -> int:
        return self.start + k * self.cs

    def _fwrite(self, lines) -> None:
        """append lines to the fill file and sync them, as the record is"""
        fd = os.open(self.fpath, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, "".join(f"{ln}\n" for ln in lines).encode())
            os.fsync(fd)
        finally:
            os.close(fd)

    def _hold(self, ks) -> None:
        new = sorted(set(ks) - self._held)
        if new:
            self._fwrite([f"hold {self._foff(k)}" for k in new])
            self._held |= set(new)

    def _open(self, ks) -> None:
        ks = sorted(set(ks) & self._held)
        if ks:
            self._fwrite([f"open {self._foff(k)}" for k in ks])
            self._held -= set(ks)

    def _floor(self) -> list:
        """what the replacement cache leaves free: the fill's chunks still to come and the work files; on
        the state SSD the reserve of the SSD, and the fill's chunks still on the stub's own disk"""
        fill = max(0, self.n - len(self._local)) * self.cs
        if not _on_ssd(self.work):
            return [(self.work, fill + WORK_MARGIN)]
        return [(self.work, SSD_RESERVE + WORK_MARGIN), (os.path.dirname(self.stub) or ".", fill)]

    def _sync_file(self) -> None:
        """A promote that starts again: the fill file holds the chunks of the stretches still to be
        rebuilt and no others, and lists those of the stretches that are done (a power loss may have
        taken the last lines)."""
        listed, held = set(), set()
        try:
            with open(self.fpath, "rb") as f:
                raw = f.read()
        except FileNotFoundError:
            raw = b""
        except OSError as e:
            self._err = RescueError(f"the fill file is unreadable: {type(e).__name__}")
            return
        for ln in raw.split(b"\n")[:-1]:
            w = ln.split()
            try:
                if len(w) == 2 and w[0] == b"hold":
                    held.add(int(w[1]))
                elif len(w) == 2 and w[0] == b"open":
                    held.discard(int(w[1]))
                elif len(w) == 1:
                    listed.add(int(w[0]))
            except ValueError:
                continue
        want = {k for j in self._jobs if j["state"] != "applied" for k in j["chunks"] | j["late"]}
        want_off = {self._foff(k) for k in want}
        lines = [f"hold {o}" for o in sorted(want_off - held)] + [f"open {o}" for o in sorted(held - want_off)]
        lines += [str(self._foff(k)) for j in self._jobs if j["state"] == "applied"
                  for k in sorted(j["interior"] | j["dead"]) if self._foff(k) not in listed]
        self._held = want
        if lines:
            try:
                with self._wlock:
                    self._fwrite(lines)
            except OSError as e:
                self._err = RescueError(f"the fill file could not be written: {type(e).__name__}")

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
        return self._job_at(a[-1], b[0])

    def _group(self, dead) -> tuple:
        """(the stretch for these dead chunks, the waiting stretches it takes in). A stretch that
        cannot be rebuilt beside it joins it while it waits; one whose rebuild has begun cannot."""
        group, dead = [], set(dead)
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
        new["dead"] = dead
        return new, group

    def _rest(self, idx) -> set:
        """the dead chunks of a stretch for the rest of the file: idx and every chunk that is not
        local yet and lies between the first and the last video cue of the middle, on idx's side
        of each stretch whose rebuild has begun (outside what that one writes, reads and patches)"""
        k_lo, k_hi = 0, self.n - 1
        for j in self._jobs:
            if j["state"] != "wait":
                for r in j["chunks"] | j["need"] | j["late"]:
                    if r < idx:
                        k_lo = max(k_lo, r + 1)
                    elif r > idx:
                        k_hi = min(k_hi, r - 1)
        pos = [p for _t, p in self._cues if self.local_head <= p <= self.local_tail]
        dead = {idx}
        if pos:
            for k in range(k_lo, k_hi + 1):
                lo, hi = self._remote_part(k)
                if lo < hi and pos[0] <= lo and hi <= pos[-1] and k not in self._local:
                    dead.add(k)
        return dead

    def _next_end(self, job):
        """(byte, time) of the video cue a stretch that cannot end at B ends at next, or None: the first within WIDEN_S
        whose picture is not local yet or can be joined. A refused end costs a plan, and a viewer waits (12-31: 15 of
        them, 197 s). None can be joined, or they cannot be read: the next cue, as the plan has the last word."""
        cues = sorted((p, t) for t, p in self._cues if p > job["B"])
        tb0 = job.get("tb0", job["t"][1])  # WIDEN_S counts from the first end, not from the last widening
        near = [c for c in cues if c[1] * self._scale / 1e9 - tb0 <= WIDEN_S]
        try:
            m = sx.open_layout(self.stub)
            try:
                for c, after in zip(near, [*cues[1:], (self.size, 0)]):
                    if not self._middle_chunks(c[0], after[0]) <= self._local or not sx.join_why(m, c[0], og=True):
                        return c
            finally:
                m.f.close()
        except Exception as e:  # noqa: BLE001  # only a short cut: the plan refuses what it cannot join
            log.info("live stitch of %s: the ends after %d are tried one by one (%s)", self.id[:8], job["B"], type(e).__name__)
        return near[0] if near else None

    def _widen(self, job) -> bool:
        """The picture at the end of the stretch cannot be joined: B moves to a later video cue (_next_end), at
        most WIDEN_S on (its extra frames are rebuilt too), the stretch waits for the chunks around it
        again, and a stretch it now touches joins it. False: none is left, the refusal stands."""
        nxt = self._next_end(job)
        return self._move(job, job["A"], nxt and nxt[0], "the picture at its end cannot be joined")

    def _move_out(self, job, A, B):
        """The release's own pictures would fill a stretch with these ends, further out (copied.MoveEnds): it takes them when
        nobody has the file open. Its chunks are held first: one who came meanwhile may have read whole bytes beside
        the stretch, and reads on in them."""
        with self._writing():
            new = self._job_at(A, B)["chunks"] - self._held
            self._hold(new)
        if self._quiet() and self._move(job, A, B, "both files have a jump point there", was=(job["A"], job["B"])):
            return
        self._let_go(new)
        job["stay"] = True
        self._again_state(job)

    def _move_back(self, job) -> bool:
        """Its moved ends were for the release's own pictures, and those do not fit after all: what is whole beside the
        stretch stays as it is, and the stretch is planned with the ends it had."""
        if not self._move(job, *job["was"], "its pictures do not fit, or somebody came", stay=True, encode=self._src and self._src[1]):
            return False
        self._let_go(job["chunks"])
        return True

    def _let_go(self, ks):
        """open the chunks that no stretch still holds"""
        with self._writing():
            with self._cv:
                kept = {k for j in self._jobs if j["state"] != "applied" for k in j["chunks"] | j["late"]}
            self._open(set(ks) - kept)

    def _quiet(self) -> bool:
        """nobody watches the file or has it open; not sure counts as open"""
        try:
            return self._alone is not None and not (self._want and self._want() is not None) and bool(self._alone())
        except OSError:
            return False

    def _waits_in(self, job) -> bool:
        """a viewer waits at a chunk of the stretch. What they want is the chunk's start, which lies before A when A is inside it"""
        w = self._want() if self._want else None
        return w is not None and (w - self.start) // self.cs in job["chunks"]

    def _move(self, job, A, B, why, **kw) -> bool:
        """the stretch gets the ends A and B (B None: there is none), and what kw says; with kw it takes in no other stretch"""
        with self._cv:
            if job["state"] != "planning" or job.get("built") or self._stop.is_set():
                return False
            # B may move into the local tail: its bytes are on disk, and the patch at B already lands there
            # when B is the tail seam (a whole-loss stretch of an open-GOP file ends at a non-IDR there)
            if B is None:
                return False
            dead, group = set(job["dead"]), []
            while True:
                new = self._job_at(A, B)
                more = [j for j in self._jobs if j is not job and not _among(j, group) and self._tied(new, j)]
                if not more:
                    break
                if kw or any(j["state"] != "wait" for j in more):
                    return False
                group += more
                A, B = min([A] + [j["A"] for j in more]), max([B] + [j["B"] for j in more])
                for j in more:
                    dead |= j["dead"]
            new.update(kw, dead=dead, tb0=job.get("tb0", job["t"][1]))
            _carry_fit(new, [job])
            self._jobs = [j for j in self._jobs if j is not job and not _among(j, group)] + [new]
            log.info("live stitch of %s: %s; the stretch %d-%d is now %d-%d", self.id[:8], why, job["A"], job["B"], new["A"], new["B"])
            self._cv.notify_all()
        try:
            with self._wlock:
                self._hold(new["chunks"])
        except OSError as e:
            with self._cv:
                self._err = RescueError(f"the fill file could not be written: {type(e).__name__}")
                self._cv.notify_all()
        return True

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
                "chunks": set(self._chunks(A, B)), "late": set(), "state": "wait", "t": (ta, tb), "undo": [],
                "seq": 0, "edges": [], "born": time.monotonic(), "need0": len(need),
                "need_missing0": len(need - self._local)}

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

    def _early(self):
        """The donor fit of a waiting stretch starts once the chunks just before its A are here, beside the wait for
        the rest: the plan takes its answer when the same arguments come out (stitch.early_fit)."""
        with self._cv:
            serve = self._serve
            if serve is None or any(j.get("fit_pre") is not None and not j["fit_pre"].done()
                                    for j in self._jobs + list(self._ahead.values())):
                return  # one early fit at a time
            cand = [j for j in self._jobs if j["state"] == "wait" and "fit_pre" not in j and j["need"] - self._local
                    and not self._near(j) - self._local]
            w = self._want() if self._want else None
            j = next((j for j in cand if w is not None and j["A"] <= w < j["B"]), cand[0] if cand else None)
            if j is None:  # a start the search found, no stretch taken at it yet
                j = next((x for a, x in self._ahead.items() if "fit_pre" not in x and not any(y["A"] == a for y in self._jobs)
                          and not self._near(x) - self._local), None)
            jobs = [j] if j else []
            for j in jobs:
                j["fit_pre"] = Future()
                j["fit_pre"].key, j["fit_pre"].keyed = None, threading.Event()  # the plan waits for the key, then the end
                j["fit_pre"].aligned = threading.Event()  # and for the quick alignment, which find_offset takes

        def go(fut, url, cA, A):
            res = None
            try:
                if not self._stop.is_set():
                    t0 = time.monotonic()
                    log.info("early donor fit of %s starts at %d", self.id[:8], A)
                    res = sx.early_fit(self.stub, url, cA, A, fut)
                    log.info("early donor fit of %s ends after %.1f s", self.id[:8], time.monotonic() - t0)
                    if res and isinstance(res[1], sx.Refuse) and (self._cut_since(t0) or self._cut_since(t0, "holed")):
                        res = None  # refused over a cut read: the plan fits afresh
            except Exception as e:  # noqa: BLE001  # the plan then fits it itself
                log.info("early donor fit of %s not made: %s", self.id[:8], _why_ends(e, 150))
            finally:
                fut.aligned.set()  # also with none: find_offset then reads its own
                fut.keyed.set()  # also with no key: the plan then fits at once
                fut.set_result(res)  # also after a BaseException: the plan waits on it
        for j in jobs:
            threading.Thread(target=go, args=(j["fit_pre"], serve.url, j["t"][0], j["A"]), name=f"fit-{self.id[:8]}",
                             daemon=True).start()

    def _main(self):
        try:
            # the release to rebuild from first: its search, import and probe take minutes, and
            # the promote spends that time filling what the stretch reads around it (`need`)
            self._first_source()
            while not self._stop.is_set():
                self._early()
                w = self._want() if self._want else None  # the stretch a viewer waits at goes first
                with self._cv:
                    ready = [j for j in self._jobs if j["state"] in ("wait", "building")
                             and not j["need"] - self._local]
                    job = next((j for j in ready if w is not None and j["A"] <= w < j["B"]),
                               ready[0] if ready else None)
                    if job is None:
                        self._cv.wait(1.0)
                        continue
                    if not job.get("need_logged"):  # the wait for `need` is one of the live rebuild's unknowns
                        job["need_logged"] = True
                        log.info("live stitch of %s: stretch ready: need %d chunks, %d missing when taken, %.1f s after taken (the fill waited %.1f s on syncs so far)",
                                 self.id[:8], job.get("need0", -1), job.get("need_missing0", -1), time.monotonic() - job.get("born", time.monotonic()),
                                 self.sync_wait_s)
                    if job["state"] == "wait":
                        job["state"] = "planning"  # take() widens it no more
                self._t0 = time.monotonic()
                try:
                    self._one(job)
                except _GpuGaveUp as e:
                    # the GPU cannot encode this file now (its sessions are taken, or the format is
                    # not one it takes): the CPU encoder plans the stretch again only when the owner
                    # allowed it; else another GPU encoder, or the stretch waits for the host (_machine)
                    if not sx.cpu_encode():
                        self._machine(job, e)
                        continue
                    cpu = "libsvtav1" if "av1" in str(e) else "libx265" if "hevc" in str(e) else "libx264"
                    log.warning("live stitch of %s: the GPU encode failed (%s); the CPU (%s) takes over",
                                self.id[:8], e.why, cpu)
                    self._enc = (cpu, {"libx265": X265_LIVE_PRESET, "libx264": "veryfast"}.get(cpu))
                    self._again_state(job)
                except _NoGpu as e:
                    # the GPU is shared with Plex and a probe encode can fail under load: no other release
                    # changes that, so the same one waits and looks again; the viewer sees no error meanwhile
                    self._machine(job, e)
                except _Stopped:
                    raise
                except RescueError as e:
                    if self._src is not None or isinstance(e, _NoChip):
                        raise  # a fault of the stretch's layout, or of the host, which no release changes
                    # the pick after a release was given up on found none: the ones tried are asked again
                    self._again(job, e)
                except sx.JoinRefuse as e:
                    if not self._widen(job):
                        self._again(job, e)
                except copied.MoveEnds as e:
                    self._move_out(job, e.A, e.B)
                except copied.NotCopied as e:
                    log.info("live stitch of %s: %s: planned again for an encode", self.id[:8], e)
                    job["encode"] = self._src[1]
                    self._again_state(job)
                except Exception as e:  # noqa: BLE001  # the next thing to try, or the error stands
                    if self._stop.is_set():
                        raise _Stopped() from None
                    self._again(job, e)
        except _Stopped:
            pass
        except Exception as e:  # noqa: BLE001  # any fault: the fill fails the file as before
            if self._stop.is_set():
                return  # closed under a step (its server went, ffmpeg failed): not a failure
            with self._cv:
                early = not self._jobs
                if early:  # a pick started early (warm) and no stretch was taken: a take() picks again
                    self._thread = None
                else:
                    self._err = e
                    self._cv.notify_all()
            if early:
                log.warning("live stitch of %s: the early pick found no release (%s: %s); a stretch taken "
                            "later picks again", self.id[:8], type(e).__name__, str(e)[:200])
                return
            log.warning("live stitch of %s gave up: %s: %s", self.id[:8], type(e).__name__, e)
            if self._on_error is not None and not self._give:  # handed over, not failed: no alert
                try:
                    self._on_error(e)
                except Exception as e2:  # noqa: BLE001  # a lost alert never hides the failure
                    log.warning("live stitch alert not sent: %s", type(e2).__name__)

    def _one(self, job):
        self._S = None
        try:
            self._one_run(job)
        finally:
            sx.release(self._S)  # the plan's open files, whichever way the rebuild ended
            self._S = None

    def _one_run(self, job):
        # 1. the release to rebuild from (one for every stretch of this file)
        pre, t_pre = {}, time.monotonic()  # seconds of the setup before the plan, in the planned line

        def lap(k):
            nonlocal t_pre
            now = time.monotonic()
            pre[k], t_pre = pre.get(k, 0.0) + now - t_pre, now
        if "was" in job and not self._quiet() and self._move_back(job):  # somebody came after the move: they wait for no longer stretch
            return
        _reader, remote = self._source()
        lap("source")
        # once a piece is written, only the release it is from may go on with its own pictures
        pictures = self._pictures() and job.get("encode") != remote and (not (job.get("built") or job.get("resumed")) or (job.get("built_copy"), job.get("built_by")) == (copied.ENC, remote))
        if self._enc:
            (enc, preset), unshared, gpus, no_enc = self._enc, None, (), None
        else:
            m = sx.open_layout(self.stub)
            try:
                vt, no_enc = m.tracks[m.vtrack], None
                enc, preset, unshared = live_encoder(vt["codec"], vt.get("w"), vt.get("h"))
                gpus = open_gpus(vt["codec"])
            except (_NoGpu, _NoChip) as e:
                if not pictures:
                    raise
                enc, preset, unshared, gpus, no_enc = "", None, None, (), e  # the release's own pictures need none: the plan says if they fit
            finally:
                m.f.close()
            lap("enc")
        try:  # the original's subtitle packets of the stretch, kept at offload (picture ones cannot be remade)
            subs = subkeep.load(subkeep.path_for(self.stub, self.id), job["A"], job["B"], self.sha)
        except (OSError, ValueError) as e:
            log.warning("kept subtitles of %s unusable: %s", self.id[:8], e)
            subs = None
        try:  # the hashes of the stretch's audio units, kept at offload: they prove a donor's audio identical
            ahash = subkeep.load(subkeep.ahash_path(self.stub, self.id), job["A"], job["B"], self.sha)
        except (OSError, ValueError) as e:
            log.warning("kept audio hashes of %s unusable: %s", self.id[:8], e)
            ahash = None
        try:  # the original's own HDR10+ / Dolby Vision NALs of the stretch's pictures, kept at offload
            hdrm = subkeep.load(subkeep.hdrm_path(self.stub, self.id), job["A"], job["B"], self.sha)
        except (OSError, ValueError) as e:
            log.warning("kept HDR metadata of %s unusable: %s", self.id[:8], e)
            hdrm = None
        lap("subs")
        if not job.get("built"):  # a retry over written pieces keeps their cut; before that it follows the viewer
            want = self._want() if self._want else None
            job["ramp_at"] = want if want is not None and job["A"] <= want < job["B"] else None
        with self._cv:
            others = [x for x in self._jobs if x is not job]
            free = (max([x["B"] for x in others if x["B"] <= job["A"]], default=0),
                    min([x["A"] for x in others if x["A"] >= job["B"]], default=float("inf")))
        a = SimpleNamespace(free=free, orig=self.stub, repl=self._serve.url, lost=True, synth_lost=False, synth_shift=None,
                            synth_copy=False, t0=None, len=None, at=job["A"], to=job["B"], video_encoder=enc,
                            video_preset=preset, video_unshared=unshared,
                            video_gpus=gpus, out=self.work, subs=subs, ahash=ahash, hdrm=hdrm,
                            # pieces an earlier try encoded stay: the rest is encoded as well (a copied
                            # rest leaves the picture at B unpatched beside an encoded piece)
                            video_copy=not (job.get("built") and job.get("built_copy") is False),
                            ramp_at=job.get("ramp_at"), fit_pre=job.get("fit_pre"),
                            pictures=pictures, may_move=None, refused=None,
                            # a viewer waits in the stretch (no matter when no encoder is open: nothing would start sooner)
                            waits=None if no_enc else lambda: self._waits_in(job))
        if pictures and "was" not in job and not job.get("stay") and job["state"] == "planning" and self._quiet():
            a.may_move = max(free[0], self.local_head), min(free[1], self.local_tail)
        os.makedirs(os.path.join(self.work, "work"), exist_ok=True)
        t0, prep = time.monotonic(), {}
        try:
            S = self._plan(a, prep, os.path.join(self.work, "work"))  # may refuse: nothing written yet
        except sx.OrigRefuse:
            if no_enc:
                raise no_enc from None
            raise
        finally:
            if a.refused:  # a retry does not read its pictures again
                job["encode"] = remote
        self._S = S
        if "was" in job and getattr(S, "enc", None) != copied.ENC and self._move_back(job):
            return
        S.placed_v = []
        enc = getattr(S, "enc", None) or enc  # the plan hands a stretch that cannot keep the SPS to the GPU
        al = prep.get("align") or {}
        log.info("live stitch of %s: planned in %.0f s (%.0f s after the stretch was taken; %s; pre: %s; %s), %s", self.id[:8],
                 time.monotonic() - t0, t0 - job.get("born", t0),
                 " ".join("%s %s" % kv for kv in sorted((prep.get("plan_laps") or {}).items(), key=lambda kv: -kv[1])) or "no steps timed",  # slowest first: a cut line keeps them
                 " ".join("%s %.1f" % kv for kv in pre.items()),
                 "align %s conf %.2f reads %s" % (al["path"], al["confidence"], "/".join("%s%.1f" % (r[0][0], r[3]) for r in al["reads"]))
                 if al.get("reads") else "no align",
                 "; ".join("%s %s %s%s" % (t.get("type"), t.get("codec"), t.get("strategy"),
                                           " (%s)" % ", ".join(t["notes"]) if t.get("notes") else "")
                           for t in getattr(S, "strat", {}).values()) or "no tracks")
        with self._cv:
            for x in self._jobs:
                if x is not job and x["state"] == "applied" and any(job["A"] <= p < job["B"] for p, _b in x["undo"]):
                    raise RescueError("the stretch covers bytes another stretch patched")
            undo_all = self._undo_all()
        # settled before the record is written, which a restart goes by
        if job.get("built_n") != len(S.chunks):  # never expected: the cut of the stretch moved
            job["built"], job["built_n"] = {}, len(S.chunks)
        if copied.ENC in (enc, job.get("built_copy")):
            job["built"] = {}  # its pictures lean on those before them across a piece's end: all of one try, or none
        if not job["built"]:
            job["built_copy"] = enc if enc == copied.ENC else getattr(S, "copy_video", False)  # how the pieces this try writes are made (see the plan's video_copy)
            job["built_by"] = self._src[1]
        elif job["built_copy"] is False and getattr(S, "copy_video", False):  # never expected: the plan was told to encode
            raise sx.Refuse("the pieces written are encoded and this release's plan copies the picture")
        t_e = time.monotonic()
        edges = job["edges"] if job["state"] == "building" else self._edges(job, undo_all)
        late = self._late(S, job)
        first = None  # (piece, its thread, its result): with no piece written before, piece 0 is built beside the record
        if not job.get("built"):
            c0, box = self._next(S, job, list(range(len(S.chunks)))), {}
            S.refill_deadline = time.monotonic() + sx.chunk_play_s(S, c0) - LIVE_LEAD_S  # as the loop sets it for a piece

            def early_piece():
                t = time.monotonic()
                try:
                    box["got"] = self._build_piece(S, c0, enc)
                except BaseException as e:  # noqa: BLE001  # raised where the loop takes it, as a build there would
                    box["err"] = e
                box["took"] = time.monotonic() - t
            clk = getattr(S, "clock", None) or {}  # the counters and the clock as the build starts: its line reports from here
            first = (c0, threading.Thread(target=early_piece, name=f"first-{self.id[:8]}", daemon=True), box, time.monotonic(),
                     (clk.get("enc_wall", 0.0), clk.get("aux_wall", 0.0), self._src_stats()))
            first[1].start()
            threading.Thread(target=_presync, args=(self.stub,), name=f"presync-{self.id[:8]}", daemon=True).start()
        # 2. the record first: from here on the stub holds rebuilt bytes. The chunks of the stretch, and
        # those the patches at B and the cues land in, are held back from readers until they are final
        # (again, when the stretch is rebuilt a second time)
        t_r = time.monotonic()
        try:
            with self._writing():
                t_k = time.monotonic()
                with self._cv:
                    others = {k for x in self._jobs if x is not job and x["state"] != "applied"
                              for k in x["chunks"] | x["late"]}
                    stale = job["late"] - late - job["chunks"] - others  # an earlier try's, held for nothing now
                    job["edges"], job["late"], job["state"] = edges, late, "building"
                self._save(remote)
                t_s = time.monotonic()
                self._open(stale)
                self._hold(job["chunks"] | late)
            t_h = time.monotonic()
            self._void_after(S, job, remote)
        except BaseException:
            if first:
                first[1].join()  # a record that fails writes nothing, and no build runs on
            raise
        log.info("live stitch of %s: record: edges+late %.1f s, lock %.1f s, save %.1f s, hold %.1f s, void %.1f s", self.id[:8],
                 t_r - t_e, t_k - t_r, t_s - t_k, t_h - t_s, time.monotonic() - t_h)
        fd = None
        try:
            # 3. the chunks, the one a viewer waits at first. Pieces an earlier try wrote stay: each lies
            # between two of the original's cues (the same ones whatever the release or encoder), so the
            # rest joins them, and a viewer who read them reads on without a seam
            built = job["built"]  # piece index -> (position, length) of what an earlier try wrote
            index, written = [], []
            if built:
                with open(self.stub, "rb") as f:
                    for pos, n in sorted(built.values()):
                        f.seek(pos)
                        index += _index(S, f.read(n), pos)
                        written.append((pos, pos + n))
                with self._writing():
                    self._list(job, written)  # the step above held them again: readers have them back
            todo = [c for c in range(len(S.chunks)) if c not in built]
            fd = os.open(self.stub, os.O_WRONLY)
            t_log = time.monotonic()
            gop = {"gops": 0, "passes": 0, "gop_s": 0.0, "dec_s": 0.0, "enc_s": 0.0, "frames": 0}  # an mp4's per-GOP timings
            times, src0 = [], self._src_stats()  # this stretch's piece build seconds; the source's counters at the piece's start
            lead = None  # (t0, play built, the job's "at" it started for): the viewer's lead on the picture built
            while todo:
                c = self._next(S, job, todo)
                todo.remove(c)
                if not times and first is None:  # the first piece: the fill's backlog is flushed beside its build, so its own sync carries little else
                    threading.Thread(target=_presync, args=(self.stub,), name=f"presync-{self.id[:8]}", daemon=True).start()
                if lead is None or lead[2] != job.get("at"):
                    lead = (first[3] if first and first[0] == c else time.monotonic(), 0.0, job.get("at"))
                play = sx.chunk_play_s(S, c)
                S.refill_deadline = lead[0] + lead[1] + play - LIVE_LEAD_S  # once per piece: a retry gets less time, never more
                if time.monotonic() - t_log >= PROGRESS_S:  # an mp4 (every GOP in its slots, several passes) is slow: not silent
                    t_log = time.monotonic()
                    done = len(S.chunks) - len(todo) - 1
                    log.info("live stitch of %s: %d of %d pieces built, %.0f s of %.0f s in %.0f s of work%s", self.id[:8],
                             done, len(S.chunks), S.gap_s * done / len(S.chunks), S.gap_s, t_log - t0, _gop_text(gop, getattr(S, "fr_r", 24)))
                wait = 0.0
                if first and first[0] != c:
                    t_j = time.monotonic()
                    first[1].join()  # one build at a time: nothing on S is locked; the first piece keeps its result for its turn
                    wait = time.monotonic() - t_j
                t_p, enc0 = time.monotonic(), (getattr(S, "clock", None) or {}).get("enc_wall", 0.0)
                aux0 = (getattr(S, "clock", None) or {}).get("aux_wall", 0.0)
                src0 = self._src_stats()
                took = None
                if first and first[0] == c:  # built beside the record
                    t_p, (enc0, aux0, src0) = first[3], first[4]
                    t_j = time.monotonic()
                    first[1].join()
                    wait = time.monotonic() - t_j
                    took = first[2].get("took")
                    if "err" in first[2]:
                        raise first[2]["err"]
                    (pos, blob, per), first = first[2]["got"], None
                else:
                    pos, blob, per = self._build_piece(S, c, enc)
                t_b = time.monotonic()
                if took is None:
                    took = t_b - t_p
                self._slow_piece(S, c, took, times, src0)
                times.append(took)
                lead = (lead[0], lead[1] + play, lead[2])
                log.info("live stitch of %s: piece %d lead %.1f s", self.id[:8], c, lead[0] + lead[1] - t_b)
                for r in per if isinstance(per, list) else ():
                    if isinstance(r, dict) and "passes" in r and "wall_s" in r:
                        for k, v in (("gops", 1), ("passes", r["passes"]), ("gop_s", r["wall_s"]), ("dec_s", r.get("dec_s", 0)),
                                     ("enc_s", r.get("enc_s", 0)), ("frames", r.get("frames", 0))):
                            gop[k] += v
                if pos < job["A"] or pos + len(blob) > job["B"]:
                    raise RescueError("a rebuilt piece falls outside its stretch")
                t_l = time.monotonic()
                with self._writing():
                    t_k = time.monotonic()
                    _pwrite_all(fd, blob, pos)
                    t_s = time.monotonic()
                    os.fdatasync(fd)
                    t_y = time.monotonic()
                    written.append((pos, pos + len(blob)))
                    built[c] = (pos, len(blob))
                    job.pop("held_since", None)  # progress: GIVE_UP_S counts from the next failure
                    job["holds"] = 0
                    t_w = time.monotonic()
                    self._list(job, written)  # the bytes are on disk: now the chunks they complete
                log.info("live stitch of %s: piece %d: build %.1f s (encodes %.1f s, aux %.1f s, waited %.1f s at the join), write+list %.1f s (lock %.1f s, pwrite %.1f s, fdatasync %.1f s, list %.1f s), %.1f s, %d bytes",
                         self.id[:8], c, took, (getattr(S, "clock", None) or {}).get("enc_wall", 0.0) - enc0,
                         (getattr(S, "clock", None) or {}).get("aux_wall", 0.0) - aux0, wait,
                         time.monotonic() - t_b, t_k - t_l, t_s - t_k, t_y - t_s, time.monotonic() - t_w,
                         time.monotonic() - t_p, len(blob))
                index += _index(S, blob, pos)
            # 4. what changes outside the stretch: the picture at B, the cues
            index.sort()
            patches, cpatch, cue_rep = sx.end_patches(S, index)
        finally:
            if first:
                first[1].join()  # a stop or failure before its turn: no build runs on
            if fd is not None:
                os.close(fd)
        crc = S.orig.cues_crc if cpatch else None
        self._own(job, patches + cpatch)
        # every patched byte, and the whole cues body the new CRC covers, must be the original's
        # (local) first, or a later fill of its chunk would undo the patch
        spots = {k for p, _ in patches + cpatch for k in self._middle_chunks(p, p + 1)}
        if crc:
            spots |= self._middle_chunks(crc[0], crc[2])
        self._wait_local(job, spots)
        # the bytes under every patch, kept before the patch: the checks of the file read the stub
        # with these put back (the earliest stretch's where two patched one byte: the original)
        at = sorted({p for p, _ in patches + cpatch} | (set(range(crc[0], crc[1])) if crc else set()))
        undo = self._bytes_at(at)
        with self._writing():
            with self._cv:  # those of _void_after stay; no other stretch patched since (one at a time)
                job["undo"], job["seq"] = job["undo"] + undo, 1 + max(x["seq"] for x in self._jobs)
            self._save(remote)
            sx.write_patches(self.stub, patches + cpatch)
            if crc:
                sx.write_patches(self.stub, sx.crc_patch(self.stub, crc))
            _fsync_path(self.stub)
            # patched and synced: the chunks that held the patches are final too
            self._list(job, written, final=True)
        wall = time.monotonic() - t0
        with self._writing():
            with self._cv:
                job["state"] = "applied"
                self.report.append({"A": job["A"], "B": job["B"], "seconds": round(S.gap_s, 1),
                                    "wall_s": round(wall, 1), "encoder": enc, "sps_shared": getattr(S, "sps_shared", None),
                                    "share_why": getattr(S, "share_why", None),
                                    "x_realtime": round(S.gap_s / wall, 2) if wall else None,
                                    "gop": {k: round(v, 1) for k, v in gop.items()} if gop["gops"] else None,
                                    "cues": cue_rep, "loses": sorted({x for t in S.strat.values()
                                                                      for x in t.get("loses", [])})})
                self._cv.notify_all()
            self._save(remote)
        log.info("live stitch of %s: stretch %d-%d (%.0f s of picture) applied in %.0f s",
                 self.id[:8], job["A"], job["B"], S.gap_s, wall)
        shutil.rmtree(os.path.join(self.work, "work"), ignore_errors=True)

    def _src_stats(self):
        try:
            return self._serve.pieces.stats()
        except Exception:  # noqa: BLE001  # no source open
            return None

    def _slow_piece(self, S, c, took, times, src0):
        """one INFO line when a piece took over SLOW_PIECE_S and twice the usual of this stretch: where its time went"""
        try:
            usual = statistics.median(times) if times else 0.0
            if took <= max(SLOW_PIECE_S, 2 * usual):
                return
            msg = "live stitch of %s: piece %d slow: build %.1f s, usual %.1f s" % (self.id[:8], c, took, usual)
            t = getattr(S, "piece_times", None)
            if t:
                msg += ", pilot %.1f s runs %.1f s audio %.1f s%s join %.1f s, spools shm %d disk %d" % (
                    t["pilot"], t["runs"], t["audio"], " (slot wait %.1f s)" % t["audio_wait"] if t.get("audio_wait") is not None else "",
                    t["join"], t["shm"], t["disk"])
                g = t.get("slowest")
                if g:
                    msg += ", slowest GOP %s: %s frames %s passes frozen %s dropped %s dec %s s enc %s s wall %s s" % (
                        g.get("gop"), g.get("frames"), g.get("passes"), g.get("frozen"), g.get("dropped"),
                        g.get("dec_s"), g.get("enc_s"), g.get("wall_s"))
            s1 = self._src_stats()
            if src0 and s1:
                msg += ", source: waited %.1f s, %d slow reads, longest so far %.1f s" % (s1[0] - src0[0], s1[1] - src0[1], s1[2])
            st = getattr(S, "steps", None)
            if st:
                now = time.time()
                every = [(now - took, "before the first step"), *st, (now, "")]
                long = sorted(((e - at, what, at - st[0][0]) for (at, what), (e, _w) in zip(every, every[1:])), reverse=True)
                msg += ", longest: " + ", ".join("%.1f s %s (+%.1f)" % x for x in long[:5])
                msg += ", steps: " + ", ".join("+%.1f %s" % (at - st[0][0], what) for at, what in st[:60])
            log.info("%s", msg)
        except Exception:  # noqa: BLE001  # timing never fails a rebuild
            pass

    def _build_piece(self, S, c, enc):
        """piece c; an encode that fails is tried again a little later (Plex may hold all of the
        shared GPU's encode sessions for a moment; a read of the replacement may have failed), and
        a GPU that still fails hands the stretch to the CPU encoder"""
        t0 = self._t0 = time.monotonic()
        for i in range(GPU_TRIES):
            try:
                return self._build(S, c)
            except sx.ToolError as e:
                why = _why(e, n=900, tail=True)  # all of err_text: the encoder's first line says why
                blame = _blame(e)
                if blame == "donor" and i < GPU_TRIES - 1 and not _BAD_DATA.search(str(e)):
                    blame = ""  # _BLOCK alone: again first, a change of release costs the viewer a whole plan
                if blame == "donor" or (blame == "" and self._holed()):
                    raise  # the release's own data: the same command reads the same bytes
                if blame == "machine" and enc.endswith("_qsv"):
                    raise _GpuGaveUp(enc, why) from None  # a failed device is not helped by the same command
                if i == GPU_TRIES - 1:
                    if enc.endswith("_qsv") and not self._cut_since(t0):
                        raise _GpuGaveUp(enc, why) from None
                    raise  # (a read of the release came back cut meanwhile: its fault, not the GPU's, _again)
                log.info("live stitch of %s: encode failed (%s), again in %.0f s", self.id[:8], why, GPU_WAIT_S)
                if self._stop.wait(GPU_WAIT_S):
                    raise _Stopped() from None
        raise AssertionError("unreachable")

    def _holed(self) -> bool:
        """whether the release in use turned out to miss data during this try (_Pieces.holed)"""
        return self._cut_since(self._t0, "holed")

    def _cut_since(self, t0, what="bad") -> bool:
        """whether a read of the release came back cut or zero-filled since t0 (_Pieces._keep)"""
        serve = self._serve
        if serve is None:
            return False
        with serve.pieces.lock:
            return any(t >= t0 for t in getattr(serve.pieces, what).values())

    def _next(self, S, job, todo) -> int:
        """the piece to build next: the first one still to build at or after where a viewer last
        waited in the stretch (read again for every piece: they seek, and a second stream waits
        elsewhere). The place is kept while they read on without waiting, so the pieces of a long
        stretch are built ahead of the viewer, in order, and none behind them first. A viewer who
        has not reached the stretch gets its first piece first."""
        w = self._want() if self._want else None
        if w is not None and job["A"] <= w < job["B"]:
            job["at"] = w
        at = job.get("at")
        if at is not None:
            for c in todo:
                if sx.chunk_span(S, c)[1] > at:
                    return c
        return todo[0]

    def _own(self, job, patches) -> None:
        with self._cv:
            for p, _b in patches:
                if any(x is not job and x["A"] <= p < x["B"] for x in self._jobs):
                    raise RescueError("a byte to patch lies in another rebuilt stretch")

    def _bytes_at(self, at) -> list:
        """[[position, byte]] of the stub now"""
        out = []
        with open(self.stub, "rb") as f:
            for p in at:
                f.seek(p)
                out.append([p, f.read(1)[0]])
        return out

    def _void_after(self, S, job, remote) -> None:
        """The patches after B that need no built piece (the sound frames the encoded sound replaces become Voids, the
        picture at B) are written before the first piece, not with the last patches: those chunks would be held from
        a viewer there for the whole build."""
        voids = sx.drop_voids(S, head=False) + (sx.b_patches(S) if hasattr(S, "bpatch") else [])
        if not voids:
            return
        self._own(job, voids)
        self._wait_local(job, {k for p, _b in voids for k in self._middle_chunks(p, p + 1)})
        undo = self._bytes_at(sorted(p for p, _b in voids))
        with self._writing():
            S.aud_drop, S.bpatch, S.drop_lead, S.xpatch = {}, [], [], ()  # end_patches and _late leave them alone
            with self._cv:
                job["undo"], job["seq"] = undo, 1 + max(x["seq"] for x in self._jobs)
                job["early"] = job["late"] - self._late(S, job)  # their patches stand until _again_state
                free = job["early"] - job["chunks"] - {k for x in self._jobs if x is not job and x["state"] != "applied"
                                                       for k in x["chunks"] | x["late"]}
            self._save(remote)
            sx.write_patches(self.stub, voids)
            _fsync_path(self.stub)
            self._open(free)

    def _late(self, S, job) -> set:
        """the chunks the patches after the last piece land in: the picture at B and the cues (and
        the CRC over them). They stay held until the patches are written."""
        pos, crc = [], None
        try:
            if not sx.same_encode(S) and S.bpatch:
                buf = S.orig._read(S.nxt[0], S.nxt[1] - S.nxt[0])
                k = buf.find(S.after_v[0][1])
                if k >= 0:
                    pos += [S.nxt[0] + k + o for o, _nb in S.bpatch]
            pos += [p for p, _nb in getattr(S, "tvoids", [])]  # a frame copy's voided units, either side of the stretch
            refs = [r for r in S.orig.cue_refs if job["A"] <= S.orig.seg + r["pos"] < job["B"]]
            for r in refs:
                for at, ln in ((r["pos_at"], r["pos_len"]), (r["rel_at"], r["rel_len"]), (r.get("t_at"), r.get("t_len"))):
                    if at is not None:
                        pos += [at, at + ln - 1]
            crc = S.orig.cues_crc if refs else None
        except AttributeError:  # a plan without them (a stand-in): no late patch is known
            pass
        out = {k for p in pos for k in self._middle_chunks(p, p + 1)}
        if crc:
            out |= self._middle_chunks(crc[0], crc[2])
        if any(p >= self.local_tail for p in pos) or (crc and crc[2] > self.local_tail):
            # tierfs reads the local tail straight from the stub, never held: hold the stretch's last
            # chunk instead, so a reader going forward (a download) passes B only once the tail's
            # patches (the cues of most files) are written
            b = min(job["B"], self.local_tail)  # a B widened into the tail: the last chunk before it
            job["stand"] = self._middle_chunks(b - 1, b) - out  # held for that alone (_list)
            out |= job["stand"]
        return out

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
        """wait until these chunks (outside the stretch) are local and synced: a crash after the patch would refetch them over it"""
        with self._cv:
            chunks = set(chunks) - job["interior"]
            job["need"] |= chunks
            t_w, t_log = time.monotonic(), None
            while True:
                if any(k in x["interior"] for x in self._jobs if x is not job and x["state"] != "applied"
                       for k in chunks):
                    raise RescueError("a byte to patch lies in a stretch still to rebuild")
                if not chunks - self._synced:
                    return
                if self._stop.is_set():
                    raise _Stopped()
                now = time.monotonic()
                if now - t_w >= 30 and (t_log is None or now - t_log >= 60):
                    t_log = now
                    miss = sorted(chunks - self._synced)
                    log.info("live stitch of %s: waiting %.0f s for %d chunks to be local before the patches: %s%s",
                             self.id[:8], now - t_w, len(miss), miss[:20], " ..." if len(miss) > 20 else "")
                self._cv.wait(1.0)

    def _list(self, job, written, final=False):
        """list the chunks of the stretch whose bytes in it are all written (the rest of a chunk at the
        edge is original or a local seam), and let readers have them: a chunk of the late patches only
        once they are written (`final`). The one held in place of the tail's patches goes to a viewer who came in
        behind A as soon as all from there to B is built: nobody who read from A on is there yet, and the pieces
        behind the viewer are built last (12-31: 31 s at B for them). Caller holds _wlock; the lines are on disk when
        it returns."""
        spans = _merged(written)
        at = job.get("at")
        passed = job.get("early", set())
        if at is not None and _covered(spans, at, job["B"]) and not _covered(spans, job["A"], job["B"]):
            passed = passed | job.get("stand", set())  # all built: the patches are next, and a download that read from A on may be at B
        lines, opened, fin = [], set(), set()
        with self._cv:
            others = {k for x in self._jobs if x is not job and x["state"] != "applied"
                      for k in x["chunks"] | x["late"]}
            own = job["interior"] | job["dead"]
            for k in job["chunks"] | job["late"]:
                new = k in own and k not in self._fin
                free = k in self._held and k not in others
                if not new and not free:
                    continue  # listed and open already (a long stretch has thousands of chunks)
                lo = self.start + k * self.cs
                hi = min(lo + self.cs, self.end)
                lo, hi = max(lo, job["A"]), min(hi, job["B"])
                if not final and (k in job["late"] and k not in passed or not _covered(spans, lo, hi)):
                    continue
                if new:
                    lines.append(str(self._foff(k)))
                    fin.add(k)
                if free:
                    lines.append(f"open {self._foff(k)}")
                    opened.add(k)
        if lines:
            self._fwrite(lines)
        with self._cv:
            self._fin |= fin
            self._held -= opened
            self._cv.notify_all()

    def _source(self):
        if self._src is None:
            t0 = time.monotonic()
            # resume: the same release, or another one when it is gone; else one that is none of those given up on
            kw = {"remote": self._src_remote} if self._src_remote else {"skip": list(self._tried)} if self._tried else {}
            try:
                reader, remote = self._pick(**kw)
            except RescueError as e:
                # the pick's own "no release now" (a provider or an indexer did not answer, none is left):
                # asked again like any failed pick (_first_source, _again), not a fault of the stretch's layout
                raise _NoRelease(str(e)) from None
            size = int(reader.size(remote))
            log.info("live stitch of %s: the release to rebuild from is ready in %.0f s", self.id[:8],
                     time.monotonic() - t0)
            # a cache of its own: the one before may still be closing
            cache = os.path.join(self.work, f"r{len(self._tried)}") if self._tried else self.work
            with self._writing():  # _Serve makes the folder: a pick that ends after the promote must not
                self._serve = _Serve(reader, remote, size, cache, self._floor)
                self._src = (reader, remote)
        return self._src

    def _first_source(self):
        """the pick before any stretch is planned, tried again as a pick inside a rebuild is (_again):
        RETRY_PAUSES, then the longest pause, PICK_TRIES rounds in all; only then does its error stand"""
        n, per = 0, 1 + len(RETRY_PAUSES)
        while True:
            try:
                return self._source()
            except (_Stopped, RescueError):
                raise
            except Exception as e:  # noqa: BLE001  # an indexer or an import that may answer later
                if self._stop.is_set():
                    raise _Stopped() from None
                n += 1
                why = f"{type(e).__name__}: {_why_ends(e)}"
                self.failures.append(why)
                if n >= PICK_TRIES * per:
                    raise
                pause = RETRY_PAUSES[min((n - 1) % per, len(RETRY_PAUSES) - 1)]
                log.warning("live stitch of %s: no release to rebuild from yet (%s); picking again in %.0f s",
                            self.id[:8], why, pause)
                self._sit(pause, e)

    def _again(self, job, e):
        """The stretch's rebuild failed with e. It is not left there while anything is left to try
        (the viewer keeps waiting at it and sees no error): a fault that may pass (a read of the
        replacement, an encode) is tried again with the same release after RETRY_PAUSES; a plan
        that release cannot meet (another cut or speed, timing, room), data it misses (_holed), or a
        fault that stays, gives way to the next release at once (_blame). When none is left, or the host cannot encode, it holds
        and asks again with growing pauses (_pause, _machine). The pieces already written stay. Only after
        GIVE_UP_S of that, or a refusal the original itself causes (sx.OrigRefuse: no release changes
        it), does e stand."""
        why = f"{type(e).__name__}: {_why_ends(e)}"
        self._fail(why)
        blame = _blame(e) or ("donor" if self._holed() else "")
        if job["state"] == "applied" or blame == "orig":
            raise e  # its records failed after it stood, or no release can rebuild it
        if blame == "machine":
            self._machine(job, e)
            return
        self._overdue(job, e)
        tries = job["tries"] = job.get("tries", 0) + 1
        self._again_state(job)
        if blame == "" and tries <= len(RETRY_PAUSES) and not isinstance(e, (RescueError, _NoRelease)):  # (a pick that found none left: below)
            log.warning("live stitch of %s: the stretch at %d failed (%s); again in %.0f s",
                        self.id[:8], job["A"], why, RETRY_PAUSES[tries - 1],
                        exc_info=e if tries == 1 else None)  # the first try's traceback: a bug shows its line
            if not any(j.get("built") or j["state"] == "applied" for j in self._jobs):
                self._sit(RETRY_PAUSES[tries - 1], e)  # nothing is rebuilt yet: giving way costs nothing
            elif self._stop.wait(RETRY_PAUSES[tries - 1]):  # no hold: giving way costs every rebuilt piece
                raise _Stopped() from None
            return
        if self._src is None and not self._src_remote:
            # the pick itself failed (an indexer, an import, or no release is left): the releases tried
            # may answer now, so they are asked again, after a pause that grows
            if self._tried:
                self._tried.clear()
            self._pause(job, e, why)
            job["tries"] = 0
            return
        log.warning("live stitch of %s: release %d cannot rebuild the stretch at %d (%s); trying the next",
                    self.id[:8], len(self._tried) + 1, job["A"], why)
        with self._wlock:
            serve, self._serve = self._serve, None
            src, self._src = self._src, None
        if serve is not None:
            serve.close()
        self._tried.append(src[1] if src else self._src_remote)
        self._src_remote = None
        with self._cv:
            for j in self._jobs:
                j["tries"] = 0

    def _fail(self, why):
        self.failures.append(why)
        del self.failures[:-FAILURES_KEPT]

    def _overdue(self, job, e):
        """GIVE_UP_S after the stretch first failed, with or without a release in hand, e stands"""
        if time.monotonic() - job.setdefault("held_since", time.monotonic()) >= GIVE_UP_S:
            raise e

    def _pause(self, job, e, why):
        """wait, with a pause that grows (HOLD_PAUSES), for something to change; the error stands only
        after GIVE_UP_S of it. The viewer keeps waiting at the stretch meanwhile."""
        self._overdue(job, e)
        n = job["holds"] = job.get("holds", 0) + 1
        pause = HOLD_PAUSES[min(n, len(HOLD_PAUSES)) - 1]
        log.warning("live stitch of %s: nothing to rebuild the stretch at %d from now (%s); again in %.0f s",
                    self.id[:8], job["A"], why, pause)
        if n == 1:  # the viewer is stuck from the first hold on, not minutes into it
            self.held("; before it: ".join(list(dict.fromkeys([why, *reversed(self.failures)]))[:3]))  # "none left" alone hides why the last one failed
        self._sit(pause, e)

    def held(self, why):
        """the alert that a viewer is held (on_hold); never raises into who tells it"""
        if self._on_hold is None:
            return
        try:
            self._on_hold(why)
        except Exception as e2:  # noqa: BLE001  # a lost alert never hides the wait
            log.warning("live stitch alert not sent: %s", type(e2).__name__)

    def _machine(self, job, e):
        """The host, not the files, cannot encode now (no GPU encoder opens, or its device failed).
        Another GPU encoder of the same family takes the file if none of it is built yet (one file
        keeps one encoder); else the stretch holds and looks again (_pause). Never the CPU here."""
        why = f"{type(e).__name__}: {_why_ends(e)}"
        self._fail(why)
        self._again_state(job)
        if isinstance(e, _GpuGaveUp):
            enc = str(e.args[0])
            self._bad_enc.add(enc)
            if not any(j.get("built") or j["state"] == "applied" for j in self._jobs):
                alt = next((g for gs in _GPUS.values() for g in gs
                            if g not in self._bad_enc and g.split("_")[0] == enc.split("_")[0]), None)
                if alt:
                    log.warning("live stitch of %s: %s failed (%s); %s takes the file", self.id[:8], enc, e.why, alt)
                    self._enc = (alt, None)
                    return
            self._bad_enc.clear()  # every one failed: all are looked at again after the pause
            self._enc = None
            e = RescueError("the GPU encode failed and " + sx.CPU_OFF + ": " + e.why)  # what stands if it lasts
        self._pause(job, e, why)

    def _again_state(self, job):
        """before a stretch is tried again: the bytes under any patch it wrote go back (its plan reads
        the cues and the picture at B as they were), and one that failed while planning waits again"""
        with self._cv:
            if job["state"] == "planning":
                job["state"] = "wait"
            job.pop("fit_pre", None)  # a retry fits afresh: a torn read must not be thrown again
            undo, job["undo"], job["seq"] = job["undo"], [], 0
            job.pop("early", None)
        if undo:
            with self._writing():
                self._hold(job["late"])  # first: a viewer in the pieces that stay must not pass B on these bytes
                sx.write_patches(self.stub, [(p, b) for p, b in undo])
                _fsync_path(self.stub)
                self._save(self._src[1] if self._src else self._src_remote)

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


HOW = ("encode", "built_copy", "built_by")  # the release whose pictures were refused; how the written pieces were made, and from which release


def _job_record(j) -> dict:
    return {"A": j["A"], "B": j["B"], "nb": list(j["nb"]), "t": list(j["t"]), "state": j["state"],
            "interior": sorted(j["interior"]), "need": sorted(j["need"]), "dead": sorted(j["dead"]),
            "chunks": sorted(j["chunks"]), "late": sorted(j["late"]), "undo": j["undo"], "seq": j["seq"],
            "edges": j["edges"], **{k: j[k] for k in HOW if k in j}}


def _job_from(r) -> dict:
    if r["state"] not in ("building", "applied"):
        raise ValueError(f"state {r['state']!r}")
    return {"A": int(r["A"]), "B": int(r["B"]), "nb": tuple(int(x) for x in r["nb"]),
            "t": tuple(float(x) for x in r["t"]), "state": r["state"],
            "interior": {int(k) for k in r["interior"]}, "need": {int(k) for k in r["need"]},
            "dead": {int(k) for k in r.get("dead") or []}, "chunks": {int(k) for k in r["chunks"]},
            "late": {int(k) for k in r.get("late") or []},
            "undo": [[int(p), int(b)] for p, b in r.get("undo") or []], "seq": int(r.get("seq") or 0),
            "edges": [[int(p), int(q), str(h)] for p, q, h in r.get("edges") or []],
            "resumed": r["state"] == "building", **{k: r[k] for k in HOW if k in r}}  # resumed: pieces may have been written and watched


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


def _index(S, blob, pos) -> list:
    """the block index of a rebuilt piece at pos, less what the end patches never read: a long stretch
    has millions of blocks"""
    if getattr(S, "mp4", False) or getattr(S, "avi", False):  # an MP4 or AVI has no cues to patch
        return []
    ix = sx.block_index(blob, pos)
    return sx.cue_index(S.orig.cue_refs, S.vtn, ix, getattr(S, "vkeys", None) or ()) if ix else ix


def _merged(spans) -> list:
    """the spans sorted, those that touch made one"""
    out: list = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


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


def _presync(path):
    try:
        _fsync_path(path)
    except OSError as e:  # the piece's own sync, on its own descriptor, reports a failing disk
        log.info("sync of %s before the first piece failed: %s", os.path.basename(path), _why(e, 80))
