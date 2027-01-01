"""Who gets by with a short local start (TIERING_SHORT_START_S of play instead of TIERING_HEAD_MIN_S): a movie nobody
watched for QUIET_S, with another release that could fill a lost stretch. Anything that cannot be told is a no."""
from __future__ import annotations

from . import backups, plex_watch, state as st

QUIET_S = 182 * 86400


def unquiet(db, rk, now) -> str:
    """Why the movie Plex calls `rk` may be watched again soon, or "": played by any account, or added, in the last
    182 days. Our own record of plays counts too (a wiped Plex history); a Plex that does not answer counts as watched."""
    if not rk:
        return "Plex does not know the movie"
    if now - st.last_plays(db).get(str(rk), 0.0) < QUIET_S:
        return "watched in the last 182 days"
    try:
        seen = plex_watch.last_seen(rk)
    except Exception as e:  # noqa: BLE001
        return f"Plex did not say when it was last watched ({type(e).__name__})"
    return "watched or added in the last 182 days" if now - seen < QUIET_S else ""


def found(detail) -> bool:
    """Every article is on some provider (qualify.stat_detail). A capped list of what one lacks cannot tell."""
    got = list(detail.values())
    if any(v.get("status") == "ok" for v in got):
        return True
    if not got or any(v.get("status") != "missing" or v.get("missing_ids") is None
                      or v.get("missing", 0) > len(v["missing_ids"]) for v in got):
        return False
    return not set.intersection(*(set(v["missing_ids"]) for v in got))


def spares(db, row) -> list[str]:
    """The NZBs that could fill a lost stretch of the row: its twin, and the backups that did not fail their proof."""
    return ([row["twin_nzb_path"]] if row.get("twin_nzb_path") else []) + [
        e["nzb"] for e in backups.load(db, row) if backups._tier(e) < 2]
