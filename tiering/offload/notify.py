"""After a restore swap: tell the arr and Plex that a file at a path is a new one.

``notify_from_env()`` returns ``notify(row, new_share_path) -> dict`` for
``ops.restore_from_path``. It never raises: each part reports what it did in the dict
(``arr``, ``plex``), so a missing setting only means that part is skipped.

* Radarr (``row.kind == "movie"``) gets ``RescanMovie``, Sonarr (episodes) ``RescanSeries``
  (a row with no kind: see ``_kinds``),
  through ``POST /api/v3/command``. The id comes from the arr's own list: the item whose
  folder (mapped by ``TIERING_ARR_PATH_MAP``) holds the file, else the one with the row's
  ``imdb_id`` (movies) or ``tvdb_id`` (episodes) when exactly one matches.
* Plex gets a partial scan of the file's folder (``plex_watch.scan_path``) when ``PLEX_URL``
  and ``PLEX_TOKEN`` are set; otherwise that part is skipped and says so. Never while tierfs
  is not healthy (its ``/healthz``, see ``supervise.healthy``): the links would dangle, Plex
  would mark the items unavailable and an empty-trash would delete them with their watched
  state. The scan waits ``TIERING_NOTIFY_HEALTH_WAIT_S`` (default 60 s) for tierfs, then is
  deferred: the folder is kept and ``retry_pending_scans()`` (the runner calls it every pass)
  scans it once tierfs answers.

Environment: RADARR_URL, RADARR_API_KEY, SONARR_URL, SONARR_API_KEY (see register.py),
TIERING_ARR_PATH_MAP, TIERING_ARR_ALLOW_HTTP, PLEX_URL, PLEX_TOKEN, TIERFS_HTTP,
TIERING_NOTIFY_HEALTH_WAIT_S. Keys go in headers only,
and nothing here logs a URL or a key.
"""
from __future__ import annotations

import logging
import os
import threading
import time

from . import paths, plex_watch, register, supervise

log = logging.getLogger(__name__)

HEALTH_WAIT_S = 60.0  # a scan waits this long for tierfs before it is deferred
HEALTH_POLL_S = 3.0
PENDING_MAX_AGE = 24 * 3600.0  # a deferred scan older than this is dropped (the next pass of Plex finds the files)

_pending: dict = {}  # folder -> when its scan was deferred
_pending_mu = threading.Lock()


def tierfs_healthy(env=None) -> bool:
    """tierfs answers 200 on its /healthz (503 while it is not mounted)."""
    e = os.environ if env is None else env
    return supervise.healthy(supervise.local_url(e.get("TIERFS_HTTP"), "127.0.0.1:9109"))


def _wait_healthy(env, healthy, sleep) -> bool:
    try:
        limit = float(env.get("TIERING_NOTIFY_HEALTH_WAIT_S") or HEALTH_WAIT_S)
    except ValueError:
        limit = HEALTH_WAIT_S
    waited = 0.0
    while True:
        if healthy(env):
            return True
        if waited >= limit:
            return False
        sleep(HEALTH_POLL_S)
        waited += HEALTH_POLL_S


def retry_pending_scans(env=None, *, plex_scan=None, healthy=None, now=None) -> dict:
    """Scan the folders whose scan was deferred, but only while tierfs is healthy. Never
    raises. Returns {folder: result} for the folders it handled; nothing pending is no call."""
    with _pending_mu:
        folders = dict(_pending)
    if not folders:
        return {}
    e = os.environ if env is None else env
    t = time.time() if now is None else now
    out = {}
    if not (healthy or tierfs_healthy)(e):
        for f, ts in folders.items():
            if t - ts > PENDING_MAX_AGE:
                with _pending_mu:
                    _pending.pop(f, None)
                out[f] = "dropped: tierfs not healthy for a day"
        return out
    scan = plex_scan or plex_watch.scan_path
    for f in folders:
        try:
            scan(f)
            out[f] = "scanned folder"
            with _pending_mu:
                _pending.pop(f, None)
        except Exception as ex:  # noqa: BLE001  # kept: tried again next pass
            out[f] = f"failed: {type(ex).__name__}"
    return out


def _under(path: str, root: str) -> bool:
    root = (root or "").rstrip("/")
    return bool(root) and (path == root or path.startswith(root + "/"))


def find_item(client, kind: str, share_path: str, row: dict, pairs):
    """The arr item (movie or series) that owns `share_path`, or None."""
    items = client.get("/api/v3/movie" if kind == "movie" else "/api/v3/series") or []
    for it in items:
        if _under(share_path, register.map_path(str(it.get("path") or ""), pairs)):
            return it
    idk, rk = ("imdbId", row.get("imdb_id")) if kind == "movie" else ("tvdbId", row.get("tvdb_id"))
    if rk not in (None, ""):
        hits = [it for it in items if str(it.get(idk) or "") == str(rk)]
        if len(hits) == 1:
            return hits[0]
    return None


