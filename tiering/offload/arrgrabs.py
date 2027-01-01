"""The NZBs Radarr and Sonarr took from the search sites (their history's "grabbed" events carry the release guid).
NzbStore counts them as downloaded. Read at most once an hour; no answer = go on with what was read before."""
from __future__ import annotations

import logging
import time

from . import register

log = logging.getLogger(__name__)

EVERY_S = 3600.0
RETRY_S = 300.0  # after a failed read
PAGE = 1000  # the newest grabs of each arr; older ones are months back
_seen = {"t": None, "guids": frozenset()}


def taken(env=None, clock=time.time) -> frozenset:
    now = clock()
    if _seen["t"] is not None and now - _seen["t"] < EVERY_S:
        return _seen["guids"]
    _seen["t"] = now
    try:
        out = set()
        for clients in register.clients_from_env(env, timeout=15):
            for c in clients:
                page = c.get("/api/v3/history", eventType=1, pageSize=PAGE, sortKey="date", sortDirection="descending")
                out |= {str((r.get("data") or {}).get("guid")) for r in (page or {}).get("records", []) if (r.get("data") or {}).get("guid")}
        _seen["guids"] = frozenset(out)
    except Exception as e:  # noqa: BLE001  # the type only: a message can hold a URL
        _seen["t"] = now - EVERY_S + RETRY_S  # asked again in 5 minutes, not an hour
        log.warning("arr grabs not read (%s)", type(e).__name__)
    return _seen["guids"]
