"""Keep the arrs' own scheduled refresh from dropping offloaded files while tierfs or AltMount is down.

Radarr and Sonarr refresh every item on a timer and, by default, rescan its folder afterwards
(``rescanAfterRefresh``). With tierfs or AltMount down the links dangle, the rescan sees no file and
deletes the file record (MissingFromDisk): the item is "missing" and may be downloaded again.

So while the stack is unhealthy this sets each arr's ``rescanAfterRefresh`` to ``never`` through
``/api/v3/config/mediamanagement``, and puts the owner's value back once the stack has been healthy
on CONFIRM checks in a row spanning RELEASE_AFTER_S (the streak is kept in the state db, so
``--once`` runs from cron release too). It only ever engages while offloaded links can exist (a
row offloading, offloaded, promoting or failed with a library path): a dry run of a fresh install
never touches an arr. Who calls it:
  * the runner, on its own timer (``TIERING_ARR_GUARD_S``, default 15 s) and at the start of each
    pass, so a long pass never delays the hold;
  * the runner on a clean stop (``hold``): a stopped runner cannot guard a restart;
  * the supervisor before it starts tierfs (``hold_at_start``): after a power loss, an OOM kill or
    a SIGKILL nothing else held the arrs, and they run their overdue refresh soon after a restart.

Records (kv ``arr_guard``) are keyed by the arr's name: its kind and a salted hash of its URL
(``register.arr_name``; the salt is random and kept in the db, kv ``arr_salt``). Each record also
keeps a salted hash of the API key, so an arr whose URL was spelled another way (IP and host name,
a port, a proxy, https) is found again by its key. A record is NEVER dropped while its arr shows
``never``: one whose arr is no longer configured (or cannot be told apart) is kept and reported
(the runner raises an ``arr_guard_unmatched`` alert); it is put back when the arr is configured
again, or the owner sets the value by hand and runs ``python -m offload.arr_guard --forget NAME``.

Crash safe: the old value is written to the db BEFORE the arr is changed and every check restores
from that record, so a process that died while holding the setting puts it back later. An unhealthy
check puts ``never`` back when a first change failed or the process died between the record and the
change. A value that was already ``never`` is never touched; a value someone changed meanwhile (no
longer ``never``) is left alone and its record dropped. One guard runs at a time (a lock file next
to the state db): the runner's timer, its pass, its stop, the supervisor and the CLI never mix.
Keys and URLs are never logged.
"""
from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import secrets
import sys
import threading
import time

from . import notify, register, state as st

log = logging.getLogger(__name__)

KV = "arr_guard"
SALT_KV = "arr_salt"
SETTING = "rescanAfterRefresh"
HELD = "never"
PATH = "/api/v3/config/mediamanagement"
CONFIRM = 2  # healthy checks in a row before the owner's value is put back ...
RELEASE_AFTER_S = 120.0  # ... spanning at least this long
EVERY_S = 15.0  # the runner's own timer (TIERING_ARR_GUARD_S)
TIMEOUT_S = 10.0  # per arr request: a hung arr never holds up a stop or the supervisor for long
LINK_STATES = ("offloading", "offloaded", "promoting", "failed")
UNMATCHED = "held, arr not configured"

_mu = threading.RLock()
_last: dict = {}  # name -> the last result logged: a steady state is logged once


def salt(db) -> str:
    """The random salt of the arr names, made once and kept in the state db."""
    v = st.kv_get(db, SALT_KV)
    if not v:
        v = st.kv_update(db, SALT_KV, lambda cur: cur or secrets.token_hex(16))
    return str(v)


def links_exist(db) -> bool:
    """A library path may be a link into tierfs. Unknown (the db cannot be read): True."""
    try:
        q = (f"SELECT 1 FROM files WHERE lib_path IS NOT NULL AND state IN "
             f"({','.join('?' * len(LINK_STATES))}) LIMIT 1")
        return db.execute(q, LINK_STATES).fetchone() is not None
    except Exception:  # noqa: BLE001
        return True


def _db_file(db) -> str:
    try:
        for r in db.execute("PRAGMA database_list").fetchall():
            if r[1] == "main":
                return r[2] or ""
    except Exception:  # noqa: BLE001
        pass
    return ""


