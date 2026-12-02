"""After a restore swap: tell the arr and Plex that a file at a path is a new one.

``notify_from_env()`` returns ``notify(row, new_share_path) -> dict`` for
``ops.restore_from_path``. It never raises: each part reports what it did in the dict
(``arr``, ``plex``), so a missing setting only means that part is skipped.

* Radarr (``row.kind == "movie"``) gets ``RescanMovie`` (one movie), Sonarr (episodes)
  ``RescanSeries`` (Sonarr has no narrower disk-rescan command than one series; a row with no
  kind: see ``_kinds``),
  through ``POST /api/v3/command``. The id comes from the arr's own list: the item whose
  folder (mapped by ``TIERING_ARR_PATH_MAP``) holds the file, else the one with the row's
  ``imdb_id`` (movies) or ``tvdb_id`` (episodes) when exactly one matches.
* Every arr and Plex scan waits for the whole stack: tierfs's /healthz AND AltMount's WebDAV
  (``stack_healthy``). A scan while either is down would let the arr or Plex see dangling links
  and drop the file records (MissingFromDisk). An unhealthy stack defers the scan; the runner's
  ``retry_pending_scans()`` runs it once healthy. ``arr_guard`` covers the arrs' own scheduled
  refresh the same way.
* Plex gets a partial scan of the file's folder (``plex_watch.scan_path``) when ``PLEX_URL``
  and ``PLEX_TOKEN`` are set; otherwise that part is skipped and says so. Never while the stack
  is not healthy (tierfs ``/healthz``, see ``supervise.healthy``): the links would dangle, Plex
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
_pending_arr: dict = {}  # (client id, command name, item id) -> (deferred at, client, body)
_pending_mu = threading.Lock()


def tierfs_healthy(env=None) -> bool:
    """tierfs answers 200 on its /healthz (503 while it is not mounted)."""
    e = os.environ if env is None else env
    return supervise.healthy(supervise.local_url(e.get("TIERFS_HTTP"), "127.0.0.1:9109"))


def altmount_healthy(env=None) -> bool:
    """AltMount's WebDAV answers a PROPFIND (depth 0) on its base. True when no WebDAV base is
    configured: there is nothing to wait for."""
    e = os.environ if env is None else env
    base = e.get("TIERFS_REMOTE_BASE") or ""
    if not base:
        return True
    try:
        from . import altmount
        h = altmount._Http(base, 5.0)
        hdr = {"Depth": "0"}
        user, pw = e.get("TIERFS_REMOTE_USER", ""), e.get("TIERFS_REMOTE_PASS", "")
        if user or pw:
            import base64
            hdr["Authorization"] = "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()
        conn, resp = h.open("PROPFIND", "/", hdr, None)
        try:
            resp.read(1024)
            return resp.status in (200, 207)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001  # refused, timed out, bad answer: not healthy
        return False


def stack_healthy(env=None) -> bool:
    """tierfs and AltMount both answer: only then can an arr or Plex scan see live links."""
    return tierfs_healthy(env) and altmount_healthy(env)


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
    """Run the arr commands and Plex folder scans that were deferred, but only while the stack
    (tierfs and AltMount) is healthy. Never raises. Returns {folder or command: result} for what
    it handled; nothing pending is no call."""
    with _pending_mu:
        folders = dict(_pending)
        cmds = dict(_pending_arr)
    if not folders and not cmds:
        return {}
    e = os.environ if env is None else env
    t = time.time() if now is None else now
    out = {}
    if not (healthy or stack_healthy)(e):
        for f, ts in folders.items():
            if t - ts > PENDING_MAX_AGE:
                with _pending_mu:
                    _pending.pop(f, None)
                out[f] = "dropped: tierfs not healthy for a day"
        for k, (ts, _c, body) in cmds.items():
            if t - ts > PENDING_MAX_AGE:
                with _pending_mu:
                    _pending_arr.pop(k, None)
                out[body["name"]] = "dropped: stack not healthy for a day"
        return out
    for k, (_ts, c, body) in cmds.items():
        try:
            c.post("/api/v3/command", body)
            out[body["name"]] = "posted"
            with _pending_mu:
                _pending_arr.pop(k, None)
        except Exception as ex:  # noqa: BLE001  # kept: tried again next pass
            out[body["name"]] = f"failed: {type(ex).__name__}"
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


def plan(clients, kind: str, share_path: str, row: dict, pairs):
    """(client, command body, label) for the narrowest arr command that covers this file:
    RescanMovie for the one movie, RescanSeries for the one series. None when no arr item owns
    the path. Read-only: nothing is posted."""
    cmd, idk = ("RescanMovie", "movieId") if kind == "movie" else ("RescanSeries", "seriesId")
    for c in clients:
        try:
            it = find_item(c, kind, share_path, row, pairs)
            if it is None:
                continue
            return c, {"name": cmd, idk: it["id"]}, f"{cmd} {it['id']}"
        except register.ArrError as e:
            log.warning("restore: %s lookup failed: %s", cmd, e)
    return None


def rescan(clients, kind: str, share_path: str, row: dict, pairs) -> str:
    p = plan(clients, kind, share_path, row, pairs)
    if p is None:
        return "skipped: no arr item owns this path"
    c, body, label = p
    c.post("/api/v3/command", body)
    return label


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
    check = healthy or stack_healthy

    def notify(row, new_share_path):
        out = {}
        kinds = _kinds(row)
        tries = [(k, radarrs if k == "movie" else sonarrs) for k in kinds]
        tries = [(k, cl) for k, cl in tries if cl]
        job = None
        if not tries:
            out["arr"] = "skipped: no arr client for this kind"
        else:
            try:  # the lookups only read; nothing is posted before the health gate below
                for k, cl in tries:
                    job = plan(cl, k, new_share_path, row, pairs)
                    if job:
                        break
                if job is None:
                    out["arr"] = "skipped: no arr item owns this path"
            except Exception as ex:
                out["arr"] = f"failed: {type(ex).__name__}"
        plex_on = bool(e.get("PLEX_URL") and e.get("PLEX_TOKEN")) or plex_scan is not None
        if not plex_on:
            out["plex"] = "skipped: PLEX_URL and PLEX_TOKEN are not set"
        if job is None and not plex_on:
            return out
        folder = os.path.dirname(new_share_path)
        try:
            ok = _wait_healthy(e, check, sleep)
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:
            with _pending_mu:
                if job is not None:
                    c, body, _l = job
                    _pending_arr.setdefault((id(c), body["name"], body.get("movieId", body.get("seriesId"))),
                                            (time.time(), c, body))
                if plex_on:
                    _pending.setdefault(folder, time.time())
            log.warning("restore: tierfs or AltMount is not healthy; the arr and Plex scans are deferred")
            if job is not None:
                out["arr"] = "deferred: stack is not healthy"
            if plex_on:
                out["plex"] = "deferred: tierfs is not healthy"
            return out
        if job is not None:
            c, body, label = job
            try:
                c.post("/api/v3/command", body)
                out["arr"] = label
            except Exception as ex:
                out["arr"] = f"failed: {type(ex).__name__}"
        if plex_on:
            try:
                sec = scan(folder)
                out["plex"] = "scanned folder" if sec else "skipped: no Plex section holds the folder"
            except Exception as ex:
                out["plex"] = f"failed: {type(ex).__name__}"
        return out
    return notify
