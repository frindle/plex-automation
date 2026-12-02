"""Keep the arrs' own scheduled refresh from dropping offloaded files while tierfs or AltMount is down.

Radarr and Sonarr refresh every item on a timer and, by default, rescan its folder afterwards
(``rescanAfterRefresh``). With tierfs or AltMount down the links dangle, the rescan sees no file and
deletes the file record (MissingFromDisk): the item is "missing" and may be downloaded again.

So while the stack is unhealthy this sets each arr's ``rescanAfterRefresh`` to ``never`` through
``/api/v3/config/mediamanagement``, and puts the old value back once the stack has been healthy on
two passes in a row (the count is kept in the state db, so ``--once`` runs from cron release too).
Every unhealthy pass checks the setting again and puts ``never`` back when a first change failed.
Arrs are keyed by a hash of their URL (``register.named_clients``): reordering the env list never
moves a record to another instance; a record of an arr no longer configured is dropped with a log
line (its setting cannot be reached any more). Crash safe: the old value is written to the state db (kv ``arr_guard``) BEFORE
the arr is changed, and every pass restores from that record, so a runner that died while holding
the setting puts it back on its next start. A value that was already ``never`` is never touched.
A setting someone changed meanwhile (no longer ``never``) is left alone and the record dropped.
The runner also calls ``hold`` on a clean stop, because a stopped runner cannot guard a restart.

Limit: a tierfs that dies while the runner is not running (same container) is covered only by the
hold on a clean stop. Keys and URLs are never logged.
"""
from __future__ import annotations

import logging
import os

from . import notify, register, state as st

log = logging.getLogger(__name__)

KV = "arr_guard"
SETTING = "rescanAfterRefresh"
HELD = "never"
PATH = "/api/v3/config/mediamanagement"
CONFIRM = 2  # healthy passes in a row before the arr's own value is put back
QUIET = ("held", "already never", "no such setting")  # steady answers: not logged every pass


def _named(env=None):
    """([(name, client)], ok). ok is False when the arr settings are unusable: then no record
    may be judged stale."""
    try:
        return register.named_clients(os.environ if env is None else env), True
    except register.ArrError:
        return [], False


def _save(db, marks):
    st.kv_set(db, KV, marks)


def _put(c, cfg, value):
    cfg[SETTING] = value
    c.put(PATH + f"/{cfg.get('id', 1)}", cfg)


def _engage(db, marks, name, c) -> str:
    cfg = c.get(PATH) or {}
    cur = cfg.get(SETTING)
    if cur is None:
        return "no such setting"
    if cur == HELD:
        return "already never"
    marks[name] = {"orig": cur}
    _save(db, marks)  # recorded before the change: a crash after the PUT still restores
    _put(c, cfg, HELD)
    return "engaged"


def _reengage(db, marks, name, c) -> str:
    """A record exists and the stack is down again. The first PUT may have failed or the process
    may have died between the record and the PUT: if the arr still shows the saved value, hold it
    again. A value the owner changed meanwhile is left alone."""
    cfg = c.get(PATH) or {}
    cur = cfg.get(SETTING)
    if marks[name].get("ok"):
        marks[name]["ok"] = 0  # a healthy streak is broken
        _save(db, marks)
    if cur == HELD:
        return "held"
    if cur == marks[name].get("orig"):
        _put(c, cfg, HELD)
        return "held again"
    return "changed meanwhile"


def _release(db, marks, name, c) -> str:
    cfg = c.get(PATH) or {}
    if cfg.get(SETTING) == HELD:
        _put(c, cfg, marks[name]["orig"])
        res = "restored"
    else:
        res = "left (changed meanwhile)"
    marks.pop(name, None)
    _save(db, marks)
    return res


def tick(db, env=None, *, clients=None, healthy=None, force_hold=False) -> dict:
    """One pass. Returns {arr name: what happened}. Never raises. No arr, no health call."""
    out = {}
    try:
        e = os.environ if env is None else env
        if clients is not None:
            named, known_ok = list(clients), False  # an explicit list never drops records
        else:
            named, known_ok = _named(e)
        marks = dict(st.kv_get(db, KV, {}) or {})
        if known_ok:
            have = {n for n, _ in named}
            for n in [n for n in marks if n not in have]:
                marks.pop(n)
                _save(db, marks)
                out[n] = "dropped: arr no longer configured"
        if not named:
            return out
        ok = False if force_hold else bool((healthy or notify.stack_healthy)(e))
        for name, c in named:
            try:
                if ok:
                    if name in marks:
                        marks[name]["ok"] = int(marks[name].get("ok") or 0) + 1
                        _save(db, marks)
                        out[name] = (_release(db, marks, name, c)
                                     if marks[name]["ok"] >= CONFIRM else "waiting to restore")
                else:
                    out[name] = (_reengage if name in marks else _engage)(db, marks, name, c)
            except Exception as ex:  # noqa: BLE001  # the record stays: tried again next pass
                out[name] = f"failed: {type(ex).__name__}"
    except Exception as ex:  # noqa: BLE001
        log.warning("arr guard: %s", type(ex).__name__)
    for n, res in out.items():
        if res not in QUIET:
            (log.warning if res.startswith("failed") else log.info)("arr guard %s: %s", n, res)
    return out


def hold(db, env=None, **kw) -> dict:
    """Clean stop: leave the arrs guarded, the next start releases them once healthy."""
    return tick(db, env, force_hold=True, **kw)
