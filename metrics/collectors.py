"""Builders (pure: raw API payload -> line-protocol lines) and fetchers (HTTP / sqlite / disk) per measurement.

Tags are low-cardinality only (app, protocol, indexer, client, quality, resolution, freeleech, outcome, status, state, folder, type; media_release_lag: type, resolution, freeleech). Never a title,
path, hash or downloadId as a tag. Nothing here logs; callers log counts only.
"""
import datetime as dt
import http.cookiejar
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import urllib.request

from influx import emit, fnum, hash_offset_ns, inum, slot_ns

HTTP_TIMEOUT = 20.0
PENDING_MAX_AGE_S = 14 * 86400
STUCK_IMPORT_PENDING_S = 3600
HISTORY_PAGE = 1000
HISTORY_MAX_PAGES = 500
TORRENT_MAP_MAX_AGE_S = 90 * 86400
M_GRAB, M_ARR, M_SAB, M_SYNC, M_PLEX, M_OFFLOAD, M_LAG = (
    "media_grab", "media_arr_state", "media_sab", "media_sync", "media_plex", "media_offload", "media_release_lag")
M_TIERFS = "media_tierfs"
MiB = 1024 * 1024


class SourceMissing(Exception):
    """A source cannot run: its env vars or mounts are absent. The message names variables or mounts only."""


# ------------------------------------------------------------ small helpers
def tagval(v, default="unknown"):
    s = re.sub(r"[^A-Za-z0-9 _.()+\-]", "", str(v if v is not None else "").strip())[:40].strip()
    return s or default


def parse_iso(s):
    """RFC3339 ('...Z', optional fraction or offset) -> epoch seconds, or None."""
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)?$", str(s or ""))
    if not m:
        return None
    try:
        base = dt.datetime.fromisoformat(m.group(1) + (m.group(3) if m.group(3) not in (None, "Z") else "+00:00"))
    except ValueError:
        return None
    return base.timestamp() + float(m.group(2) or 0)


