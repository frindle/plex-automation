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
WAIT = 14 * DAY  # Plex never checks some files (a check is off for the library): those go then
STALE = 10 * DAY  # Plex writes a backup every 3 days; an older one says nothing about new files
_VOICES = re.compile("voiceActivityDetectionVersion|vadErrorCount")
_CREDITS = re.compile(r"pv:credits\b|creditsDetectionErrorCount")  # an error counts: Plex gave the file a try
_SQL = "SELECT file, size, extra_data FROM media_parts WHERE deleted_at IS NULL AND extra_data IS NOT NULL"


class PlexDone:
    def __init__(self, folder):
        self.folder, self.key, self.done = folder, None, frozenset()

    def _load(self, now) -> bool:
        path = max(glob.glob(os.path.join(glob.escape(self.folder), "com.plexapp.plugins.library.db-20??-??-??")), default=None)
        if path is None or now - os.path.getmtime(path) > STALE:
            return False
        key = (path, os.path.getmtime(path))
        if key != self.key:
            db = sqlite3.connect(f"file:{quote(path)}?mode=ro&immutable=1", uri=True)
            try:
                self.done = frozenset((os.path.basename(f), n) for f, n, x in db.execute(_SQL)
                                      if _VOICES.search(x) and _CREDITS.search(x))
            finally:
                db.close()
            self.key = key
        return True

    def ready(self, rows, now) -> list:
        """The rows that may be offloaded: a whole one only once Plex has checked it, or WAIT after its file came.
        By name and size: a new copy often keeps the old one's name. No usable backup holds nothing."""
        try:
            if not self._load(now):
                log.warning("no recent Plex database backup: files are offloaded without asking whether Plex has checked them")
                return rows
        except (OSError, sqlite3.Error) as e:
            log.warning("Plex database backup not read (%s): files are offloaded without it", type(e).__name__)
            return rows
        out = [r for r in rows if r["state"] != "whole" or (os.path.basename(r["lib_path"] or ""), r["size"]) in self.done
               or now - _came(r["lib_path"]) >= WAIT]
        if len(out) != len(rows):
            log.info("files held until Plex has checked them: %d", len(rows) - len(out))
        return out


def _came(path) -> float:
    """when the file came: its change time, for a download keeps the release's own date as its modification time"""
    try:
        return os.stat(path).st_ctime
    except (OSError, TypeError):
        return 0.0  # a missing file is for the later checks to refuse
