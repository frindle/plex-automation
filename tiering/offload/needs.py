"""A person is needed: open and close items on the arr-webhook's /needs-you page, and run what was decided there.

An item opens only where the code has stopped trying or cannot go on by itself (``need``, or an alert of a kind
in ``STOPPED``) and closes by itself when the thing is solved (``solved``, or ``_over`` at the minute poll).  Both
ride the alert channel (``needs_you`` in the alert's detail).
Once a minute ``poll`` (in its own thread, off any path a viewer waits on) asks ``$TIERING_API/tiering/needs-you/decisions``
what the person chose, checks the choice against this module's own fixed list and the row's present state, runs
the existing function, and reports done or failed in a plain sentence.  A decision runs at most once: it is
recorded in the state kv before it runs, so a second delivery or a restart never runs it again.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import urllib.request

from . import alerting
from .ops import _RESTORE_STATES
from .redownload import NOTE_DONE, NOTE_REPLACED

log = logging.getLogger(__name__)

EVERY_S = 50.0
TIMEOUT_S = 5.0
PROMOTE_STATES = ("offloaded", "promoting", "offloading", "failed")  # rows a promote is for
DEMOTE_STATES = ("whole", "offloading")
KINDS = ("promote", "demote", "swap")  # the key's first part for items that have a runner action
STEADY_S = 600.0  # a runner up this long is not in a crash loop (the supervisor's SUPERVISE_RESET_S)
CHECK_LATE_S = 2 * 86400.0  # the nightly check has not worked for this long

_LOST = "The automation cannot bring it back by itself: "
_DISK = ("missing", "Many library files are missing at once",
         "That looks like a disk that is not mounted or a library folder that was moved. The automation leaves all of "
         "them alone. Check the disks.")
_LINK = "Its place in the library is not what the automation left there, so it leaves the title alone. "
# Ordinary alert kinds after which the code waits for a person: kind -> (item key, title, text).  No title: one item
# per file, with the file's title.  Nothing the code has fixes these, so the only button is "leave it".
STOPPED = {
    "mass_loss": ("mass_loss", "Many files are lost at once",
                  "More files are lost than the automation may download again in one night, so it downloads none of them. "
                  "Check the disks and the Usenet accounts. If the files are really gone, raise "
                  "TIERING_REDOWNLOAD_MAX_PER_NIGHT and restart."),
    "first_minutes_mass": ("first_minutes", "Many offloaded files lack their first minutes",
                           "More files lack a piece of their first minutes on Usenet than the automation may replace in one "
                           "night, so it replaces none of them. Check the Usenet accounts. If the pieces are really gone, "
                           "raise TIERING_REDOWNLOAD_MAX_PER_NIGHT and restart."),
    "l_gone_mass": _DISK,
    "l_superseded_mass": _DISK,
    "weekly_failed": ("weekly", "The nightly check has not worked for days",
                      "No file is moved off the library disk until it works again. The log says why it fails."),
    "provider_silent": ("provider", "A Usenet account does not work",
                        "It refuses the login, its quota is used up, or it has not answered for two nights. Files "
                        "only it can complete cannot be read until it works again. Check the account at the provider."),
    "redownload_stalled": ("lost", None, _LOST + "it was searched for several times and no download came. "
                                         "Search for it by hand in Radarr or Sonarr."),
    "lost_no_way_back": ("lost", None, _LOST + "its cloud copy is broken and no good replacement was found. "
                                       "Search for it by hand in Radarr or Sonarr."),
    "lost_recover_blocked": ("lost", None, _LOST + "the cloud copy is fine, but something else is in its place in the "
                                           "library folder. Look at that folder."),
    "lost_file": ("lost", None, _LOST + "its cloud copy is broken and automatic downloads are off. "
                                "Search for it by hand in Radarr or Sonarr."),
    "l_shuffle": ("link", None, _LINK + "It was probably renamed or swapped with another file. Look at its folder."),
    "arr_detached_stuck": ("link", None, _LINK + "It was taken out for an import and could not be put back. "
                                                 "Look at its folder."),
    "local_file_damaged": ("damaged", None, "The copy on the library disk is damaged and will not play right in one "
                                            "place. Download it again in Radarr or Sonarr."),
}


def _item(r, key, title, text, actions=("leave",)):
    r.needs_open.add(key)
    return {"key": key, "title": str(title)[:200], "text": text, "actions": list(actions)}


def need(r, kind, id, key, title, text, actions, **detail):
    """Open (or count again) the item `key`; `kind` is the alert's own kind, shown on /digest as before."""
    r._alert(kind, id, needs_you=_item(r, key, title, text, actions), **detail)