@contextlib.contextmanager
def _locked(db):
    """One guard at a time, in this process (threads) and across processes (a lock file next to
    the state db: the runner, the supervisor, the CLI)."""
    with _mu:
        path = _db_file(db)
        fh = open(path + ".arr_guard.lock", "a") if path else None
        try:
            if fh is not None:
                fcntl.flock(fh, fcntl.LOCK_EX)
            yield
        finally:
            if fh is not None:
                fh.close()


def _marks(db) -> dict:
    v = st.kv_get(db, KV, {}) or {}
    return {k: dict(r) for k, r in v.items() if isinstance(r, dict)} if isinstance(v, dict) else {}


def _save(db, marks):
    st.kv_set(db, KV, marks)


def _kind(name: str) -> str:
    return name.split("-", 1)[0]


def _put(c, cfg, value):
    cfg[SETTING] = value
    c.put(PATH + f"/{cfg.get('id', 1)}", cfg)


def _engage(db, marks, name, kid, c) -> str:
    cfg = c.get(PATH) or {}
    cur = cfg.get(SETTING)
    if cur is None:
        return "no such setting"
    if cur == HELD:
        return "already never"
    marks[name] = {"orig": cur, "kid": kid}
    _save(db, marks)  # recorded before the change: a crash after the PUT still restores
    _put(c, cfg, HELD)
    return "engaged"


def _reengage(db, marks, name, c) -> str:
    """A record exists and the stack is down again. The first PUT may have failed or the process
    may have died between the record and the PUT: if the arr still shows the saved value, hold it
    again. A value the owner changed meanwhile is left alone."""
    m = marks[name]
    if m.get("ok") or "ok_ts" in m:
        m["ok"] = 0  # a healthy streak is broken
        m.pop("ok_ts", None)
        _save(db, marks)
    cfg = c.get(PATH) or {}
    cur = cfg.get(SETTING)
    if cur == HELD:
        return "held"
    if cur == m.get("orig"):
        _put(c, cfg, HELD)
        return "held again"
    return "changed meanwhile"


def _confirm(db, marks, name, c, now) -> str:
    m = marks[name]
    m["ok"] = int(m.get("ok") or 0) + 1
    m.setdefault("ok_ts", now)
    _save(db, marks)
    if m["ok"] < CONFIRM or now - float(m["ok_ts"]) < RELEASE_AFTER_S:
        return "waiting to restore"
    cfg = c.get(PATH) or {}
    if cfg.get(SETTING) == HELD:
        _put(c, cfg, m["orig"])
        res = "restored"
    else:
        res = "left (changed meanwhile)"
    marks.pop(name, None)
    _save(db, marks)
    return res


def _match(db, marks, named, out) -> dict:
    """Records whose name no configured arr has. The URL was spelled another way: the one
    configured arr of the same kind with the record's key id and no record of its own takes the
    record over. Otherwise the record is KEPT (that arr may still show never) and reported."""
    names = {n for n, _k, _c in named}
    notes = {}
    for n in sorted(n for n in marks if n not in names):
        kid = marks[n].get("kid")
        cand = [m for m, k, _c in named
                if kid and k == kid and _kind(m) == _kind(n) and m not in marks]
        if len(cand) == 1:
            marks[cand[0]] = marks.pop(n)
            _save(db, marks)
            notes[cand[0]] = "found again by its API key (its URL changed)"
        else:
            why = "two arrs have its API key" if cand else "no configured arr has its URL or API key"
            out[n] = f"{UNMATCHED} ({why}); its own value: {marks[n].get('orig')}"
    return notes


def _named(db, e, clients):
    """([(name, key id, client)], whether that list is every arr the owner configured)."""
    if clients is not None:  # an explicit [(name, client)] list (tests): never re-matched
        s = salt(db) if clients else ""
        return [(n, register.arr_name(_kind(n), c, s)[1], c) for n, c in clients], False
    try:
        radarrs, sonarrs = register.clients_from_env(e, timeout=TIMEOUT_S)
    except register.ArrError:
        return [], False  # unusable arr settings: no record may be judged unmatched
    if not radarrs and not sonarrs:
        return [], True  # no salt made (no write) while no arr is configured
    s = salt(db)
    return [(*register.arr_name(kind, c, s), c)
            for kind, cl in (("radarr", radarrs), ("sonarr", sonarrs)) for c in cl], True


