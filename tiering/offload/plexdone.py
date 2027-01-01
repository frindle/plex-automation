"""A file Plex has not finished checking stays whole. Its voice and credits checks read the file end to end, so
after an offload they would download it all again. What is finished is read from Plex's own dated database backup:
a closed file, so the live database is never opened."""
import glob
import logging
import os
import re
import sqlite3
from urllib.parse import quote

log = logging.getLogger("tiering.runner")
DAY = 86400.0
WAIT = 60 * DAY  # safety end, measured from the file's arrival: Plex never checks some files (a check is off for a library)
SKIPPED = 3 * DAY  # a file is skipped when one that came this much later has been checked: waiting brings nothing
GIVE_UP = 4  # errors per check after which Plex stops trying ("has failed too many times"); 4971: counts pile up at 4
STALE = 10 * DAY  # Plex writes a backup every 3 days; an older one says nothing about new files
_VOICES = re.compile(r"voiceActivityDetectionVersion|vadErrorCount\W+([0-9]+)")  # a check is finished when it ran
_CREDITS = re.compile(r"pv:credits\b|creditsDetectionErrorCount\W+([0-9]+)")  # or failed GIVE_UP times
_ERRORS = re.compile(r"(vad|creditsDetection)ErrorCount\W+[1-9]")  # Plex may still retry these
_SQL = "SELECT file, size, extra_data FROM media_parts WHERE deleted_at IS NULL AND extra_data IS NOT NULL"


def _finished(rx, x) -> bool:
    return any(m.group(1) is None or int(m.group(1)) >= GIVE_UP for m in rx.finditer(x))


def _count(rx, x) -> int:
    return max((int(m.group(1)) for m in rx.finditer(x) if m.group(1)), default=0)


def _ran(rx, x) -> bool:
    return any(m.group(1) is None for m in rx.finditer(x))


class PlexDone:
    def __init__(self, folder):
        self.folder, self.key, self.done, self.tried, self.said = folder, None, frozenset(), frozenset(), ""
        self.errors, self.backup_ts = {}, 0.0  # (name, size) -> (voice, credits error counts); when the newest backup was written
        self.status = {}  # (name, size) -> (voices ran, credits ran: a given-up check is not) in the newest backup

    def _load(self, now) -> bool:
        path = max(glob.glob(os.path.join(glob.escape(self.folder), "com.plexapp.plugins.library.db-20??-??-??")), default=None)
        if path is None or now - os.path.getmtime(path) > STALE:
            return False
        key = (path, os.path.getmtime(path))
        if key != self.key:
            db = sqlite3.connect(f"file:{quote(path)}?mode=ro&immutable=1", uri=True)
            try:
                rows = [(os.path.basename(f), n, x) for f, n, x in db.execute(_SQL)]
                self.errors = {(f, n): (_count(_VOICES, x), _count(_CREDITS, x)) for f, n, x in rows}
                self.backup_ts = os.path.getmtime(path)
                self.tried = frozenset((f, n) for f, n, x in rows if _ERRORS.search(x))
                self.status = {(f, n): (_ran(_VOICES, x), _ran(_CREDITS, x)) for f, n, x in rows}
                self.done = frozenset((f, n) for f, n, x in rows
                                      if _finished(_VOICES, x) and _finished(_CREDITS, x))
            finally:
                db.close()
            self.key = key
        return True

    def ready(self, rows, now) -> list:
        """The rows that may be offloaded: a whole one only once Plex has checked it, or WAIT after its file came.
        By name and size: a new copy often keeps the old one's name. No usable backup holds nothing."""
        try:
            usable, why = self._load(now), "none is recent"
        except Exception as e:  # Plex may be writing the newest one right now: what the last one said still holds
            usable, why = self.key is not None, type(e).__name__
        key = lambda r: (os.path.basename(r["lib_path"] or ""), r["size"])  # noqa: E731
        # the arr's date for the file, else when the service first saw it; the disk's dates move with every read
        came = lambda r: float(r.get("imported_ts") or r.get("created_ts") or 0)  # noqa: E731
        latest = max((came(r) for r in rows if r["state"] == "whole" and key(r) in self.done), default=0.0)
        out = [r for r in rows if not usable or r["state"] != "whole" or key(r) in self.done
               or now - came(r) >= WAIT or (came(r) <= latest - SKIPPED and key(r) not in self.tried)]  # Plex got to newer files and left this one
        said = f"files held until Plex has checked them or given up ({GIVE_UP} errors): {len(rows) - len(out)}" if usable else \
            f"no usable Plex database backup ({why}): files are offloaded without asking whether Plex has checked them"
        if said != self.said:
            log.log(logging.INFO if usable else logging.WARNING, "%s", said)
            self.said = said
        return out