def http_json(url, headers=None, timeout=HTTP_TIMEOUT, data=None, opener=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST" if data is not None else "GET")
    with (opener.open(req, timeout=timeout) if opener else urllib.request.urlopen(req, timeout=timeout)) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def first_env(env, *names):
    for n in names:
        v = (env.get(n) or "").strip()
        if v:
            return v
    return ""


def require(env, label, *names):
    v = first_env(env, *names)
    if not v:
        raise SourceMissing(f"{label}: set {' or '.join(names)}")
    return v


# ------------------------------------------------------------ media_grab
def protocol_of(rec):
    data = rec.get("data") or {}
    p = str(data.get("protocol", "")).strip().lower()
    if p in ("1", "usenet"):
        return "usenet"
    if p in ("2", "torrent"):
        return "torrent"
    did = str(rec.get("downloadId") or "").lower()
    if did.startswith("sabnzbd_nzo_"):
        return "usenet"
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", did):
        return "torrent"
    return "unknown"


def freeleech_of(flags):
    """indexerFlags as int, numeric string, or enum names joined with ', ' -> '1' only for full freeleech (bit 0).

    Radarr names that flag G_Freeleech, Sonarr names it Freeleech; Freeleech75/25 and Halfleech are not freeleech.
    """
    if flags is None or isinstance(flags, bool):
        return "0"
    if isinstance(flags, (int, float)):
        return "1" if int(flags) & 1 else "0"
    if isinstance(flags, (list, tuple)):
        flags = ", ".join(str(f) for f in flags)
    s = str(flags).strip()
    if re.fullmatch(r"\d+", s):
        return "1" if int(s) & 1 else "0"
    return "1" if {"G_Freeleech", "Freeleech"} & {x.strip() for x in re.split(r"[,|]", s)} else "0"


def resolution_of(quality):
    """quality.quality {resolution:int, name} -> 2160p / 1080p / 720p / sd / unknown."""
    q = (quality or {}).get("quality") or {}
    res = inum(q.get("resolution")) or 0
    if res >= 2160:
        return "2160p"
    if res == 1080:
        return "1080p"
    if res == 720:
        return "720p"
    if res > 0:
        return "sd"
    m = re.search(r"(2160|1080|720|480|576)p", str(q.get("name") or ""))
    if not m:
        return "unknown"
    return {"2160": "2160p", "1080": "1080p", "720": "720p"}.get(m.group(1), "sd")


def _grab_entry(app, rec, t):
    data = rec.get("data") or {}
    pub = parse_iso(data.get("publishedDate"))
    return {
        "t": t,
        "app": app,
        "protocol": protocol_of(rec),
        "indexer": tagval(data.get("indexer")),
        "client": tagval(data.get("downloadClientName") or data.get("downloadClient")),
        "quality": tagval(((rec.get("quality") or {}).get("quality") or {}).get("name")),
        "resolution": resolution_of(rec.get("quality")),
        "freeleech": freeleech_of(data.get("indexerFlags")),
        "size": inum(data.get("size")),
        "r2g": None if pub is None else (t - pub) / 60.0,
        "did": str(rec.get("downloadId") or ""),
    }


def grab_line(entry, outcome, g2i_min, lines):
    ts = int(entry["t"]) * 1_000_000_000 + hash_offset_ns(entry["did"] or f"{entry['app']}{entry['t']}")
    emit(lines, M_GRAB,
         {"app": entry["app"], "protocol": entry["protocol"], "indexer": entry["indexer"],
          "client": entry["client"], "quality": entry["quality"],
          "resolution": entry.get("resolution") or "unknown", "freeleech": entry.get("freeleech") or "unknown",
          "outcome": outcome},
         {"size_bytes": entry["size"], "release_to_grab_min": fnum(entry["r2g"]),
          "grab_to_import_min": fnum(g2i_min)}, ts)


def process_history(app, records, st, now):
    """Fold new history records (any order) into `st` and return the media_grab lines that became final.

    st = {"last_id": int, "pending": {key: entry}, "torrents": {hash: [app, grab_epoch]}}. A grab is written once it is
    resolved (imported / failed, joined on downloadId) or, unresolved, 14 days after the grab (outcome=pending). It is
    never written earlier, so outcome (a tag) never leaves a stale duplicate series behind. Mutates `st`.
    """
    pending = st.setdefault("pending", {})
    torrents = st.setdefault("torrents", {})
    last = int(st.get("last_id") or 0)
    lines = []
    for rec in sorted((r for r in records if inum(r.get("id")) is not None), key=lambda r: r["id"]):
        rid = int(rec["id"])
        last = max(last, rid)
        et = rec.get("eventType")
        t = parse_iso(rec.get("date"))
        if t is None or et not in ("grabbed", "downloadFolderImported", "downloadFailed"):
            continue
        key = str(rec.get("downloadId") or "").lower() or f"id{rid}"
        if et == "grabbed":
            if key in pending:
                continue
            pending[key] = _grab_entry(app, rec, t)
            if pending[key]["protocol"] == "torrent" and not key.startswith("id"):
                torrents[key] = [app, t]
            continue
        ent = pending.get(key)
        if ent is None:
            continue
        if et == "downloadFolderImported":
            grab_line(ent, "imported", max(0.0, (t - ent["t"]) / 60.0), lines)
        else:
            grab_line(ent, "failed", None, lines)
        del pending[key]
    for key in [k for k, e in pending.items() if now - e["t"] > PENDING_MAX_AGE_S]:
        grab_line(pending.pop(key), "pending", None, lines)
    for h in [h for h, v in torrents.items() if now - v[1] > TORRENT_MAP_MAX_AGE_S]:
        del torrents[h]
    st["last_id"] = last
    return lines


def fetch_history(base, key, last_id, get=http_json):
    """New history records (id > last_id), paged newest first; stops at the first page that reaches last_id."""
    out, seen = [], set()
    for page in range(1, HISTORY_MAX_PAGES + 1):
        q = urllib.parse.urlencode({"page": page, "pageSize": HISTORY_PAGE, "sortKey": "date",
                                    "sortDirection": "descending"})
        doc = get(f"{base}/api/v3/history?{q}", headers={"X-Api-Key": key})
        recs = doc.get("records") or []
        for r in recs:
            if inum(r.get("id")) is not None and r["id"] > last_id and r["id"] not in seen:
                seen.add(r["id"])
                out.append(r)
        if not recs or len(recs) < HISTORY_PAGE or min(inum(r.get("id")) or 0 for r in recs) <= last_id:
            break
    return out


# ------------------------------------------------------------ media_arr_state
def build_arr_state(app, queue_records, missing_total, cutoff_total, now):
    ts = slot_ns(now, 300)
    out = []
    combos, stuck = {}, 0
    for q in queue_records or []:
        status = tagval(q.get("status"), "unknown").lower()
        state = tagval(q.get("trackedDownloadState"), "none").lower()
        combos[(status, state)] = combos.get((status, state), 0) + 1
        added = parse_iso(q.get("added"))
        warn = str(q.get("trackedDownloadStatus") or "").lower() == "warning" or status == "warning"
        old_import = (str(q.get("trackedDownloadState") or "").lower() == "importpending"
                      and added is not None and now - added > STUCK_IMPORT_PENDING_S)
        if warn or old_import:
            stuck += 1
    for (status, state), n in sorted(combos.items()):
        emit(out, M_ARR, {"app": app, "status": status, "state": state}, {"queue_items": n}, ts)
    emit(out, M_ARR, {"app": app},
         {"queue_total": len(queue_records or []), "stuck": stuck,
          "missing": inum(missing_total), "cutoff_unmet": inum(cutoff_total)}, ts)
    return out


def fetch_arr_state(base, key, app, get=http_json):
    h = {"X-Api-Key": key}
    qs = {"page": 1, "pageSize": 1000}
    if app == "sonarr":
        qs["includeUnknownSeriesItems"] = "true"
    queue = get(f"{base}/api/v3/queue?{urllib.parse.urlencode(qs)}", headers=h)
    one = urllib.parse.urlencode({"page": 1, "pageSize": 1})
    miss = get(f"{base}/api/v3/wanted/missing?{one}", headers=h)
    cut = get(f"{base}/api/v3/wanted/cutoff?{one}", headers=h)
    return queue.get("records") or [], miss.get("totalRecords"), cut.get("totalRecords")


# ------------------------------------------------------------ media_sab
def sab_repaired(slot):
    for stage in slot.get("stage_log") or []:
        if str(stage.get("name", "")).lower() == "repair":
            for a in stage.get("actions") or []:
                if str(a).lower().startswith("repaired"):
                    return True
    return False


def build_sab(queue_doc, status_doc, history_doc, now, window_s=86400):
    """queue_doc: mode=queue; status_doc: mode=fullstatus (or None); history_doc: mode=history."""
    ts = slot_ns(now, 60)
    q = (queue_doc or {}).get("queue") or {}
    f = {
        "speed_bps": None if fnum(q.get("kbpersec")) is None else int(fnum(q.get("kbpersec")) * 1024),
        "queue_bytes": None if fnum(q.get("mbleft")) is None else int(fnum(q.get("mbleft")) * MiB),
        "queue_items": inum(q.get("noofslots_total", q.get("noofslots"))),
        "paused": None if q.get("paused") is None else int(bool(q.get("paused"))),
    }
    servers = ((status_doc or {}).get("status") or {}).get("servers")
    if isinstance(servers, list):
        f["connections"] = sum(inum(s.get("serveractiveconn")) or 0 for s in servers if isinstance(s, dict))
    slots = ((history_doc or {}).get("history") or {}).get("slots")
    if isinstance(slots, list):
        recent = [s for s in slots if (fnum(s.get("completed")) or 0) >= now - window_s]
        f["failed_24h"] = sum(1 for s in recent if str(s.get("status", "")).lower() == "failed")
        f["repaired_24h"] = sum(1 for s in recent if sab_repaired(s))
    out = []
    emit(out, M_SAB, {}, f, ts)
    return out


def fetch_sab(url, key, get=http_json):
    base = url.rstrip("/") + "/api?"

    def call(mode, **kw):
        return get(base + urllib.parse.urlencode({"mode": mode, "output": "json", "apikey": key, **kw}))

    queue = call("queue", limit=1)
    try:
        status = call("fullstatus", skip_dashboard=1)
    except Exception:  # noqa: BLE001 - connections are optional
        status = None
    try:
        hist = call("history", limit=500)
    except Exception:  # noqa: BLE001
        hist = None
    return queue, status, hist


# ------------------------------------------------------------ media_plex
def build_plex(sessions_doc, now):
    ts = slot_ns(now, 60)
    meta = ((sessions_doc or {}).get("MediaContainer") or {}).get("Metadata") or []
    direct_play = direct_stream = transcode = bw = 0
    for m in meta:
        t = m.get("TranscodeSession")
        if t:
            if str(t.get("videoDecision", "")).lower() == "transcode":
                transcode += 1
            else:
                direct_stream += 1
        else:
            direct_play += 1
        bw += inum((m.get("Session") or {}).get("bandwidth")) or 0
    out = []
    emit(out, M_PLEX, {}, {"streams": len(meta), "direct_play": direct_play, "direct_stream": direct_stream,
                           "transcode": transcode, "bandwidth_kbps": bw}, ts)
    return out


CLIENT_REPEAT_S = 3600


def client_lines(sessions_doc, seen, now):
    """One line per Plex client (Player.machineIdentifier) not logged in the last CLIENT_REPEAT_S; `seen` {id: t} is
    updated in place. The error digest (private) reads these lines from Loki to name a device; they never go to Influx."""
    meta = ((sessions_doc or {}).get("MediaContainer") or {}).get("Metadata") or []
    out = []
    for m in meta:
        p = m.get("Player") or {}
        cid = str(p.get("machineIdentifier") or "").strip()
        if not cid or now - seen.get(cid, -CLIENT_REPEAT_S) < CLIENT_REPEAT_S:
            continue
        seen[cid] = now
        f = [" ".join(str(p.get(k) or "").split()) for k in ("title", "product", "platform", "address")]
        out.append("plex client %s = %s (%s, %s), address %s, local %s" % (cid, *f, bool(p.get("local"))))
    for k in [k for k, t in seen.items() if now - t > 2 * CLIENT_REPEAT_S]:
        del seen[k]
    return out


def fetch_plex(url, token, get=http_json):
    return get(url.rstrip("/") + "/status/sessions", headers={"Accept": "application/json", "X-Plex-Token": token})


# ------------------------------------------------------------ media_sync
def parse_ledger(text):
    """grab-sync.tsv: hash, epoch landed, path (tab separated) -> [(hash_lower, landed_epoch)] (path dropped)."""
    out = []
    for ln in (text or "").splitlines():
        parts = ln.split("\t")
        if len(parts) < 2 or not parts[0].strip():
            continue
        try:
            out.append((parts[0].strip().lower(), int(float(parts[1]))))
        except ValueError:
            continue
    return out


def build_sync(entries, torrents, completed, now):
    """entries: [(hash, landed)]; torrents: {hash: [app, grab_epoch]}; completed: {hash: epoch} (Deluge) or None."""
    out = []
    for h, landed in entries:
        app, grab_t = (torrents.get(h) or [None, None])
        f = {"landed": 1,
             "grab_to_land_min": None if grab_t is None else max(0.0, (landed - grab_t) / 60.0)}
        done = (completed or {}).get(h)
        if done:
            f["complete_to_land_min"] = max(0.0, (landed - done) / 60.0)
        emit(out, M_SYNC, {"app": app}, f, landed * 1_000_000_000 + hash_offset_ns(h))
    return out


class DelugeClient:
    def __init__(self, url, password):
        self.url, self._pw = url.rstrip("/"), password
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def _rpc(self, method, params):
        body = json.dumps({"method": method, "params": params, "id": 1}).encode()
        return http_json(f"{self.url}/json", {"Content-Type": "application/json"}, 15, body, self.opener).get("result")

    def completed_times(self):
        if not self._rpc("auth.login", [self._pw]):
            raise RuntimeError("deluge login refused")
        res = self._rpc("core.get_torrents_status", [{}, ["completed_time"]]) or {}
        return {h.lower(): v["completed_time"] for h, v in res.items()
                if isinstance(v, dict) and fnum(v.get("completed_time"))}


# ------------------------------------------------------------ media_sync: Downloads folder sizes
_RELEASE_RE = re.compile(r"\d{4}|S\d\dE\d\d|\d{3,4}p|\.", re.I)


def folder_ok(name):
    """A fixed top-level folder name (Complete, Incomplete, ...), not a release name."""
    return bool(re.fullmatch(r"[A-Za-z][A-Za-z _\-]{0,23}", name)) and not _RELEASE_RE.search(name)


def lower_io_priority():
    try:
        os.nice(10)
    except (OSError, AttributeError):
        pass
    try:
        subprocess.run(["ionice", "-c", "3", "-p", str(threading.get_native_id())], timeout=5,
                       capture_output=True, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def dir_size(path, deadline):
    """(bytes, files, complete) of a tree; stops at the deadline (complete False). Symlinks are not followed."""
    total = files = 0
    stack = [path]
    while stack:
        if time.monotonic() > deadline:
            return total, files, False
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_size
                            files += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return total, files, True


def fetch_folder_sizes(root, timeout_s):
    lower_io_priority()
    deadline = time.monotonic() + timeout_s
    res = {}
    with os.scandir(root) as it:
        names = sorted(e.name for e in it if e.is_dir(follow_symlinks=False))
    for n in names:
        if folder_ok(n):
            res[n] = dir_size(os.path.join(root, n), deadline)
    return res


def build_folder_sizes(sizes, now):
    ts = slot_ns(now, 1800)
    out = []
    for name, (b, files, complete) in sorted(sizes.items()):
        emit(out, M_SYNC, {"folder": name}, {"size_bytes": int(b), "files": int(files), "partial": int(not complete)}, ts)
    return out


# ------------------------------------------------------------ media_offload
# kinds counted for the last 24 h only: promotes, live rebuilds ("stitched") and the ways either goes wrong
EV_24H = ("promote_start", "promoted", "stitched", "failed", "restore_failed", "promote_short_read",
          "promote_short_remote", "promote_read_error", "promote_unreadable_remote", "promote_stub_damaged",
          "promote_stub_unrepairable", "lost_exact_file", "lost_restore_failed",
          "parity_repaired", "parity_repair_failed")
ENCODERS = ("libx265", "nvenc", "qsv", "copy", "other")


def encoder_of(v):
    """One of ENCODERS (a fixed tag set) for whatever the stitch report names."""
    if isinstance(v, (list, tuple)):
        v = v[0] if v else ""
    v = str(v or "").lower()
    return next((e for e in ENCODERS[:4] if e in v), "other")


def read_offload(db_path, now):
    """Read the tiering sqlite db read-only. WAL on a read-only mount may refuse mode=ro: retry with immutable=1."""
    last_err = None
    for query in ("mode=ro", "immutable=1"):
        uri = "file:" + urllib.parse.quote(os.fspath(db_path)) + "?" + query
        try:
            db = sqlite3.connect(uri, uri=True, timeout=10)
            try:
                states, sbytes = {}, {}
                for st, n, b in db.execute("SELECT state, COUNT(*), COALESCE(SUM(size), 0) FROM files GROUP BY state"):
                    states[st], sbytes[st] = n, b
                lo = db.execute("SELECT MIN(last_check_ts), MIN(last_stat_ok_ts) FROM files "
                                "WHERE state='offloaded'").fetchone()
                size = db.execute("SELECT COALESCE(SUM(size), 0) FROM files WHERE state='offloaded'").fetchone()[0]
                ev = {}
                for kind, total, recent in db.execute(
                        "SELECT kind, COUNT(*), SUM(ts >= ?) FROM events WHERE kind IN "
                        "('restore_done','redownload_requested','bad_chunk') GROUP BY kind", (now - 86400,)):
                    ev[kind] = (total, recent or 0)
                for kind, recent in db.execute(
                        "SELECT kind, COUNT(*) FROM events WHERE ts >= ? AND kind IN (%s) GROUP BY kind"
                        % ",".join("?" * len(EV_24H)), (now - 86400, *EV_24H)):
                    ev[kind] = (recent, recent)
                pieces = []
                for (detail,) in db.execute("SELECT detail FROM events WHERE kind='stitched' AND ts >= ?",
                                            (now - 86400,)):
                    try:
                        pieces += [p for p in json.loads(detail).get("report") or [] if isinstance(p, dict)]
                    except (ValueError, AttributeError):
                        pass
            finally:
                db.close()
            try:
                st = os.statvfs(os.path.dirname(os.path.abspath(os.fspath(db_path))))
                free = st.f_bavail * st.f_frsize
            except OSError:
                free = None
            return {"states": states, "state_bytes": sbytes, "offloaded_bytes": size, "events": ev, "free_bytes": free,
                    "check_age_s": None if lo[0] is None else now - lo[0],
                    "stat_ok_age_s": None if lo[1] is None else now - lo[1], "pieces": pieces}
        except sqlite3.Error as e:
            last_err = e
    raise RuntimeError(f"tiering db unreadable: {type(last_err).__name__}")


def build_offload(data, now):
    ts = slot_ns(now, 900)
    out = []
    for state, n in sorted((data.get("states") or {}).items()):
        emit(out, M_OFFLOAD, {"state": tagval(state)},
             {"files": inum(n), "gb": (fnum((data.get("state_bytes") or {}).get(state)) or 0.0) / 1e9}, ts)
    ev = data.get("events") or {}

    def cnt(kind, i):
        return inum((ev.get(kind) or (0, 0))[i]) or 0
    emit(out, M_OFFLOAD, {},
         {"offloaded_gb": (fnum(data.get("offloaded_bytes")) or 0.0) / 1e9,
          "restore_count": cnt("restore_done", 0), "restore_24h": cnt("restore_done", 1),
          "redownload_count": cnt("redownload_requested", 0), "redownload_24h": cnt("redownload_requested", 1),
          "stream_fail_count": cnt("bad_chunk", 0), "stream_fail_24h": cnt("bad_chunk", 1),
          **{k + "_24h": cnt(k, 1) for k in EV_24H},
          "free_gb": None if data.get("free_bytes") is None else fnum(data["free_bytes"]) / 1e9,
          "check_age_s": fnum(data.get("check_age_s")), "stat_ok_age_s": fnum(data.get("stat_ok_age_s"))}, ts)
    per, slow = {}, []
    for p in data.get("pieces") or []:
        e = encoder_of(p.get("encoder"))
        per[e] = per.get(e, 0) + 1
        if fnum(p.get("x_realtime")) is not None:
            slow.append(fnum(p["x_realtime"]))
    for e, n in sorted(per.items()):
        emit(out, M_OFFLOAD, {"encoder": e}, {"stitch_pieces_24h": n}, ts)
    if slow:
        emit(out, M_OFFLOAD, {}, {"stitch_min_x_realtime_24h": min(slow)}, ts)
    return out


# ------------------------------------------------------------ media_tierfs
def parse_prom(text):
    """Prometheus text -> (plain samples {name: float}, histograms {base: {"le": [(bound, cum)], "sum", "count"}})."""
    plain, hist, rest = {}, {}, []
    for ln in text.splitlines():
        m = re.match(r'([A-Za-z_:][\w:]*)(?:\{le="([^"]+)"\})?\s+(\S+)$', ln.strip())
        v = fnum(m.group(3)) if m else None
        if v is None:
            continue
        name, le = m.group(1), m.group(2)
        if le == "+Inf":  # the same number as _count
            continue
        if le is not None and name.endswith("_bucket") and le != "+Inf":
            hist.setdefault(name[:-7], {"le": []})["le"].append((float(le), v))
        else:
            rest.append((name, v))
    for name, v in rest:
        base, _, suf = name.rpartition("_")
        if base in hist and suf in ("sum", "count"):
            hist[base][suf] = v
        else:
            plain[name] = v
    return plain, hist


def build_tierfs(text, now):
    """Totals since tierfs started (raw: graph with non_negative_derivative). wait_* = player reads that waited
    for a promote; wait_over_<b>s = waits longer than bucket bound b (of the bounds >= 1 s tierfs reports)."""
    plain, hist = parse_prom(text)
    f = {k[7:]: v for k, v in plain.items() if k.startswith("tierfs_")}
    for base, pre in (("tierfs_wait_seconds", "wait"), ("tierfs_remote_ttfb_seconds", "ttfb")):
        h = hist.get(base)
        if not h or "count" not in h:
            continue
        f[pre + "_count"], f[pre + "_sum_s"] = h["count"], h.get("sum")
        for b, cum in h["le"]:
            if pre == "wait" and b >= 1:
                f[f"wait_over_{b:g}s"] = h["count"] - cum
    out = []
    emit(out, M_TIERFS, {}, {k: (v if k.endswith("_sum_s") else inum(v)) for k, v in f.items()}, slot_ns(now, 60))
    return out


def read_tierfs(path, now, max_age_s=300):
    """File text, or None when it is missing or older than max_age_s (tiering down: emit nothing)."""
    try:
        if now - os.stat(path).st_mtime > max_age_s:
            return None
        with open(path, errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


# ------------------------------------------------------------ media_release_lag
LAG_FILE_RE = re.compile(r"\d{8}\.jsonl")
LAG_TYPES = ("movie", "episode")
LAG_RES = ("2160p", "1080p", "720p", "sd", "unknown")
LAG_INT_FIELDS = ("lag_s", "lag_any_res_s", "usenet_minus_grab_s", "grab_minus_publish_s")


def _allowed(v, allowed):
    return v if isinstance(v, str) and v in allowed else "unknown"


def lag_line(row, lines):
    """One release-timing row -> a media_release_lag line appended to `lines`. False when the row is unusable."""
    if not isinstance(row, dict):
        return False
    ts = parse_iso(row.get("ts"))
    if ts is None or inum(row.get("grab_minus_publish_s")) is None:
        return False
    typ = _allowed(row.get("type"), LAG_TYPES)
    fl = row.get("freeleech")
    fl = str(int(fl)) if isinstance(fl, (int, bool)) and fl in (0, 1) else "unknown"
    fields = {}
    for k in LAG_INT_FIELDS:
        v = inum(row.get(k))
        if v is not None:
            fields[k] = v
    for k in ("on_usenet_same_res", "on_usenet_any_res"):
        if row.get(k) is not None:
            fields[k] = 1 if row.get(k) else 0
    aid = inum(row.get("arr_item_id"))
    if aid is not None:
        fields["arr_item_id"] = aid
    key = f"{row.get('type')}:{row.get('arr_item_id')}:{row.get('ts')}"
    emit(lines, M_LAG, {"type": typ, "resolution": _allowed(row.get("resolution"), LAG_RES), "freeleech": fl},
         fields, int(ts) * 1_000_000_000 + hash_offset_ns(key))
    return True


def read_release_lag(dirpath, seen):
    """Re-read only changed `YYYYMMDD.jsonl` files in `dirpath`. -> (lines, new_seen, bad_line_count).

    `seen` is {filename: [mtime_ns, size]}. A missing dir is not an error (it appears later): returns ([], seen, 0).
    """
    try:
        names = sorted(n for n in os.listdir(dirpath) if LAG_FILE_RE.fullmatch(n))
    except OSError:
        return [], dict(seen), 0
    lines, new_seen, bad = [], {}, 0
    for n in names:
        fp = os.path.join(dirpath, n)
        try:
            stt = os.stat(fp)
            sig = [stt.st_mtime_ns, stt.st_size]
            if seen.get(n) == sig:
                new_seen[n] = sig
                continue
            with open(fp, errors="replace") as fh:
                text = fh.read()
        except OSError:
            if n in seen:
                new_seen[n] = seen[n]
            continue
        for raw in text.splitlines():
            if not raw.strip():
                continue
            try:
                row = json.loads(raw)
            except ValueError:
                bad += 1
                continue
            if not lag_line(row, lines):
                bad += 1
        new_seen[n] = sig
    return lines, new_seen, bad
