"""The service's own archive of NZBs (``TIERING_NZB_DIR``, files ``<name>.<sha256>.nzb.gz``) as an index of (release name, size,
posting date). Before a listing's NZB is fetched from a search site, ``find`` looks whether the archive holds that very upload: the
same normalized release name, a size within 16 %, and a posting date within 5.5 days of the listing's ``usenetdate`` (where the listing
has none, name and size are enough). Another posting date is another upload, fetched as before. An archived file that cannot be read is
named by its file name only: a listing of that name is not fetched either (unsure).

Built once per start in a thread of its own (thousands of files); ``add`` keeps it current when the service archives another."""
from __future__ import annotations

import gzip
import logging
import os
import re
import threading
import time
import zlib

log = logging.getLogger(__name__)

# Measured on 902 listings whose NZB was there to compare (01-01): sites list an upload up to 5 days off and up to 16 % larger. This
# catches 767 of our own 769 and takes 59 of 133 other uploads for ours (a second copy less); 2 % and a day caught only 730.
SIZE_TOL = 0.16
DATE_TOL_S = 5.5 * 86400.0
_NAME = re.compile(r"^(?P<name>.+)\.(?P<sha>[0-9a-f]{64})\.nzb(?:\.gz)?$")
_SEG = re.compile(rb'<segment\b[^>]*?\bbytes="(\d+)"')
_FILE_DATE = re.compile(rb'<file\b[^>]*?\bdate="(\d+)"')

INDEXES: dict = {}  # folder -> ArchiveIndex, for ``note`` (archive_nzb)


def norm(name: str) -> str:
    n = re.sub(r"\.nzb(\.gz)?$", "", str(name or "").strip(), flags=re.I)
    return re.sub(r"[\s._]+", ".", n).strip(".").lower()


def parse(raw: bytes):
    """(bytes of all segments, earliest file date in epoch seconds or None), or None when it is no NZB."""
    if b"<nzb" not in raw[:4096]:
        return None
    size = sum(int(m) for m in _SEG.findall(raw))
    dates = [int(m) for m in _FILE_DATE.findall(raw)]
    return (size, min(dates) if dates else None) if size else None


class ArchiveIndex:
    def __init__(self, folder: str, start: bool = True):
        self.folder = folder
        self.by_name: dict[str, list] = {}  # normalized name -> [(size, date, path)]
        self.unreadable: set[str] = set()  # normalized names of files that could not be read
        self.ready = threading.Event()
        self._mu = threading.Lock()
        INDEXES[os.path.abspath(folder)] = self
        if start:
            threading.Thread(target=self.build, name="nzb-archive-index", daemon=True).start()

    def build(self) -> None:
        n = bad = 0
        while True:
            try:
                with os.scandir(self.folder) as it:
                    names = [e.name for e in it if _NAME.match(e.name)]
                break
            except FileNotFoundError:  # nothing archived yet
                names = []
                break
            except OSError as e:  # not ready meanwhile: an empty index would have everything fetched again
                log.error("nzb archive: folder not read (%s), tried again in a minute", type(e).__name__)
                time.sleep(60)
        for name in names:
            try:
                self._read(os.path.join(self.folder, name), name)
                n += 1
            except Exception:  # noqa: BLE001  # one file never spoils the index
                bad += 1
        self.ready.set()
        log.info("nzb archive index: %d files, %d unreadable", n, bad)

    def _read(self, path: str, name: str) -> None:
        m = _NAME.match(name)
        key = norm(m["name"]) if m else norm(name)
        try:
            with (gzip.open(path, "rb") if name.endswith(".gz") else open(path, "rb")) as f:
                got = parse(f.read())
        except (OSError, EOFError, zlib.error):
            got = None
        with self._mu:
            if got is None:
                self.unreadable.add(key)
                raise ValueError("unreadable")
            self.by_name.setdefault(key, []).append((got[0], got[1], path))

    def add(self, path: str, raw: bytes) -> None:
        """The service archived another NZB: known at once."""
        m = _NAME.match(os.path.basename(path))
        got = parse(raw)
        if m and got:
            with self._mu:
                have = self.by_name.setdefault(norm(m["name"]), [])
                if all(p != path for _, _, p in have):
                    have.append((got[0], got[1], path))

    def find(self, title: str, size: int, usenetdate=None, strict=False):
        """("hit", path), ("unsure", None) or ("miss", None). `strict` (somebody waits): 2 % and a day, so that fewer other uploads
        are taken for ours."""
        size_tol, date_tol = (0.02, 86400.0) if strict else (SIZE_TOL, DATE_TOL_S)
        key = norm(title)
        with self._mu:
            cands = list(self.by_name.get(key, ()))
            bad = key in self.unreadable
        best = None
        for sz, date, path in cands:
            if not size or not sz or abs(sz - size) > size_tol * max(sz, size):
                continue
            if usenetdate is not None and date is not None and abs(date - usenetdate) > date_tol:
                continue  # another posting date: another upload
            gap = abs(date - usenetdate) if usenetdate is not None and date is not None else 0.0
            if best is None or gap < best[0]:
                best = (gap, path)
        if best:
            return "hit", best[1]
        return ("unsure", None) if bad else ("miss", None)


def note(folder: str, path: str, raw: bytes) -> None:
    idx = INDEXES.get(os.path.abspath(folder))
    if idx is not None:
        idx.add(path, raw)
