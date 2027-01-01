"""The NZBs Radarr and Sonarr took from the search sites (their history's "grabbed" events carry the release guid).
NzbStore counts them as downloaded. Read at most once an hour; no answer = go on with what was read before."""
from __future__ import annotations

import logging
import threading
import time

from . import register

log = logging.getLogger(__name__)

EVERY_S = 3600.0
RETRY_S = 300.0  # after a failed read
PAGE = 1000  # the newest grabs of each arr; older ones are months back
_seen = {"t": None, "guids": frozenset(), "good": False, "first": None, "said": False}
_mu = threading.Lock()


def taken(env=None, clock=time.time):
    """The guids the arrs took, or None until the first good read after a start (callers wait, not dead). If the arrs stay
    unreachable for over an hour from the first ask, go on without (the list's own "taken" lines still hold), logged once."""
    with _mu:  # one thread reads; a second one right after a start waits for the answer, never sees an empty set
        now = clock()
        if _seen["first"] is None:
            _seen["first"] = now
        if _seen["t"] is None or now - _seen["t"] >= EVERY_S:
            _seen["t"] = now
            try:
                out = set()
                for clients in register.clients_from_env(env, timeout=15):
                    for c in clients:
                        page = c.get("/api/v3/history", eventType=1, pageSize=PAGE, sortKey="date", sortDirection="descending")
                        out |= {str((r.get("data") or {}).get("guid")) for r in (page or {}).get("records", []) if (r.get("data") or {}).get("guid")}
                _seen["guids"], _seen["good"] = frozenset(out), True
            except Exception as e:  # noqa: BLE001  # the type only: a message can hold a URL
                _seen["t"] = now - EVERY_S + RETRY_S  # asked again in 5 minutes, not an hour
                log.warning("arr grabs not read (%s)", type(e).__name__)
        if _seen["good"]:
            return _seen["guids"]
        if now - _seen["first"] > EVERY_S:
            if not _seen["said"]:
                _seen["said"] = True
                log.warning("arr grabs not readable for over an hour: going on with the list's own taken lines")
            return frozenset()
        return None
