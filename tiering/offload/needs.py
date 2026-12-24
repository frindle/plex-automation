"""A person is needed: open and close items on the arr-webhook's /needs-you page, and run what was decided there.

An item opens only where the code has stopped trying or cannot go on by itself (``need``) and closes by itself
when the thing is solved (``solved``).  Both ride the alert channel (``needs_you`` in the alert's detail).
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

log = logging.getLogger(__name__)

EVERY_S = 50.0
TIMEOUT_S = 5.0
PROMOTE_STATES = ("offloaded", "promoting", "failed")  # rows a promote retry or a restore is for
KINDS = ("promote", "demote", "swap")  # the key's first part for items that have a runner action


def need(r, kind, id, key, title, text, actions, **detail):
    """Open (or count again) the item `key`; `kind` is the alert's own kind, shown on /digest as before."""
    r.needs_open.add(key)
    r._alert(kind, id, needs_you={"key": key, "title": str(title)[:200], "text": text, "actions": list(actions)}, **detail)


def solved(r, key, text="It cleared by itself."):
    if key in r.needs_open:
        r.needs_open.discard(key)
        r._alert("needs_you_closed", "-", needs_you={"key": key, "close": True, "outcome": text})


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
        decisions = _call(base + "decisions").get("decisions") or []
    except Exception as e:  # noqa: BLE001  # quiet: the page may not be there yet
        log.debug("needs-you poll failed: %s", type(e).__name__)
        return
    db = r._open()
    try:
        for d in decisions[:20]:
            key, action, seq = str(d.get("key")), str(d.get("action")), d.get("seq")
            mark = f"needs_you:{key}:{seq}"
            prior = r._kv_get(db, mark)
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
    db = r._open()
    try:
        r._kv_set(db, mark, res)
    finally:
        with contextlib.suppress(Exception):
            db.close()
    r.needs_running.discard(mark)
    _report(base, key, seq, res)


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
            from . import substitute, wiring
            res = substitute.undo_substitute(db, id, wiring.undo_deps(r.cfg), apply=True)
            return res.ok, ("The old file is back." if res.ok else f"Not undone: {res.reason}.")
        if row is None:
            return False, "The file is not in the library any more."
        if kind == "promote" and action == "retry" and row["state"] in PROMOTE_STATES \
                or kind == "demote" and action == "retry" and row["state"] == "whole":
            with r.mu:
                r.fails.pop(id, None)
                r.retry_after.pop(id, None)
            return True, "Waiting time cleared; it is tried again on the next pass."
        if kind == "promote" and action == "restore" and row["state"] in PROMOTE_STATES and r.deps.restore is not None:
            res = r._restore_one(id, "needs_you")
            return bool(res and res.ok), ("The file is back." if res and res.ok else "The restore did not finish; see the log.")
        return False, "The file is not in the state this fix is for any more."
    finally:
        with contextlib.suppress(Exception):
            db.close()
