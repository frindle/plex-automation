"""A file that is whole on disk again (promoted after a play) or came in whole, and whose credits or voice check
Plex has not finished (plexdone: not run, or given up after 4 errors), gets one forced request to Plex for that
item. Plex's own nightly run is not relied on: a copy that was not whole spent its tries. Not while anybody
watches, one item per call, and never twice for the same file name and size (kv `plex_scan_asked`); a failed
request is tried again a day later, 3 times at most."""
import logging
import os

from . import state as st

log = logging.getLogger("tiering.runner")
KEY = "plex_scan_asked"
NEW_S = 30 * 86400  # a file that came in whole counts as new this long
TRIES = 3
INTRO = False  # off until asking one episode is shown to leave the season's other markers alone
WAIT = "plex_scan_wait"  # kv: no request before this time (Plex queues it at once and reads the file)
DISK_BPS = 100e6
DAY = 86400
REQUESTS = 3  # in all per file, size and promote


def _waits(t, now) -> bool:
    """A time ahead that is at most a day away: a clock that ran ahead must not block everything."""
    return 0 < (t or 0) - now <= DAY


def step(db, rows, done, now, idle, find, ask, has_intro, skip=lambda r, rk: False) -> bool:
    """True when Plex was asked (or the try failed) for one item. `find(path)` is the item's ratingKey or None,
    `ask(rk, kinds)` sends the requests, `has_intro(rk)` is (an episode, has an intro marker)."""
    if not done.status or not idle():
        return False
    if _waits(st.kv_get(db, WAIT), now):
        return False
    back = dict(db.execute("SELECT id, MAX(ts) FROM events WHERE kind='promoted' GROUP BY id"))
    asked = st.kv_get(db, KEY, {}) or {}
    live = {f"{os.path.basename(r['lib_path'] or '')}:{r['size']}" for r in rows}
    if set(asked) - live:  # files that are gone
        st.kv_set(db, KEY, asked := {k: v for k, v in asked.items() if k in live})
    for r in rows:
        name = os.path.basename(r["lib_path"] or "")
        k, fin = f"{name}:{r['size']}", done.status.get((name, r["size"]))
        e = asked.get(k) or {}
        mark = e.get("ok") or e.get("at")
        again = bool(mark) and back.get(r["id"], 0) > mark  # offloaded and promoted again
        errs = getattr(done, "errors", {}).get((name, r["size"]))
        lost = (bool(e.get("ok")) and not again and e.get("req", 1) < REQUESTS and getattr(done, "backup_ts", 0) >= e["ok"] + DAY
                and list(errs or ()) == e.get("errs"))  # a backup a day later: still open, counts unchanged: Plex lost its queue
        if (r["state"] != "whole" or not fin or all(fin) or (e.get("ok") and not again and not lost)
                or (e.get("n", 0) >= TRIES and not again) or _waits(e.get("next"), now) or not (r["id"] in back or now - float(r.get("imported_ts") or 0) <= NEW_S)):
            continue
        rk = find(r["lib_path"])
        if rk is None or skip(r, rk):
            continue
        if again:
            e = {}
        try:
            kinds = [n for n, f in (("voiceActivity", fin[0]), ("credits", fin[1])) if not f]
            ep, intro = has_intro(rk) if INTRO else (False, True)
            ask(rk, kinds + ["intro"] * (ep and not intro))
            asked[k] = {"ok": now, "req": (e.get("req", 0) + 1) if lost else 1, "errs": list(errs or ())}
            st.kv_set(db, WAIT, now + max(600.0, 2 * (r["size"] or 0) / DISK_BPS))
        except Exception as ex:  # noqa: BLE001  # Plex did not answer: a day later
            asked[k] = {"n": e.get("n", 0) + 1, "next": now + DAY, "at": now}
            log.warning("plex scan request for %s failed (%s), try %d", r["id"], type(ex).__name__, asked[k]["n"])
        st.kv_set(db, KEY, asked)
        return True
    return False
