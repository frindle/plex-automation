"""Once a day the counts of the day that just ended go out as one `digest_status` alert; arr-webhook's activity log
carries it to plex_digest.py (which parses the exact text), for the top of the daily home digest. Counts only: no
titles, ids or paths. On a thread of its own, so a slow arr never holds up a pass; a fault is one log line and a new
try at the next look."""
import contextlib
import glob
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta

from . import newznab
from . import state as st
from .swapqueue import LEDGER, V99_PROOF

log = logging.getLogger("tiering.daystatus")
INTERVAL_S = 300
KEY = "digest_status"  # kv: {"day": the last day reported, "back": {label: movies back by then}}
LISTS = 2  # with labels of 20 characters the text stays under the 200 arr-webhook keeps
_LABEL = re.compile(r"[A-Za-z][A-Za-z ]{0,19}")
_FREED = "COALESCE(f.punch_hi - f.punch_lo, f.size - f.head_len - f.tail_len)"
# on disk first and offloaded since: a born file never took the space, a row without a path is still being built
_OFF = "f.state='offloaded' AND f.lib_path IS NOT NULL AND f.id NOT IN (SELECT id FROM events WHERE kind='born')"


def forever(runner) -> None:
    while not runner.stop.wait(INTERVAL_S):
        try:
            db = st.open_existing_db(runner.cfg.db)
            try:
                run_once(runner, db, time.time())
            finally:
                db.close()
        except Exception as e:  # noqa: BLE001  # the type only, a message can hold a URL
            log.error("daily status not sent, tried again: %s", type(e).__name__)


def run_once(runner, db, now) -> None:
    end = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=1)
    day, span = start.date().isoformat(), (start.timestamp(), end.timestamp())
    last = st.kv_get(db, KEY) or {"day": "", "back": {}}
    if last["day"] >= day:
        return
    movies, episodes, gone = db.execute(
        f"SELECT COALESCE(SUM(f.kind IS NOT 'episode'), 0), COALESCE(SUM(f.kind IS 'episode'), 0), COALESCE(SUM({_FREED}), 0) "
        f"FROM files f WHERE {_OFF} AND f.id IN (SELECT id FROM events WHERE kind='offloaded' AND ts>=? AND ts<?)", span).fetchone()
    files, freed = db.execute(f"SELECT COUNT(*), COALESCE(SUM({_FREED}), 0) FROM files f WHERE {_OFF}").fetchone()
    swaps, swapped = db.execute(
        "SELECT COALESCE(SUM(e.ts>=? AND e.ts<?), 0), COUNT(*) FROM events e JOIN files f ON f.id=e.id WHERE e.kind='substituted' "
        "AND f.kind='movie' AND e.id NOT IN (SELECT id FROM events WHERE kind='substitute_undone')", span).fetchone()
    back_files, back_bytes = db.execute(  # files put back on disk for watching: not part of new_gb (the 100 GB a day of new copies)
        "SELECT COUNT(*), COALESCE(SUM(f.size), 0) FROM events e JOIN files f ON f.id=e.id WHERE e.kind='promoted' "
        "AND e.ts>=? AND e.ts<?", span).fetchone()
    new = sum(e[1] for e in st.kv_get(db, LEDGER) or [] if e[0] > now - 86400 and e[1] != V99_PROOF)
    back = _backfills(runner)
    text = (f"movies={movies} episodes={episodes} gb={gone / 1e9:.0f} failed={_failed(runner.cfg.alerts, *span)} files={files} "
            f"freed_gb={freed / 1e9:.0f} swaps={swaps} swaps_total={swapped} new_gb={new / 1e9:.0f}")
    for label, have, want in back:  # no earlier report: how many are new is not known
        more = max(0, have - last["back"][label]) if label in last["back"] else ""
        text += f" {label.replace(' ', '_')}={more}/{have}/{want}"
    text += f" back_files={back_files} back_gb={back_bytes / 1e9:.0f}"
    with contextlib.suppress(Exception):  # files whose NZB an arr took from the site: not fetched again, so they wait
        text += f" nzb_taken={newznab.NzbStore(runner._nzb_state()).taken_count(*span)}"
    runner._alert("digest_status", day, reason=text)
    st.kv_set(db, KEY, {"day": day, "back": {label: have for label, have, _ in back}})


def _failed(path, t0, t1) -> int:
    """Files whose offload failed in [t0, t1), from the runner's alerts file."""
    ids = set()
    try:
        with open(path) as f:
            for line in f:
                if '"demote_failed"' in line:
                    try:
                        r = json.loads(line)
                    except ValueError:  # a line cut short by a crash
                        continue
                    if r.get("kind") == "demote_failed" and t0 <= r["ts"] < t1:
                        ids.add(r.get("id"))
    except FileNotFoundError:  # no alert was ever raised
        pass
    return len(ids)


def _backfills(runner) -> list:
    """[(label, movies that are back, movies wanted)] of the lists in the state folder's `backfill`."""
    lists = []
    for p in sorted(glob.glob(os.path.join(os.path.dirname(os.path.abspath(runner.cfg.db)), "backfill", "*.json"))):
        try:
            with open(p) as f:
                d = json.load(f)
            label, want = d["label"], {int(i) for i in d["tmdb"]}
            if not (want and _LABEL.fullmatch(label)):
                raise ValueError
            lists.append((label, want))
        except (OSError, ValueError, TypeError, KeyError) as e:
            log.warning("a backfill list is left out of the daily status: %s", type(e).__name__)
    arrs = runner.deps.arrs() if lists and runner.deps.arrs else None
    if arrs is None or not arrs.radarrs:
        return []
    have = {m.get("tmdbId") for c in arrs.radarrs for m in c.get("/api/v3/movie") or [] if m.get("hasFile")}
    return [(label, len(want & have), len(want)) for label, want in lists[:LISTS]]
