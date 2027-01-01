"""The first minutes of a fully remote file, fetched when someone opens its page and nobody has pressed play yet.

They go into a file of their own on the state SSD, never into the stub: the row's state does not change, no want goes
out and it is no play. Every chunk is checked against the chunk list first, so a page open also finds a piece whose
article is there but damaged. A promote reads them through ``Reader`` and the rest from Usenet as always."""
from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import blake3

from . import livestitch, ops, pacing, state

log = logging.getLogger("tiering.pagestart")
START_S = 300.0  # seconds of play a page open fetches (the owner's number, not a setting)
KEEP_S = 3600.0  # kept this long after the page was last opened
KEEP_BYTES = 20 * 10 ** 9  # most kept at once, the oldest goes first
PAUSES = (3.0, 10.0)  # a chunk that came back wrong is read again after each


class Store:
    def __init__(self, folder, clock=time.time):
        self.folder, self.clock = folder, clock
        self.mu = threading.Lock()
        self.files: dict = {}  # id -> {"path", "key", "base", "cs", "len", "done", "ts"}
        shutil.rmtree(folder, ignore_errors=True)  # what a stopped process left: which chunks were whole is not known

    def fetch(self, row, reader, manifest_dir, play_ms, stop) -> int | None:
        """Fetch the first START_S of play that is not local. The offset of a chunk every copy gives wrong bytes for,
        or None: done, stopped, nothing to do, or a copy could not be read (that is no wrong chunk; the fetch ends)."""
        id = str(row["id"])
        try:
            with open(ops.manifest_path(manifest_dir, id)) as f:
                man = json.load(f)
            blob, pending = b"", man.get("pending") is True
            if pending:  # a new copy, no chunk list yet: checked as its promote does
                reader = ops._Unhashed(reader, row)
            else:
                with open(ops.chunks_path(manifest_dir, id), "rb") as f:
                    blob = f.read()
        except FileNotFoundError:
            return None
        base, cs, mid_end = man["head_len"], man["chunk_size"], man["size"] - man["tail_len"]
        n = -(-(min(mid_end, int(man["size"] * START_S * 1000 / play_ms)) - base) // cs) if play_ms else 0
        if n <= 0 or not man.get("small") or not pending and blake3.blake3(blob).hexdigest() != man["chunks_b3"]:
            return None
        e = self._open(id, man.get("chunks_b3"), base, cs, n * cs)
        if e is None:
            return None
        copies = [p for p in (row.get("remote_path"), *(r for r, _ in state.twins(row))) if p]
        bad: list = []
        unread: list = []

        def one(k):
            off, want = base + k * cs, blob[32 * k:32 * k + 32] or None
            size = min(cs, mid_end - off)
            for pause in (0.0, *PAUSES):
                if pause:
                    time.sleep(pause)
                wrong = 0
                for p in copies:
                    if bad or unread or stop():
                        return
                    pacing.ask(size, watched=True)
                    try:
                        data = reader.read_range(p, off, size)
                    except Exception as x:  # noqa: BLE001  # the next copy, or once more
                        log.debug("page start of %s: %s", id[:8], type(x).__name__)
                        continue
                    if pending and not ops._right(data, want):  # real zeros, or an article that is gone: its CRC32 says
                        data = ops._from_articles(reader, p, off, size)
                        if data is None:
                            continue  # it cannot tell: no wrong chunk
                    wrong += 1
                    if ops._right(data, want):
                        self._put(e, k, data)
                        return
            (bad if wrong == len(copies) else unread).append(off)
        with e["one"], ThreadPoolExecutor(ops._stream_fetches(), thread_name_prefix="page-start") as pool:
            list(pool.map(one, [k for k in range(n) if k not in e["done"]]))
        if unread and not bad:
            log.warning("page start of %s: the provider side could not be read; ended", id[:8])
        return min(bad) if bad else None

    def _open(self, id, key, base, cs, size):
        """The file the chunks go to: the one of an earlier open, else a new one when there is room."""
        now = self.clock()
        self.sweep(now)
        with self.mu:
            e = self.files.get(id)
            if e is not None and e["key"] == key:
                e["ts"] = now
                return e
            for old in sorted(self.files, key=lambda i: self.files[i]["ts"]):
                if sum(x["len"] for x in self.files.values()) + size <= KEEP_BYTES:
                    break
                self._drop(old)
            os.makedirs(self.folder, exist_ok=True)
            if size > KEEP_BYTES or shutil.disk_usage(self.folder).free - size < livestitch.SSD_RESERVE:
                log.info("page start of %s: no room for %d MB on the state SSD", id[:8], size // 10 ** 6)
                return None
            path = os.path.join(self.folder, id)
            open(path, "wb").close()
            e = self.files[id] = {"path": path, "key": key, "base": base, "cs": cs, "len": size, "done": set(), "ts": now,
                                  "one": threading.Lock()}  # the same page opened twice: one fetch at a time, the second finds it done
            return e

    def _put(self, e, k, data):
        fd = os.open(e["path"], os.O_WRONLY)  # gone: dropped meanwhile, the fetch ends with it
        try:
            os.pwrite(fd, data, k * e["cs"])
        finally:
            os.close(fd)
        with self.mu:
            e["done"].add(k)

    def _drop(self, id):
        e = self.files.pop(id)
        try:
            os.unlink(e["path"])
        except OSError:
            pass

    def sweep(self, now=None):
        now = self.clock() if now is None else now
        with self.mu:
            for id in [i for i, e in self.files.items() if now - e["ts"] > KEEP_S]:
                self._drop(id)

    def get(self, id, off, n):
        """The bytes [off, off + n) of the file, or None."""
        with self.mu:
            e = self.files.get(str(id))
            k, at = divmod(off - e["base"], e["cs"]) if e else (0, 0)
            if e is None or k not in e["done"] or at + n > e["cs"]:
                return None
            e["ts"] = self.clock()
            path = e["path"]
        try:
            with open(path, "rb") as f:
                f.seek(off - e["base"])
                data = f.read(n)
        except OSError:
            return None
        return data if len(data) == n else None


class Reader:
    """A promote's reader: what a page open fetched comes from there."""

    def __init__(self, inner, store, id):
        self.inner, self.store, self.id = inner, store, id

    def read_range(self, remote, off, n):
        got = self.store.get(self.id, off, n)
        return self.inner.read_range(remote, off, n) if got is None else got

    def __getattr__(self, k):
        return getattr(self.inner, k)
