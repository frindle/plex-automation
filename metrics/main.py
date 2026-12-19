#!/usr/bin/env python3
"""media-metrics: Radarr/Sonarr/SABnzbd/Plex/seedbox-sync/tiering metrics -> InfluxDB v2 (stdlib only).

Long-running by default (one tick every few seconds; each source runs at most once per its interval slot, concurrently
and isolated). `--once` runs every configured source one time and exits; `--once --dry-run` prints per-measurement
point counts and the distinct tag keys (never values) and writes nothing, not even state. A source whose env vars or
mounts are missing logs one line and is skipped. Logs carry counts only, except one `plex client <id> = <title> (<product>, <platform>), ...` line per Plex client per hour
(no user, no media), which the private error digest reads from Loki to name a device.
"""
import argparse
import concurrent.futures as cf
import copy
import json
import os
import sys
import threading
import time

import collectors as c
from influx import Spool, Writer, line_shape

TICK_S = 5.0


def log(msg):
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " " + msg, flush=True)


# ------------------------------------------------------------ sources: fn(env, own, shared, now) -> lines
# `own` is this source's private state (a deep copy, committed on success); `shared` is a read-only snapshot.
def src_arr_history(app):
    def run(env, own, shared, now):
        base = c.require(env, app, f"METRICS_{app.upper()}_URL", f"TIERING_{app.upper()}_URL", f"{app.upper()}_URL")
        key = c.require(env, app, f"{app.upper()}_API_KEY")
        recs = c.fetch_history(base, key, int(own.get("last_id") or 0))
        return c.process_history(app, recs, own, now)
    return run


def src_arr_state(app):
    def run(env, own, shared, now):
        base = c.require(env, app, f"METRICS_{app.upper()}_URL", f"TIERING_{app.upper()}_URL", f"{app.upper()}_URL")
        key = c.require(env, app, f"{app.upper()}_API_KEY")
        queue, missing, cutoff = c.fetch_arr_state(base, key, app)
        return c.build_arr_state(app, queue, missing, cutoff, now)
    return run


def src_sab(env, own, shared, now):
    url = c.require(env, "sabnzbd", "SABNZBD_URL")
    key = c.require(env, "sabnzbd", "SABNZBD_API_KEY")
    return c.build_sab(*c.fetch_sab(url, key), now)


def src_plex(env, own, shared, now):
    url = c.require(env, "plex", "METRICS_PLEX_URL", "TIERING_PLEX_URL", "PLEX_URL")
    token = c.require(env, "plex", "PLEX_TOKEN")
    doc = c.fetch_plex(url, token)
    for ln in c.client_lines(doc, own.setdefault("clients", {}), now):
        log(ln)
    return c.build_plex(doc, now)


def src_sync(env, own, shared, now):
    ledger = os.path.join(env.get("METRICS_DRKIT_DIR", "/drkit"), "grab-sync.tsv")
    if not os.path.isfile(ledger):
        raise c.SourceMissing("grab-sync ledger: mount the dr-kit dir at METRICS_DRKIT_DIR")
    with open(ledger, errors="replace") as fh:
        entries = [e for e in c.parse_ledger(fh.read()) if e[1] > int(own.get("cursor") or 0)]
    if not entries:
        return []
    torrents = ((shared.get("history") or {}).get("torrents")) or {}
    completed = None
    url = c.first_env(env, "METRICS_DELUGE_URL", "DELUGE_URL")
    pw = c.first_env(env, "DELUGE_PASSWORD")
    if url and pw:
        try:
            completed = c.DelugeClient(url, pw).completed_times()
        except Exception as e:  # noqa: BLE001 - complete_to_land is optional
            log(f"sync: deluge completed_time unavailable ({type(e).__name__})")
    out = c.build_sync(entries, torrents, completed, now)
    own["cursor"] = max(e[1] for e in entries)
    return out


def src_sync_sizes(env, own, shared, now):
    root = env.get("METRICS_DOWNLOADS_DIR", "/data/Downloads")
    if not os.path.isdir(root):
        raise c.SourceMissing("downloads: mount Downloads at METRICS_DOWNLOADS_DIR")
    return c.build_folder_sizes(c.fetch_folder_sizes(root, float(env.get("METRICS_DU_TIMEOUT", "900"))), now)


def src_offload(env, own, shared, now):
    db = env.get("METRICS_TIERING_DB", "/tiering/tiering.db")
    if not os.path.isfile(db):
        raise c.SourceMissing("tiering: mount the tiering state dir at /tiering (METRICS_TIERING_DB)")
    return c.build_offload(c.read_offload(db, now), now)


def src_tierfs(env, own, shared, now):
    db = env.get("METRICS_TIERING_DB", "/tiering/tiering.db")
    text = c.read_tierfs(env.get("METRICS_TIERFS_PROM") or os.path.join(os.path.dirname(db), "tierfs-metrics.prom"), now)
    return [] if text is None else c.build_tierfs(text, now)  # missing or stale: tiering is down, say nothing


def src_release_lag(env, own, shared, now):
    d = env.get("METRICS_RELEASE_TIMING_DIR", "/tiering/release-timing")
    lines, own["files"], bad = c.read_release_lag(d, own.get("files") or {})
    if bad:
        log(f"release_lag: skipped_lines={bad}")
    return lines


