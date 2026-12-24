"""The log of lost pieces, built from the events table (no record of its own, so past losses are in it).

A loss opens with an event that says a stretch of a file is on no copy or reads wrong (``OPENERS``),
takes the steps that follow on the same row (``STEPS``) and ends with the first of ``ENDS``; a loss
that has not ended says so. Two losses of one row at different places in the file are two entries: an
end that names a place (a chunk that reads right again) ends only the loss there, any other end (a swap,
a promote, a repair of the whole file) ends every open loss of the row. Facts an event does not carry (old events, or a step found elsewhere)
show as "not recorded". Rows a test owns (``is_test(id)``) are listed apart and left out of the totals.
Written beside the weekly report at the end of each check; read it from time to time for issues to
address. It raises no alert.
"""
from __future__ import annotations

import collections
import os
import re
from datetime import datetime, timezone

from .newznab import read_archived

FILE = "lost_pieces.md"
NR = "not recorded"
DAY = 86400.0

# opening event -> how it was found when the event does not say
OPENERS = {"articles_gone": None, "readback_wrong": "read-back", "bad_chunk": "during play",
           "promote_short_remote": "a promote", "promote_unreadable_remote": "a promote",
           "full_read_mismatch": "monthly full read", "lost_exact_file": None}
STEPS = {"weekly_flag": "flagged for promotion", "substitute_failed": "swap failed",
         "lost_restore_started": "restore started", "lost_restore_failed": "restore failed",
         "redownload_requested": "re-download asked of the arr", "failed": "marked failed",
         "remote_reimported": "remote imported again", "lost_unconfirmed": "not confirmed yet",
         "live_rebuild_started": "rebuild from another release started",
         "live_rebuild_held": "rebuild from another release held up",
         "live_rebuild_failed": "rebuild from another release failed",
         "parity_repair_started": "PAR2 repair started", "parity_repair_failed": "PAR2 repair failed"}
ENDS = {"release_dead": ("swapped", "swapped to another release"),
        "stitched": ("recovered", "the stretch rebuilt from another release"),
        "lost_recovered": ("recovered", "the file is back"),
        "articles_back": ("recovered", "the pieces were back before the swap"),
        "bad_chunk_recovered": ("recovered", "the chunk read right again"),
        "lost_restore_done": ("recovered", "restored from another release"),
        "redownload_done": ("recovered", "re-downloaded"),
        "full_read_fluke": ("recovered", "a fluke"),
        "parity_repaired": ("recovered", "repaired from the PAR2 parity"),
        "promoted": ("recovered", "the file is whole on disk again"),
        "bulk_restore_done": ("recovered", "brought back by the bulk restore"),
        "restore_done": ("swapped", "restored as another release"),
        "l_superseded": ("retired", "the arr put another file in its place"),
        "l_gone": ("retired", "the library file is gone")}
KINDS = (*OPENERS, *STEPS, *ENDS)
PRE_S = 3600.0  # a flag logged this long before the event that opens a loss belongs to it
AGES = ((90, "under 3 months"), (365, "3 to 12 months"), (3 * 365, "1 to 3 years"),
        (5 * 365, "3 to 5 years"), (1e9, "over 5 years"))


def nzb_facts(path, ids) -> tuple[float | None, list | None]:
    """(when the upload was posted, where in the file the `ids` sit as [first, last] shares of its
    bytes) from an archived NZB; None for what it does not say."""
    try:
        raw = read_archived(path).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001  # no NZB, no facts
        return None, None
    dates = [int(d) for d in re.findall(r'<file\b[^>]*\bdate="(\d+)"', raw)]
    segs = re.findall(r'<segment\b[^>]*\bbytes="(\d+)"[^>]*>\s*([^<\s]+)\s*<', raw)
    total, cum, hit = sum(int(b) for b, _ in segs) or 1, 0, []
    for b, mid in segs:
        if mid in ids:
            hit.append(cum / total)
        cum += int(b)
    return (float(min(dates)) if dates else None), ([round(hit[0], 4), round(hit[-1], 4)] if hit else None)


def _events(db) -> list[dict]:
    import json
    q = ",".join("?" * len(KINDS))
    return [{"id": i, "ts": ts, "kind": k, "detail": json.loads(d or "{}")} for i, ts, k, d in db.execute(
        f"SELECT id, ts, kind, detail FROM events WHERE kind IN ({q}) ORDER BY seq", KINDS)]


def _place(d, row) -> list | None:
    """Where in the file an event points, as [first, last] shares of its bytes: its `where`, or its
    byte `offset`; None when it says neither."""
    if d.get("where"):
        return d["where"]
    try:
        x = round(float(d["offset"]) / float(row["size"]), 4)
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    return [x, x]


