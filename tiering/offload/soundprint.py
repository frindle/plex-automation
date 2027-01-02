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
import subprocess
import threading

log = logging.getLogger("tiering.soundprint")
DIR = "/state/sound-prints"
LIMIT_S = 600  # a print that takes longer is dropped
counts = {"made": 0, "missing": 0, "failed": 0}  # health()["sound_prints"]
_muxer: list = []  # [bool] after the first look
_busy = threading.Lock()


def _run(cmd, timeout):
    return subprocess.run(["nice", "-n", "19", *cmd], capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)


def _has_muxer() -> bool:
    if not _muxer:
        try:
            _muxer.append(b"chromaprint" in _run(["ffmpeg", "-hide_banner", "-muxers"], 30).stdout)
        except (OSError, subprocess.SubprocessError):
            _muxer.append(False)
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


def make(path, sha256, size) -> str:
    """'made', 'have', or why not ('off', 'missing', 'failed'). Counts; never raises."""
    if os.environ.get("TIERING_SOUND_PRINTS", "1") == "0":
        return "off"
    try:
        out = os.path.join(DIR, sha256)
        if os.path.exists(out + ".fp.gz"):
            return "have"
        if not (sha256 and _has_muxer() and _whole(path, size)):
            counts["missing"] += 1
            return "missing"
        pr = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_name,channels:"
                   "stream_tags=language:stream_disposition=default", "-select_streams", "a", "-of", "json", path], 60)
        info = json.loads(pr.stdout or b"{}")
        n, s = pick(info.get("streams") or [])
        if s is None:
            counts["missing"] += 1
            return "missing"
        ff = _run(["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-map", f"0:a:{n}", "-vn", "-sn", "-dn",
                   "-ac", "1", "-ar", "11025", "-f", "chromaprint", "-fp_format", "raw", "-"], LIMIT_S)
        if ff.returncode or not ff.stdout:
            raise RuntimeError(f"ffmpeg rc {ff.returncode}")
        ver = _run(["ffmpeg", "-version"], 30).stdout.split(b"\n")[0].decode("ascii", "replace")
        meta = {"size": size, "duration": float((info.get("format") or {}).get("duration") or 0), "track": n,
                "codec": s.get("codec_name"), "language": (s.get("tags") or {}).get("language"),
                "channels": s.get("channels"), "tool": ver}
        os.makedirs(DIR, exist_ok=True)
        for name, data in ((".json", json.dumps(meta).encode()), (".fp.gz", gzip.compress(ff.stdout))):
            with open(out + ".tmp", "wb") as fh:  # the print last: its name says the set is complete
                fh.write(data)
            os.replace(out + ".tmp", out + name)
        counts["made"] += 1
        return "made"
    except Exception as e:  # noqa: BLE001  # never stops an offload
        counts["failed"] += 1
        log.warning("sound print not made: %s", type(e).__name__)
        return "failed"


def make_later(path, sha256, size) -> None:
    """For a file that came back whole: one at a time in the background, the others are skipped."""
    def go():
        try:
            make(path, sha256, size)
        finally:
            _busy.release()
    if sha256 and _busy.acquire(blocking=False):
        threading.Thread(target=go, name="sound-print", daemon=True).start()
