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


def step(db, rows, done, now, idle, find, ask, has_intro) -> bool:
    """True when Plex was asked (or the try failed) for one item. `find(path)` is the item's ratingKey or None,
    `ask(rk, kinds)` sends the requests, `has_intro(rk)` is (an episode, has an intro marker)."""
    if not done.status or not idle():
        return False
    back = {i for (i,) in db.execute("SELECT DISTINCT id FROM events WHERE kind='promoted'")}
    asked = st.kv_get(db, KEY, {}) or {}
    for r in rows:
        name = os.path.basename(r["lib_path"] or "")
        k, fin = f"{name}:{r['size']}", done.status.get((name, r["size"]))
        e = asked.get(k) or {}
        if (r["state"] != "whole" or not fin or all(fin) or e.get("ok") or e.get("n", 0) >= TRIES or e.get("next", 0) > now
                or not (r["id"] in back or now - float(r.get("imported_ts") or 0) <= NEW_S)):
            continue
        rk = find(r["lib_path"])
        if rk is None:
            continue
        try:
            kinds = [n for n, f in (("voiceActivity", fin[0]), ("credits", fin[1])) if not f]
            ep, intro = has_intro(rk)
            ask(rk, kinds + ["intro"] * (ep and not intro))
            asked[k] = {"ok": now}
        except Exception as ex:  # noqa: BLE001  # Plex did not answer: a day later
            asked[k] = {"n": e.get("n", 0) + 1, "next": now + 86400}
            log.warning("plex scan request for %s failed (%s), try %d", r["id"], type(ex).__name__, asked[k]["n"])
        st.kv_set(db, KEY, asked)
        return True
    return False