def _same_loss(a, b) -> bool:
    """Two places that overlap, or one that is not known, are one loss."""
    return not a or not b or (a[0] <= b[1] and b[0] <= a[1])


def build(db, state, is_test=None) -> list[dict]:
    """Every loss, oldest first."""
    out, open_, pre = [], {}, {}
    for e in _events(db):
        id, k, d, ts = e["id"], e["kind"], e["detail"], e["ts"]
        cur = open_.setdefault(id, [])  # the row's open losses
        if k in OPENERS:
            row = state.get(db, id) or {}
            where = _place(d, row)
            if any(_same_loss(c["where"], where) for c in cur):
                continue
            pre_k = pre.get(id)
            loss = {
                "ts": ts, "id": id, "test": bool(is_test and is_test(id)),
                "title": row.get("title") or (os.path.basename(str(row["lib_path"])) if row.get("lib_path") else None),
                "release": row.get("release_name"), "posted": d.get("posted"),
                "providers": d.get("providers"), "pieces": d.get("articles"), "where": where,
                "found": d.get("found") or OPENERS[k], "steps": [], "outcome": None}
            if pre_k and ts - pre_k[0] <= PRE_S:
                loss["steps"].append(STEPS["weekly_flag"])
            cur.append(loss)
            out.append(loss)
        elif k in STEPS and cur:
            for c in cur:
                c["steps"].append(STEPS[k])
        elif k == "weekly_flag":
            pre[id] = (ts, k)
        elif k in ENDS and cur:
            at = _place(d, state.get(db, id) or {}) if "offset" in d else d.get("where")
            for c in [c for c in cur if _same_loss(c["where"], at)]:
                c["outcome"], text = ENDS[k]
                c["steps"].append(text)
                cur.remove(c)
    return out


def _age(e) -> str:
    return NR if not e["posted"] else f"{int((e['ts'] - float(e['posted'])) // DAY)} days"


def _bucket(e) -> str:
    if not e["posted"]:
        return NR
    days = (e["ts"] - float(e["posted"])) / DAY
    return next(label for lim, label in AGES if days < lim)


def _group(e) -> str:
    rel = str(e["release"] or "")
    g = rel.rsplit("-", 1)[-1] if "-" in rel and " " not in rel else ""
    return g if 0 < len(g) <= 20 else NR


def _line(e) -> str:
    where = NR if not e["where"] else f"{e['where'][0] * 100:.0f}% to {e['where'][1] * 100:.0f}%"
    return " | ".join([
        datetime.fromtimestamp(e["ts"], timezone.utc).strftime("%Y-%m-%d"),
        f"{e['title'] or NR} ({e['release'] or NR})", f"upload age {_age(e)}",
        f"providers: {', '.join(e['providers']) if e['providers'] else NR}",
        f"pieces: {e['pieces'] if e['pieces'] is not None else NR} at {where}",
        f"found: {e['found'] or NR}", f"done: {', '.join(e['steps']) or 'nothing'}",
        f"ended: {e['outcome'] or 'not ended'}" + (" (test)" if e["test"] else "")])


def write(db, path, now, state, is_test=None) -> str:
    """Write the log to `path`; returns the line for the weekly report."""
    es = build(db, state, is_test)
    real = [e for e in es if not e["test"]]
    month = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m")
    by = collections.defaultdict(collections.Counter)
    for e in real:
        by["month"][datetime.fromtimestamp(e["ts"], timezone.utc).strftime("%Y-%m")] += 1
        for p in e["providers"] or [NR]:
            by["provider"][p] += 1
        by["upload age"][_bucket(e)] += 1
        by["release group"][_group(e)] += 1
    L = ["# Lost pieces", "",
         f"{len(real)} losses (test rows left out: {len(es) - len(real)}); "
         f"{sum(1 for e in real if not e['outcome'])} not ended. "
         "A loss with a provider or position shown as not recorded predates what the check writes now.", ""]
    for name, c in by.items():
        L += [f"## By {name}"] + [f"- {k}: {n}" for k, n in sorted(c.items())] + [""]
    L += ["## Losses, newest first"] + ([f"- {_line(e)}" for e in reversed(real)] or ["None."])
    tests = [e for e in es if e["test"]]
    if tests:
        L += ["", "## Test rows (not in the totals)"] + [f"- {_line(e)}" for e in reversed(tests)]
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(L) + "\n")
    os.replace(tmp, path)
    return (f"Lost pieces: {len(real)} logged ({by['month'][month]} this month), "
            f"{sum(1 for e in real if not e['outcome'])} not ended; see {FILE}.")
