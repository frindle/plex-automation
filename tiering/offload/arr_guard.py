"""Keep the arrs' own scheduled refresh from dropping offloaded files while tierfs or AltMount is down.

Radarr and Sonarr refresh every item on a timer and, by default, rescan its folder afterwards
(``rescanAfterRefresh``). With tierfs or AltMount down the links dangle, the rescan sees no file and
deletes the file record (MissingFromDisk): the item is "missing" and may be downloaded again.

So while the stack is unhealthy this sets each arr's ``rescanAfterRefresh`` to ``never`` through
``/api/v3/config/mediamanagement``, and puts the old value back once the stack has been healthy on
two passes in a row. Crash safe: the old value is written to the state db (kv ``arr_guard``) BEFORE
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

_streak: dict = {}


def _named(env=None):
    e = os.environ if env is None else env
    try:
        radarrs, sonarrs = register.clients_from_env(e)
    except register.ArrError:
        return []
    return ([(f"radarr{i}", c) for i, c in enumerate(radarrs)]
            + [(f"sonarr{i}", c) for i, c in enumerate(sonarrs)])


def _engage(db, marks, name, c) -> str:
    cfg = c.get(PATH) or {}
    cur = cfg.get(SETTING)
    if cur is None:
        return "no such setting"
    if cur == HELD:
        return "already never"
    marks[name] = {"orig": cur}
    st.kv_set(db, KV, marks)  # recorded before the change: a crash after the PUT still restores
    cfg[SETTING] = HELD
    c.put(PATH + f"/{cfg.get('id', 1)}", cfg)
    return "held"


def _release(db, marks, name, c) -> str:
    cfg = c.get(PATH) or {}
    if cfg.get(SETTING) == HELD:
        cfg[SETTING] = marks[name]["orig"]
        c.put(PATH + f"/{cfg.get('id', 1)}", cfg)
        res = "restored"
    else:
        res = "left (changed meanwhile)"
    marks.pop(name, None)
    st.kv_set(db, KV, marks)
    return res


def tick(db, env=None, *, clients=None, healthy=None, force_hold=False) -> dict:
    """One pass. Returns {arr name: what happened}. Never raises. No arr, no health call."""
    out = {}
    try:
        named = clients if clients is not None else _named(env)
        marks = dict(st.kv_get(db, KV, {}) or {})
        named = list(named) + [(n, None) for n in marks if n not in dict(named)]
        if not named:
            return out
        ok = False if force_hold else bool((healthy or notify.stack_healthy)(
            os.environ if env is None else env))
        for name, c in named:
            if c is None:
                continue
            try:
                if ok:
                    _streak[name] = _streak.get(name, 0) + 1
                    if name in marks and _streak[name] >= CONFIRM:
                        out[name] = _release(db, marks, name, c)
                else:
                    _streak[name] = 0
                    out[name] = _engage(db, marks, name, c) if name not in marks else "held"
            except Exception as ex:  # noqa: BLE001  # the record stays: tried again next pass
                out[name] = f"failed: {type(ex).__name__}"
    except Exception as ex:  # noqa: BLE001
        log.warning("arr guard: %s", type(ex).__name__)
    return out


def hold(db, env=None, **kw) -> dict:
    """Clean stop: leave the arrs guarded, the next start releases them once healthy."""
    return tick(db, env, force_hold=True, **kw)
