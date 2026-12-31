"""offload-windows.tsv: tell the glacier mover which wakes on a cold disk were ours.

The mover reads a wake log with one line per open or directory change on a cold disk, whoever made
it, and treats a wake in a folder as a play. Our own opens must not count, so every touch of a
library folder (under /mnt/<disk>/data/Media) appends one line `start<TAB>end<TAB>unit`, epoch
seconds, to a file next to the mover's own windows file. The mover ignores wakes inside
[start - 120, end + 120] for that unit.

One choke point for the whole service: a Python audit hook sees every open, rename, remove, link, symlink, mkdir and subprocess argument in the process (ffprobe/ffmpeg on a
library file, qualify and hash reads, promote/demote/restore/swap, deletes), and a new module
needs no change. It runs before the action, so the line is written before the wake can be read.
A wake is the instant of the open: a line covers LEASE seconds from the touch and is renewed by
the next touch, so a crash leaves nothing open-ended and a long read (one open) needs no end line.

A failure to write is logged once and never reaches the caller. Empty setting: no hook at all."""

from __future__ import annotations

import logging
import os
import sys
import threading
import time

log = logging.getLogger(__name__)

LEASE = 300              # seconds a line covers; a touch with under half left writes a new line
KEEP = 30 * 86400        # lines whose end is older than this are dropped
PRUNE_EVERY = 86400      # at most once a day, whatever the restarts (marker file's mtime)
# the wake logger's own rules (homelab-dr files/glacier-wake/wake_logger.py, defaults)
RULES = [("data/Media/Movies", 1), ("data/Media/TV Shows", 2), ("data/Media/Music", 2)]
MEDIA_ROOT, MEDIA_DEFAULT = "data/Media", 2

# event -> how many leading arguments are paths. Listings are left out: the wake log has no opens of
# directories, and a line for each folder a scan passes would hide real plays there
_EVENTS = {"open": 1, "os.remove": 1, "os.rmdir": 1, "os.mkdir": 1,
           "os.truncate": 1, "os.rename": 2, "os.link": 2, "os.symlink": 2}

_cfg: dict | None = None
_installed = False
_mu = threading.Lock()
_until: dict[str, int] = {}
_warned = False
_pruned_check = 0.0


def unit_of(rel: str) -> str:
    """wake_logger.unit_of for the media tree: movie folder / show season folder."""
    parts = [p for p in rel.split("/") if p]
    dirs = len(parts) - 1
    for root, depth in RULES + [(MEDIA_ROOT, MEDIA_DEFAULT)]:
        rp = root.split("/")
        if parts[:len(rp)] == rp:
            below = dirs - len(rp)
            if below <= 0:
                return "/".join(parts)
            return "/".join(parts[:len(rp) + min(depth, below)])
    return ""


def _unit(p) -> str:
    """Unit of a path under /mnt/<disk or share>/data/Media, else ''."""
    if type(p) is not str or not p.startswith(_cfg["mnt"]):
        return ""
    rest = p[len(_cfg["mnt"]):]
    i = rest.find("/")
    rel = rest[i + 1:] if i >= 0 else ""
    if not rel.startswith("data/Media/") and rel != "data/Media":
        return ""
    if ".." in rel or "//" in rel:
        rel = os.path.normpath(rel)
    return unit_of(rel)


def _warn(what):
    global _warned
    if not _warned:
        _warned = True
        log.warning("offload windows: %s (offloading goes on without it)", what)


def _prune(path, now):
    """Drop lines whose end is older than KEEP, atomically; at most once per PRUNE_EVERY."""
    global _pruned_check
    if now - _pruned_check < 3600:
        return
    _pruned_check = now
    marker = path + ".pruned"
    try:
        if now - os.stat(marker).st_mtime < PRUNE_EVERY:
            return
    except FileNotFoundError:
        pass
    keep = []
    try:
        with open(path) as f:
            for line in f:
                try:
                    if int(line.split("\t")[1]) >= now - KEEP:
                        keep.append(line)
                except (IndexError, ValueError):
                    pass
    except FileNotFoundError:
        keep = []
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.writelines(keep)
    os.replace(tmp, path)
    with open(marker, "w"):
        pass


def _write(units, now):
    path = _cfg["path"]
    data = "".join(f"{now}\t{now + LEASE}\t{u}\n" for u in units).encode()
    with _mu:
        if os.path.isdir(os.path.dirname(path)):  # never create the mover's folder
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
            _prune(path, now)
        else:
            raise FileNotFoundError(os.path.dirname(path))


def touch(*paths) -> None:
    """Record the units of these paths now (those still covered for over half a lease are skipped)."""
    if _cfg is None:
        return
    try:
        now = int(time.time())
        todo = []
        for p in paths:
            u = _unit(p)
            if u and _until.get(u, 0) - now <= LEASE // 2 and u not in todo:
                todo.append(u)
        if not todo:
            return
        if len(_until) > 50000:
            _until.clear()
        for u in todo:
            _until[u] = now + LEASE
        _write(todo, now)
    except Exception as e:  # noqa: BLE001
        _warn(type(e).__name__)


def _hook(event, args):
    n = _EVENTS.get(event)
    if n is not None:
        touch(*args[:n])
    elif event == "subprocess.Popen" and _cfg is not None:
        touch(*(a for a in (args[1] or ()) if type(a) is str and a.startswith(_cfg["mnt"])))


def configure(path, mnt="/mnt") -> None:
    """Set (or with an empty path clear) the file; mnt is where the disks are mounted."""
    global _cfg
    _until.clear()
    _cfg = {"path": path, "mnt": mnt.rstrip("/") + "/"} if path else None


def install(env=None) -> bool:
    """Read TIERING_OFFLOAD_WINDOWS; empty = off (no hook is added). Safe to call twice."""
    global _installed
    path = (os.environ if env is None else env).get("TIERING_OFFLOAD_WINDOWS", "").strip()
    configure(path)
    if path and not _installed:
        _installed = True
        sys.addaudithook(_hook)
    return bool(path)