# name, state key, interval_s, fn, measurement
SOURCES = [
    ("grab_radarr", "history_radarr", 300, src_arr_history("radarr"), c.M_GRAB),
    ("grab_sonarr", "history_sonarr", 300, src_arr_history("sonarr"), c.M_GRAB),
    ("arr_radarr", "arr_radarr", 300, src_arr_state("radarr"), c.M_ARR),
    ("arr_sonarr", "arr_sonarr", 300, src_arr_state("sonarr"), c.M_ARR),
    ("sab", "sab", 60, src_sab, c.M_SAB),
    ("plex", "plex", 60, src_plex, c.M_PLEX),
    ("sync_ledger", "sync", 300, src_sync, c.M_SYNC),
    ("sync_sizes", "sync_sizes", 1800, src_sync_sizes, c.M_SYNC),
    ("offload", "offload", 900, src_offload, c.M_OFFLOAD),
    ("tierfs", "tierfs", 60, src_tierfs, c.M_TIERFS),
    ("release_lag", "release_lag", 900, src_release_lag, c.M_LAG),
]


def history_view(src):
    """Merge both apps' torrent maps into one read-only view for the sync source."""
    t = {}
    for app in ("history_radarr", "history_sonarr"):
        t.update((src.get(app) or {}).get("torrents") or {})
    return {"history": {"torrents": t}}


def run_source(env, spec, own, shared, now):
    name, _key, _iv, fn, _m = spec
    try:
        return name, fn(env, own, shared, now), None
    except c.SourceMissing as e:
        return name, None, ("missing", str(e))
    except Exception as e:  # noqa: BLE001 - isolation is the point; never print the message (it may carry a URL)
        return name, None, ("error", type(e).__name__)


def load_state(path):
    try:
        with open(path) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path, st):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(st, fh, sort_keys=True)
    os.replace(tmp, path)


def shape_report(by_measurement):
    rep = {}
    for m, lines in by_measurement.items():
        keys = set()
        fields = set()
        for ln in lines:
            _m, tk, fk = line_shape(ln)
            keys.update(tk)
            fields.update(fk)
        rep[m] = {"points": len(lines), "tag_keys": sorted(keys), "field_keys": sorted(fields)}
    return rep


def due(last, interval, now):
    return last is None or int(now // interval) > int(float(last) // interval)


def influx_conf(env):
    need = [k for k in ("INFLUX_URL", "INFLUX_TOKEN") if not env.get(k)]
    return None if need else Writer(env["INFLUX_URL"], env.get("INFLUX_ORG", "home"),
                                    env.get("INFLUX_BUCKET", "metrics"), env["INFLUX_TOKEN"])


def run_once(env, state_path, dry_run, now=None):
    now = time.time() if now is None else now
    st = load_state(state_path)
    src_state = st.get("src") or {}
    shared = history_view(src_state)
    by_m, new_state = {}, {}
    for spec in SOURCES:
        name, key, _iv, _fn, meas = spec
        own = copy.deepcopy(src_state.get(key) or {})
        _n, lines, err = run_source(env, spec, own, shared, now)
        if err:
            log(f"source={name} {err[0]}: {err[1]}")
            continue
        by_m.setdefault(meas, []).extend(lines)
        new_state[key] = own
        log(f"source={name} points={len(lines)}")
        if key.startswith("history_"):
            shared = history_view({**src_state, **new_state})
    if dry_run:
        print(json.dumps(shape_report(by_m), indent=1, sort_keys=True))
        return 0
    lines = [ln for ls in by_m.values() for ln in ls]
    spool = Spool(os.path.join(os.path.dirname(state_path), "spool"), log=log)
    w = influx_conf(env)
    if lines:
        spool.add(lines)
    st.setdefault("src", {}).update(new_state)
    save_state(state_path, st)
    if w:
        sent, err = spool.flush(w, time.time())
        log(f"flushed points={sent}" + (f" error={err}" if err else ""))
    else:
        log("influx not configured (INFLUX_URL / INFLUX_TOKEN): points stay in the spool")
    return 0


def run_forever(env, state_path):
    w = influx_conf(env)
    if w is None:
        log("influx not configured (INFLUX_URL / INFLUX_TOKEN missing): nothing to do, idling")
        while True:
            time.sleep(3600)
    spool = Spool(os.path.join(os.path.dirname(state_path), "spool"), log=log)
    st = load_state(state_path)
    st.setdefault("src", {})
    lock = threading.Lock()
    running = {}      # name -> (future, own)
    skipped = set()
    last = st.setdefault("last", {})
    ex = cf.ThreadPoolExecutor(max_workers=len(SOURCES))
    while True:
        now = time.time()
        with lock:
            snap = dict(st["src"])
        shared = history_view(snap)
        for spec in SOURCES:
            name, key, iv, _fn, _m = spec
            if name in running or name in skipped or not due(last.get(name), iv, now):
                continue
            own = copy.deepcopy(snap.get(key) or {})
            running[name] = (ex.submit(run_source, env, spec, own, shared, now), own, spec, now)
        for name in list(running):
            fut, own, spec, started = running[name]
            if not fut.done():
                continue
            del running[name]
            _n, lines, err = fut.result()
            if err:
                log(f"source={name} {err[0]}: {err[1]}")
                if err[0] == "missing":
                    skipped.add(name)
                continue
            if lines:
                spool.add(lines)
            with lock:
                st["src"][spec[1]] = own
            last[name] = started
            save_state(state_path, st)
            log(f"source={name} points={len(lines)}")
        sent, err = spool.flush(w, time.time())
        if sent or err:
            log(f"flushed points={sent}" + (f" error={err}" if err else ""))
        time.sleep(TICK_S)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--once", action="store_true", help="run every configured source once and exit")
    ap.add_argument("--dry-run", action="store_true", help="with --once: print counts and tag keys, write nothing")
    a = ap.parse_args(argv)
    if a.dry_run and not a.once:
        ap.error("--dry-run needs --once")
    env = dict(os.environ)
    state_path = os.path.join(env.get("METRICS_STATE_DIR", "/state"), "state.json")
    if a.once:
        return run_once(env, state_path, a.dry_run)
    run_forever(env, state_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
