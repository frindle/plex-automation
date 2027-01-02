"""A sound print of each file's first English audio track, kept while the file is whole on disk.

An offloaded file has almost nothing left on disk; its sound can then only be had by downloading it. The print
(ffmpeg chromaprint, raw, mono 11025 Hz, gzipped) is named by the file's sha256 and kept when the file goes.
Never raises and never fails an offload: any error, a missing muxer or the time limit means no print,
one log line and a count. Video is never decoded."""
from __future__ import annotations

import gzip
import json
import logging
import os
import stat as stat_mod
import itertools
import shutil
import subprocess
import time

log = logging.getLogger("tiering.soundprint")
DIR = "/state/sound-prints"
LIMIT_S = 600  # a print nobody reads beside may take this long
GRACE_S = 60  # beside the hash: this long after the read ended, then it is let go
counts = {"made": 0, "missing": 0, "failed": 0, "let_go": 0}  # health()["sound_prints"]
_muxer: list = []  # [bool] after the first look
_seq = itertools.count()
_LOW = ["nice", "-n", "19"] + (["ionice", "-c3"] if shutil.which("ionice") else [])


def _run(cmd, timeout):
    return subprocess.run(_LOW + cmd, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)


def _has_muxer() -> bool:
    if not _muxer:
        try:
            _muxer.append(b"chromaprint" in _run(["ffmpeg", "-hide_banner", "-muxers"], 30).stdout)
        except (OSError, subprocess.SubprocessError):
            return False  # a slow look is asked again at the next offload
        if not _muxer[0]:
            log.info("sound prints: this ffmpeg has no chromaprint muxer; none are made")
    return _muxer[0]


def _whole(path, size) -> bool:
    """On the real disk, no hole, not a link into the mount: a read of anything else would pull it from Usenet."""
    if os.path.islink(path):
        return False
    with open(path, "rb") as f:
        s = os.fstat(f.fileno())
        return (stat_mod.S_ISREG(s.st_mode) and s.st_size == size
                and os.lseek(f.fileno(), 0, os.SEEK_HOLE) == size)


def pick(streams):
    """(number among the audio tracks, stream): the first tagged English, else the default, else the first."""
    for ok in (lambda s: (s.get("tags") or {}).get("language", "").lower() in ("eng", "en"),
               lambda s: (s.get("disposition") or {}).get("default") == 1, lambda s: True):
        for n, s in enumerate(streams):
            if ok(s):
                return n, s
    return None, None


class Job:
    """ffmpeg running beside the whole read of one file; finish() keeps its print under the file's sha256."""

    def __init__(self, proc, tmp, n, s, size, info):
        self.proc, self.tmp, self.track, self.s, self.size, self.info, self.closed = proc, tmp, n, s, size, info, False

    def abort(self):
        """Stops ffmpeg and keeps no print. Safe after finish, and more than once."""
        self.closed = True
        try:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait(10)
            os.unlink(self.tmp)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def finish(self, sha256, grace=GRACE_S) -> str:
        """'made', 'have', 'let_go' (still busy `grace` s after the file was read), 'failed'. Never raises."""
        if self.closed:
            return "off"
        try:
            out = os.path.join(DIR, sha256)
            try:
                self.proc.wait(grace)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                counts["let_go"] += 1
                return "let_go"
            with open(self.tmp, "rb") as fh:
                raw = fh.read()
            if self.proc.returncode or not raw:
                raise RuntimeError(f"ffmpeg rc {self.proc.returncode}")
            ver = _run(["ffmpeg", "-version"], 30).stdout.split(b"\n")[0].decode("ascii", "replace")
            meta = {"size": self.size, "duration": float((self.info.get("format") or {}).get("duration") or 0),
                    "track": self.track, "codec": self.s.get("codec_name"),
                    "language": (self.s.get("tags") or {}).get("language"), "channels": self.s.get("channels"),
                    "tool": ver}
            os.makedirs(DIR, exist_ok=True)
            for name, data in ((".json", json.dumps(meta).encode()), (".fp.gz", gzip.compress(raw))):
                with open(self.tmp + ".w", "wb") as fh:  # the print last: its name says the set is complete
                    fh.write(data)
                os.replace(self.tmp + ".w", out + name)
            counts["made"] += 1
            return "made"
        except Exception as e:  # noqa: BLE001  # never stops an offload
            counts["failed"] += 1
            log.warning("sound print not made: %s", type(e).__name__)
            return "failed"
        finally:
            self.abort()


def start(path, size, sha256=None):
    """Starts ffmpeg on the whole file at `path` now, to read the same pages as the hash. A Job, or a status
    string ('off', 'have', 'missing', 'failed') when there is nothing to wait for. Never raises."""
    if os.environ.get("TIERING_SOUND_PRINTS", "1") == "0":
        return "off"
    try:
        if sha256 and os.path.exists(os.path.join(DIR, sha256 + ".fp.gz")):
            return "have"
        if not (_has_muxer() and _whole(path, size)):
            counts["missing"] += 1
            return "missing"
        pr = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_name,channels:"
                   "stream_tags=language:stream_disposition=default", "-select_streams", "a", "-of", "json", path], 60)
        info = json.loads(pr.stdout or b"{}")
        n, s = pick(info.get("streams") or [])
        if s is None:
            counts["missing"] += 1
            return "missing"
        os.makedirs(DIR, exist_ok=True)
        tmp = os.path.join(DIR, f".part-{os.getpid()}-{next(_seq)}")
        with open(tmp, "wb") as fh:  # a file, not a pipe: nobody has to drain it while the hash runs
            proc = subprocess.Popen(_LOW + ["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-map", f"0:a:{n}",
                                            "-vn", "-sn", "-dn", "-ac", "1", "-ar", "11025", "-f", "chromaprint",
                                            "-fp_format", "raw", "-"], stdout=fh, stderr=subprocess.DEVNULL,
                                    stdin=subprocess.DEVNULL)
        return Job(proc, tmp, n, s, size, info)
    except Exception as e:  # noqa: BLE001
        counts["failed"] += 1
        log.warning("sound print not started: %s", type(e).__name__)
        return "failed"


def make(path, sha256, size) -> str:
    """start and finish in one go, for a file nobody reads beside: the whole time limit is allowed."""
    j = start(path, size, sha256)
    return j if isinstance(j, str) else j.finish(sha256, LIMIT_S)


def sweep():
    """At the service's start: temp files a killed run left are removed after a day. Never raises."""
    try:
        for n in os.listdir(DIR):
            f = os.path.join(DIR, n)
            if n.startswith(".part-") and time.time() - os.stat(f).st_mtime > 86400:
                os.unlink(f)
    except OSError:
        pass