def with_item(r, kind, id, detail):
    """An alert's detail, with an item when `kind` is one after which the code waits for a person."""
    if kind not in STOPPED or "needs_you" in detail \
            or kind == "weekly_failed" and r.clock() - r.weekly_last < CHECK_LATE_S \
            or kind == "lost_no_way_back" and "already has a file" in str(detail.get("reason")):
        return detail
    key, title, text = STOPPED[kind]
    if title is None:
        key, title = f"{key}:{id}", title_of(r, id)
    return {**detail, "needs_you": _item(r, key, title, text)}


def solved(r, key, text="It cleared by itself."):
    if key in r.needs_open:
        r.needs_open.discard(key)
        r._alert("needs_you_closed", "-", needs_you={"key": key, "close": True, "outcome": text})


def _over(r, db, key):
    """True when what opened the item is no longer so.  False too for the items their own watcher closes
    (a stuck swap, the mount, the history, the missing disk)."""
    kind, _, id = key.partition(":")
    if kind == "crash_loop":
        return r.clock() - r.needs_since >= STEADY_S
    if kind == "mass_loss":
        return r._redl is not None and len(r._redl.pending(db)) <= r._redl.max_per_night
    if kind == "weekly":
        return r.clock() - r.weekly_last < CHECK_LATE_S
    if kind not in ("promote", "demote", "lost", "link", "damaged"):
        return False
    row = r.state.get(db, id)
    if row is None:
        return True
    state, note = row["state"], str(row.get("restore_note") or "")
    if kind == "damaged":
        return id not in r.damaged
    if kind == "demote":
        return state not in DEMOTE_STATES
    if kind == "link":
        return state not in ("offloaded", "promoting") or r._l_is_symlink_ours(row)
    if state == "failed":  # the file is on the disk again: restored, or downloaded by the arr
        return note.startswith("restored") or note in (NOTE_DONE, NOTE_REPLACED)
    if kind == "promote":
        return state not in PROMOTE_STATES
    return state == "whole" or state == "offloaded" and r._redl is not None and id not in r._redl.pending(db)


def title_of(r, id):
    row = r._rows.get(id) or {}
    return row.get("title") or row.get("release_name") or str(id)[:8]