def _tick(db, e, clients, healthy, force_hold, now, links) -> dict:
    out = {}
    named, known = _named(db, e, clients)
    marks = _marks(db)
    notes = _match(db, marks, named, out) if known else {}
    if not named:
        return out
    may_engage = links_exist(db) if links is None else bool(links)
    if not may_engage and not any(n in marks for n, _k, _c in named):
        return out  # nothing held and no link to guard (a fresh install, a dry run): no call
    ok = False if force_hold else bool((healthy or notify.stack_healthy)(e))
    for name, kid, c in named:
        try:
            if name in marks:
                if kid and marks[name].get("kid") != kid:  # a new API key: follow it
                    marks[name]["kid"] = kid
                    _save(db, marks)
                res = _confirm(db, marks, name, c, now) if ok else _reengage(db, marks, name, c)
            elif ok or not may_engage:
                continue
            else:
                res = _engage(db, marks, name, kid, c)
        except Exception as ex:  # noqa: BLE001  # the record stays: tried again next check
            res = f"failed: {type(ex).__name__}"
        out[name] = f"{notes[name]}; {res}" if name in notes else res
    return out


def _log(out):
    for n, res in out.items():
        if _last.get(n) == res:
            continue
        _last[n] = res
        bad = res.startswith(("failed", UNMATCHED))
        (log.warning if bad else log.info)("arr guard %s: %s", n, res)


def tick(db, env=None, *, clients=None, healthy=None, force_hold=False, now=None,
         links=None) -> dict:
    """One check. Returns {arr name: what happened}; an arr with nothing to do is left out.
    Never raises. No arr configured, no health call."""
    out = {}
    try:
        with _locked(db):
            out = _tick(db, os.environ if env is None else env, clients, healthy, force_hold,
                        time.time() if now is None else now, links)
    except Exception as ex:  # noqa: BLE001
        log.warning("arr guard: %s", type(ex).__name__)
    _log(out)
    return out


def hold(db, env=None, **kw) -> dict:
    """The stack is (or is about to be) down: hold every arr while offloaded links exist."""
    return tick(db, env, force_hold=True, **kw)


def hold_at_start(env=None) -> dict:
    """The supervisor, before tierfs starts (its links dangle until it is up). {} without a state
    db; nothing is held without offloaded links."""
    e = os.environ if env is None else env
    path = e.get("TIERING_DB") or ""
    if not path or not os.path.exists(path):
        return {}
    db = st.open_db(path)
    try:
        return hold(db, e)
    finally:
        db.close()


def unmatched(out: dict) -> dict:
    """The results of `tick` that need the owner: a held arr that is no longer configured."""
    return {n: r for n, r in out.items() if r.startswith(UNMATCHED)}


def main(argv=None, env=None) -> int:
    """python -m offload.arr_guard --list | --forget NAME"""
    argv = sys.argv[1:] if argv is None else argv
    e = os.environ if env is None else env
    if not e.get("TIERING_DB") or argv[:1] not in (["--list"], ["--forget"]) or (
            argv[:1] == ["--forget"] and len(argv) != 2):
        print("usage: python -m offload.arr_guard --list | --forget NAME (needs TIERING_DB)",
              file=sys.stderr)
        return 2
    db = st.open_db(e["TIERING_DB"])
    try:
        with _locked(db):
            marks = _marks(db)
            if argv[0] == "--list":
                for n, m in sorted(marks.items()):
                    print(f"{n}: held, its own value {m.get('orig')}")
                return 0
            if argv[1] not in marks:
                print(f"{argv[1]}: no such record", file=sys.stderr)
                return 1
            m = marks.pop(argv[1])
            _save(db, marks)
            print(f"{argv[1]}: record dropped; set its rescan after refresh back to "
                  f"{m.get('orig')} by hand if it still shows never")
            return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
