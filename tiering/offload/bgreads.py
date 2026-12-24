"""One rolling counter of whole-file remote reads, kept in the state DB (kv `bg_reads`).

Every whole-file read of the remote copy is entered with its time: qualify's step 3, a substitute's hash build (background: `take()` first, no read when it
answers False) and a promote or a restore (a viewer is waiting: `note()`, never refused).
The limit, TIERING_MAX_BG_READS (unset: none), is the most whole-file reads in the last WINDOW_S
seconds after which a background read may no longer start; the viewer-driven ones count toward it
too. A counter that cannot be read or written refuses a background read and never a
viewer's.

This counts the runner's own whole-file reads. Reads that come through the tierfs mount (Plex
analysis, Optimize, subtitle sync, backups) have their own byte budget inside tierfs
(TIERFS_BG_BYTES_PER_DAY, unset: none, per UTC day, kept across restarts in `bg_budget.json` in the
manifests folder; see tierfs/README.md). The two are separate on purpose: this one counts
reads the runner starts, in whole files, over a sliding window; tierfs counts the bytes the
mount fetched from the provider for readers the runner never sees. Neither can stand in for
the other. The runner ignores `bg_budget.json`: it has no `pending` key, so it is not a manifest.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import sys
import threading
import time
import urllib.parse

log = logging.getLogger(__name__)

KEY = "bg_reads"
WINDOW_S = 20 * 3600.0  # a night's demote window plus slack, so one night cannot spend twice
DEFAULT_MAX = sys.maxsize  # no cap: set TIERING_MAX_BG_READS only for a provider that limits downloads


def max_from_env(env) -> int:
    raw = (env.get("TIERING_MAX_BG_READS") or "").strip()
    return max(0, int(raw)) if raw else DEFAULT_MAX


def _connect(path):
    """The state DB, which must exist: a missing file (the state folder moved aside while the
    runner runs) is an error here, never a new empty database at its path. Same as
    state.connect_existing, kept here so this module needs nothing from state."""
    return sqlite3.connect(f"file:{urllib.parse.quote(str(path))}?mode=rw", uri=True, timeout=30)


class ReadCounter:
    def __init__(self, db_path, limit: int = DEFAULT_MAX, window_s: float = WINDOW_S,
                 clock=time.time):
        self.path, self.limit, self.window_s, self.clock = str(db_path), limit, window_s, clock
        self.mu = threading.Lock()

    def _update(self, add: str | None, check_limit: bool) -> tuple[bool, int]:
        """Prune, then (if `add`) enter a read unless `check_limit` and the window is full.
        Returns (entered, reads in the window)."""
        now = self.clock()
        db = _connect(self.path)
        try:
            with self.mu:
                db.execute("BEGIN IMMEDIATE")
                r = db.execute("SELECT value FROM kv WHERE key=?", (KEY,)).fetchone()
                rows = [e for e in (json.loads(r[0]) if r else []) if now - float(e[0]) < self.window_s]
                ok = add is not None and not (check_limit and len(rows) >= self.limit)
                if ok:
                    rows.append([now, add])
                if ok or r:
                    db.execute("INSERT INTO kv (key, value) VALUES (?, ?) "
                               "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                               (KEY, json.dumps(rows)))
                db.commit()
                return ok, len(rows)
        finally:
            db.close()

    def take(self) -> bool:
        """A background whole-file read is about to start: True and it is counted, or False
        (the counter is empty, or cannot be used) and it must not start."""
        try:
            ok, n = self._update("bg", True)
        except (sqlite3.Error, ValueError, TypeError, IndexError) as e:
            log.error("whole-file read counter unusable (%s): background read refused", type(e).__name__)
            return False
        if not ok:
            log.info("background whole-file read skipped: %d of %d used in the last %d h",
                     n, self.limit, int(self.window_s // 3600))
        return ok

    def give_back(self) -> None:
        """The newest background entry was taken and no read followed (the operation refused
        before it fetched anything): enter it back."""
        try:
            db = _connect(self.path)
            try:
                with self.mu:
                    db.execute("BEGIN IMMEDIATE")
                    r = db.execute("SELECT value FROM kv WHERE key=?", (KEY,)).fetchone()
                    rows = json.loads(r[0]) if r else []
                    for i in range(len(rows) - 1, -1, -1):
                        if rows[i][1] == "bg":
                            del rows[i]
                            break
                    if r:
                        db.execute("UPDATE kv SET value=? WHERE key=?", (json.dumps(rows), KEY))
                    db.commit()
            finally:
                db.close()
        except (sqlite3.Error, ValueError, TypeError, IndexError) as e:
            log.warning("whole-file read counter unusable (%s)", type(e).__name__)

    def note(self) -> None:
        """A viewer-driven whole-file read (promote, restore) starts: counted, never refused."""
        try:
            self._update("viewer", False)
        except (sqlite3.Error, ValueError, TypeError, IndexError) as e:
            log.warning("whole-file read counter unusable (%s)", type(e).__name__)

    def used(self) -> int | None:
        """Whole-file reads in the window, or None when the counter cannot be read. A plain read: no
        write lock and nothing written, so a peek at every pass never has a viewer's note() (or any
        other writer of the state DB) wait behind its commit."""
        try:
            now = self.clock()
            db = _connect(self.path)
            try:
                r = db.execute("SELECT value FROM kv WHERE key=?", (KEY,)).fetchone()
            finally:
                db.close()
            return sum(now - float(e[0]) < self.window_s for e in (json.loads(r[0]) if r else []))
        except (sqlite3.Error, ValueError, TypeError, IndexError):
            return None

    def available(self) -> bool:
        """A peek: would `take()` succeed now (nothing is counted). A counter that cannot be
        read is not "available"."""
        n = self.used()
        return n is not None and n < self.limit
