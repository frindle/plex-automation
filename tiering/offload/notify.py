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
    start = time.monotonic()
    while True:
        if healthy(env):
            return True
        # the health calls take time too (timeouts): count the real clock as well as the sleeps
        if max(waited, time.monotonic() - start) >= limit:
            return False
        sleep(HEALTH_POLL_S)
        waited += HEALTH_POLL_S


PENDING_KV = "notify_pending"


def _open_db(env, db):
    """The state db, or None (no TIERING_DB, e.g. a test or a bare call)."""
    if db is not None:
        return db
    path = (env or {}).get("TIERING_DB")
    if not path:
        return None
    try:
        from . import state as st
        return st.open_db(path)
    except Exception:  # noqa: BLE001
        return None


def _load(db) -> dict:
    out = {"arr": {}, "plex": {}}
    if db is None:
        return out
    try:
        from . import state as st
        v = st.kv_get(db, PENDING_KV, {}) or {}
        out["arr"], out["plex"] = dict(v.get("arr") or {}), dict(v.get("plex") or {})
    except Exception:  # noqa: BLE001
        pass
    return out


def _save(db, store) -> None:
    if db is None:
        return
    try:
        from . import state as st
        st.kv_set(db, PENDING_KV, store)
    except Exception:  # noqa: BLE001
        log.warning("notify: could not save the deferred scans")


def _cmd_key(c, body) -> str:
    return f"{register.client_id(c)}|{body['name']}|{body.get('movieId', body.get('seriesId'))}"


def _defer(db, c, body, folder, now) -> None:
    """Remember a deferred arr command and Plex folder (in memory and in the state db)."""
    with _pending_mu:
        if c is not None:
            _pending_arr.setdefault(_cmd_key(c, body), (now, c, body))
        if folder is not None:
            _pending.setdefault(folder, now)
    if db is not None:
        store = _load(db)
        if c is not None:
            store["arr"].setdefault(_cmd_key(c, body), {"ts": now, "body": body})
        if folder is not None:
            store["plex"].setdefault(folder, now)
        _save(db, store)


def retry_pending_scans(env=None, *, plex_scan=None, healthy=None, now=None, db=None) -> dict:
    e = os.environ if env is None else env
    own = db is None and bool(e.get("TIERING_DB"))
    d = _open_db(e, db)
    try:
        return _retry(e, d, plex_scan, healthy, now)
    finally:
        if own and d is not None:
            d.close()


def _retry(e, db, plex_scan, healthy, now) -> dict:
    """Run the arr commands and Plex folder scans that were deferred, but only while the stack
    (tierfs and AltMount) is healthy. Never raises. Returns {command and item id, or folder:
    result} for what it handled; nothing pending is no call. Commands and folders kept in the
    state db by an earlier process are run too."""
    store = _load(db)
    with _pending_mu:
        folders = dict(_pending)
        cmds = dict(_pending_arr)
    for f, ts in store["plex"].items():
        folders.setdefault(f, ts)
    stored_only = {k: v for k, v in store["arr"].items() if k not in cmds}
    if not folders and not cmds and not stored_only:
        return {}
    t = time.time() if now is None else now
    out = {}
    if stored_only:
        try:
            by_id = {register.client_id(c): c for _n, c in register.named_clients(e)}
        except Exception:  # noqa: BLE001
            by_id = {}
        for k, v in stored_only.items():
            c = by_id.get(k.split("|", 1)[0])
            if c is not None:
                cmds[k] = (v.get("ts", t), c, v["body"])
    label = lambda body: f"{body['name']} {body.get('movieId', body.get('seriesId'))}"  # noqa: E731

    def forget(k=None, folder=None):
        with _pending_mu:
            _pending_arr.pop(k, None)
            _pending.pop(folder, None)
        if db is not None:
            s2 = _load(db)
            s2["arr"].pop(k, None)
            s2["plex"].pop(folder, None)
            _save(db, s2)

    if not (healthy or stack_healthy)(e):
        for f, ts in folders.items():
            if t - ts > PENDING_MAX_AGE:
                forget(folder=f)
                out[f] = "dropped: stack not healthy for a day"
        aged = set(k for k, (ts, _c, _b) in cmds.items() if t - ts > PENDING_MAX_AGE)
        aged |= {k for k, v in stored_only.items() if t - v.get("ts", t) > PENDING_MAX_AGE}
        for k in aged:
            forget(k)
            body = (cmds.get(k) or (0, 0, store["arr"].get(k, {}).get("body") or {"name": "?"}))[2]
            out[label(body)] = "dropped: stack not healthy for a day"
        return out
    for k, (_ts, c, body) in cmds.items():
        try:
            c.post("/api/v3/command", body)
            out[label(body)] = "posted"
            forget(k)
        except Exception as ex:  # noqa: BLE001  # kept: tried again next pass
            out[label(body)] = f"failed: {type(ex).__name__}"
    scan = plex_scan or plex_watch.scan_path
    for f in folders:
        try:
            scan(f)
            out[f] = "scanned folder"
            forget(folder=f)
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
                    sleep=time.sleep, db=None):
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
            c, body = (job[0], job[1]) if job is not None else (None, None)
            own = db is None and bool(e.get("TIERING_DB"))
            d = _open_db(e, db)
            try:
                _defer(d, c, body, folder if plex_on else None, time.time())
            finally:
                if own and d is not None:
                    d.close()
            log.warning("restore: tierfs or AltMount is not healthy; the arr and Plex scans are deferred")
            if job is not None:
                out["arr"] = "deferred: stack is not healthy"
            if plex_on:
                out["plex"] = "deferred: stack is not healthy"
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