def _call(url, body=None):
    req = urllib.request.Request(url, method="POST" if body is not None else "GET",
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as res:
        got = json.loads(res.read() or b"{}")
    return got if isinstance(got, dict) else {}


def poll(r):
    """Called from the pass; spawns the short thread at most once in EVERY_S."""
    api = (os.environ.get(alerting.API_VAR) or "").strip().rstrip("/")
    now = r.clock()
    if not api or not r.cfg.apply or now - r.needs_polled < EVERY_S:
        return
    r.needs_polled = now
    r._spawn(lambda: _poll(r, api + "/tiering/needs-you/"))


def _report(base, key, seq, res):
    try:
        _call(base + "result", {"key": key, "seq": seq, "ok": bool(res["ok"]), "text": res["text"]})
    except Exception as e:  # noqa: BLE001  # the decision is asked for again at the next poll
        log.warning("needs-you result not sent: %s", type(e).__name__)


def _poll(r, base):
    try:
        got = _call(base + "decisions")
    except Exception as e:  # noqa: BLE001  # quiet: the page may not be there yet
        log.debug("needs-you poll failed: %s", type(e).__name__)
        return
    db = None
    try:
        r.needs_open |= {str(k) for k in got.get("open") or []}  # a restarted runner knows them again
        db = r._open()
        for d in (got.get("decisions") or [])[:20]:
            key, action, seq = str(d.get("key")), str(d.get("action")), d.get("seq")
            mark = f"needs_you:{key}:{seq}"
            prior = r.state.kv_get(db, mark, None)  # not _kv_get: a failed read must not look like "never ran"
            if prior is None:
                if r._kv_set_confirmed(db, mark, {"state": "running"}):  # recorded first: never run twice
                    r.needs_running.add(mark)
                    r._spawn(lambda k=key, a=action, s=seq, m=mark: _run(r, base, k, a, s, m))
            elif prior.get("state") == "running" and mark not in r.needs_running:  # a restart cut it short
                res = {"state": "done", "ok": False, "text": "The runner restarted while doing this; it was not run again."}
                r._kv_set(db, mark, res)
                _report(base, key, seq, res)
            elif prior.get("state") == "done":  # the answer did not get through before
                _report(base, key, seq, prior)
        for key in list(r.needs_open):
            if _over(r, db, key):
                solved(r, key)
    except Exception as e:  # noqa: BLE001  # asked again at the next poll
        log.warning("needs-you poll stopped: %s", type(e).__name__)
    finally:
        with contextlib.suppress(Exception):
            db.close()


def _run(r, base, key, action, seq, mark):
    try:
        ok, text = _do(r, key, action)
    except Exception as e:  # noqa: BLE001
        log.error("needs-you %s %s raised %s", key, action, type(e).__name__)
        ok, text = False, "It failed with an error; nothing more was done."
    res = {"state": "done", "ok": ok, "text": text}
    try:
        db = r._open()
        try:
            r._kv_set(db, mark, res)
        finally:
            db.close()
    except Exception as e:  # noqa: BLE001  # the mark still says "running": not run again
        log.warning("needs-you result not stored: %s", type(e).__name__)
    _report(base, key, seq, res)
    r.needs_running.discard(mark)


def _do(r, key, action):
    """(ok, sentence).  The runner's own list: the page's word is never enough."""
    kind, _, id = key.partition(":")
    if kind not in KINDS or not id or action not in ("retry", "restore", "undo_swap"):
        return False, "This runner does not do that."
    db = r._open()
    try:
        row = r.state.get(db, id)
        if action == "undo_swap":
            if kind != "swap":
                return False, "This runner does not do that."
            if row is not None and (r._someone_watching(row, r.clock()) or not r._plex_idle(row)):
                return False, "Somebody may be watching it, or Plex did not answer; try again later."
            from . import substitute, wiring
            res = substitute.undo_substitute(db, id, wiring.undo_deps(r.cfg), apply=True)
            return res.ok, ("The old file is back." if res.ok else f"Not undone: {res.reason}.")
        if row is None:
            return False, "The file is not in the library any more."
        if kind == "promote" and action == "retry" and row["state"] in PROMOTE_STATES \
                or kind == "demote" and action == "retry" and row["state"] in DEMOTE_STATES:
            with r.mu:
                r.fails.pop(id, None)
                r.retry_after.pop(id, None)
            return True, "Waiting time cleared; it is tried again on the next pass."
        if kind == "promote" and action == "restore" and row["state"] in _RESTORE_STATES and r.deps.restore is not None:
            with r.mu:  # the same guard as the automatic restore
                if id in r.restore_running or id in r.promote_running or id in r.demote_running:
                    return False, "It is being worked on right now; try again later."
                r.restore_running.add(id)
            try:
                res = r._restore_one(id, "needs_you")
            finally:
                with r.mu:
                    r.restore_running.discard(id)
            return bool(res and res.ok), ("The file is back." if res and res.ok else "The restore did not finish; see the log.")
        return False, "The file is not in the state this fix is for any more."
    finally:
        with contextlib.suppress(Exception):
            db.close()