def _kinds(row: dict) -> list:
    """The arr kinds to ask, in order. Rows registered before register filled ``kind``
    have none: an episode number means Sonarr, otherwise Radarr first, then Sonarr
    (the arr's own folder list decides which one owns the path)."""
    kind = row.get("kind")
    if kind in ("movie", "episode"):
        return [kind]
    if row.get("season") is not None or row.get("episode") is not None:
        return ["episode"]
    return ["movie", "episode"]


def rescan(clients, kind: str, share_path: str, row: dict, pairs) -> str:
    cmd, idk = ("RescanMovie", "movieId") if kind == "movie" else ("RescanSeries", "seriesId")
    for c in clients:
        try:
            it = find_item(c, kind, share_path, row, pairs)
            if it is None:
                continue
            c.post("/api/v3/command", {"name": cmd, idk: it["id"]})
            return f"{cmd} {it['id']}"
        except register.ArrError as e:
            log.warning("restore: %s lookup failed: %s", cmd, e)
    return "skipped: no arr item owns this path"


def notify_from_env(env=None, *, radarrs=None, sonarrs=None, plex_scan=None, healthy=None,
                    sleep=time.sleep):
    e = os.environ if env is None else env
    if radarrs is None and sonarrs is None:
        try:
            radarrs, sonarrs = register.clients_from_env(e)
        except register.ArrError as ex:
            log.warning("restore: arr settings unusable: %s", ex)
            radarrs, sonarrs = [], []
    scan = plex_scan or plex_watch.scan_path
    pairs = paths.parse_path_map(e.get("TIERING_ARR_PATH_MAP") or "")

    def notify(row, new_share_path):
        out = {}
        kinds = _kinds(row)
        tries = [(k, radarrs if k == "movie" else sonarrs) for k in kinds]
        tries = [(k, cl) for k, cl in tries if cl]
        if not tries:
            out["arr"] = "skipped: no arr client for this kind"
        else:
            try:
                for k, cl in tries:
                    out["arr"] = rescan(cl, k, new_share_path, row, pairs)
                    if not out["arr"].startswith("skipped"):
                        break
            except Exception as ex:
                out["arr"] = f"failed: {type(ex).__name__}"
        if not (e.get("PLEX_URL") and e.get("PLEX_TOKEN")) and plex_scan is None:
            out["plex"] = "skipped: PLEX_URL and PLEX_TOKEN are not set"
        else:
            folder = os.path.dirname(new_share_path)
            try:
                if not _wait_healthy(e, healthy or tierfs_healthy, sleep):
                    with _pending_mu:
                        _pending.setdefault(folder, time.time())
                    log.warning("restore: tierfs is not healthy; the Plex scan is deferred")
                    out["plex"] = "deferred: tierfs is not healthy"
                    return out
                sec = scan(folder)
                out["plex"] = "scanned folder" if sec else "skipped: no Plex section holds the folder"
            except Exception as ex:
                out["plex"] = f"failed: {type(ex).__name__}"
        return out
    return notify


class ArrSync:
    """What the arr knows of a swapped file. `rescan(row, share)` is the same RescanMovie or
    RescanSeries as a restore sends; `check(row, share, size)` reads the arr's own file records
    of the item that owns `share` and says "synced" when one is at that path with that size,
    "pending" when the item is there but its record is not the new file yet, "no_arr" when no
    client is configured or no arr item owns the path (nothing to wait for), "unknown" when an
    arr could not be asked (asked again later). Nothing here changes an arr record: the arr's own
    rescan (not an import or a rename) does, so its quality and release name stay the old ones."""

    def __init__(self, radarrs, sonarrs, pairs):
        self.radarrs, self.sonarrs, self.pairs = radarrs or [], sonarrs or [], pairs

    def _clients(self, row):
        out = []
        for k in _kinds(row):
            out += [(k, c) for c in (self.radarrs if k == "movie" else self.sonarrs)]
        return out

    def check(self, row, share, size):
        seen = False
        for kind, c in self._clients(row):
            try:
                it = find_item(c, kind, share, row, self.pairs)
                if it is None:
                    continue
                seen = True
                path, key = (("/api/v3/moviefile", "movieId") if kind == "movie"
                             else ("/api/v3/episodefile", "seriesId"))
                for f in c.get(path, **{key: it["id"]}) or []:
                    mapped = register.map_path(str(f.get("path") or ""), self.pairs)
                    if mapped == share and int(f.get("size") or -1) == int(size):
                        return "synced"
            except register.ArrError as e:
                log.warning("arr check failed: %s", e)
                return "unknown"
        return "pending" if seen else "no_arr"


def arr_sync_from_env(env=None, *, radarrs=None, sonarrs=None):
    e = os.environ if env is None else env
    if radarrs is None and sonarrs is None:
        try:
            radarrs, sonarrs = register.clients_from_env(e)
        except register.ArrError as ex:
            log.warning("arr settings unusable: %s", ex)
            radarrs, sonarrs = [], []
    return ArrSync(radarrs, sonarrs, paths.parse_path_map(e.get("TIERING_ARR_PATH_MAP") or ""))
