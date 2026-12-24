"""A ranked list of backups per offloaded file: other uploads of the same title that can stand in
for the file's own when its articles are gone (substitute.choose and the live stitch read it in
order before they ask an indexer).

Kept in the state database, kv ``backups:<row id>`` = {"list": [entry, ...], "dead": [archive path, ...]}.
An entry: ``nzb`` (the archived NZB), ``hash`` (qualify.content_key: identifies the upload),
``seen`` (when the nightly check last found every article on every provider), ``proven`` (None, or
what ``substitute.prove_backup`` stored: ok, ts, facts, spots, why) and ``diff`` (what differs from
the original: title, resolution). ``dead`` keeps the archives of uploads that died or failed for good,
so a search never takes them again.

``rows.nzb_path2`` is always the first entry: qualify still fills it, and a row with only an
``nzb_path2`` has a list of one (made here when it is read), so no row needs a manual step.

What a proof does not show: the import, the first bytes' probe, same_cut and three small reads say
the release opens, is the same cut with the same tracks and delivers bytes at the start, middle and
end. They do not show that the audio, the encode or the bytes a rebuild writes are right; only a
rebuild shows that. A failed proof moves an entry down (a durable one out); it never touches a file
and a rebuild may still try it.
"""
from __future__ import annotations

import logging
import time

from . import state as st

log = logging.getLogger(__name__)

KEY = "backups:"
NEXT = "backups_next:"  # per row: no top-up search before this time
MAX_BACKUPS = 3
DEAD_MAX = 8
# A night's top-up takes at most FILL_SHARE of a day's grabs and searches (the indexers' configured
# budgets, summed), so the rest is left for offloads, a viewer's live search and swaps. A file
# takes about 2 grabs (candidates are verified by grab) and 4 searches (a search reads up to 3 pages).
FILL_SHARE = 0.4
GRABS_PER_FILE = 2
SEARCHES_PER_FILE = 4
DEFAULT_DAY = (10, 30)  # the indexer client's default grab and search budgets per indexer
FILL_RETRY_S = 3 * 86400.0  # a row searched is not searched again for this long, found or not
PROVE_FILES = 3  # proofs per night: each one import and about 10 MiB read, no indexer call
PROVE_RETRY_S = 7 * 86400.0
SPOT_LEN = 1 << 20


def day_budget(indexers) -> tuple[int, int]:
    """(grabs, searches) the configured indexers allow in a day, all of them together."""
    try:
        ix = list(indexers.indexers)
        return (sum(indexers._budget("grab", i.name) for i in ix),
                sum(indexers._budget("search", i.name) for i in ix))
    except AttributeError:  # not a Newznab client: the defaults for one indexer
        return DEFAULT_DAY


def fill_caps(day) -> tuple[int, int, int]:
    """(files, grabs, searches) one night's top-up may use, from a day's (grabs, searches)."""
    grabs, searches = int(day[0] * FILL_SHARE), int(day[1] * FILL_SHARE)
    return max(1, min(grabs // GRABS_PER_FILE, searches // SEARCHES_PER_FILE)), grabs, searches


def _rec(db, row, s=st) -> dict:
    v = s.kv_get(db, KEY + str(row["id"]))
    return v if isinstance(v, dict) else {}


def new_entry(path, raw=None, diff=None, seen=None) -> dict:
    from .qualify import content_key
    return {"nzb": path, "hash": content_key(raw) if raw else None, "seen": seen,
            "proven": None, "diff": diff or {}}


def load(db, row, s=st) -> list[dict]:
    """The row's backups, best first. The row's nzb_path2 leads when the list does not hold it."""
    es = [e for e in (_rec(db, row, s).get("list") or []) if isinstance(e, dict) and e.get("nzb")]
    p2 = row.get("nzb_path2")
    if p2 and all(e["nzb"] != p2 for e in es):
        es.insert(0, new_entry(p2))
    return es[:MAX_BACKUPS]


def paths(db, row, s=st) -> list[str]:
    return [e["nzb"] for e in load(db, row, s)]


def dead(db, row, s=st) -> list[str]:
    return [p for p in (_rec(db, row, s).get("dead") or []) if isinstance(p, str)]


def _tier(e) -> int:
    p = e.get("proven")
    return 1 if not p else (0 if p.get("ok") else 2)  # proven, unproven, failed its proof


def save(db, row, entries, dead_add=(), s=st) -> str | None:
    """Store the list (proven first, failed last, MAX_BACKUPS at most) and return its first path:
    what nzb_path2 must be."""
    es = sorted(entries, key=_tier)[:MAX_BACKUPS]
    dd = [p for p in dead(db, row, s) if p not in dead_add] + list(dead_add)
    key = KEY + str(row["id"])
    if es or dd:
        s.kv_set(db, key, {"list": es, "dead": dd[-DEAD_MAX:]})
    else:
        s.kv_del(db, key)
    return es[0]["nzb"] if es else None


def sync(db, row, first, s=st) -> None:
    """nzb_path2 follows the first entry (the row's state as it is now)."""
    cur = s.get(db, row["id"])
    if cur is not None and cur.get("nzb_path2") != first:
        s.update_if(db, row["id"], cur["state"], nzb_path2=first)


def best_proven(db, row, s=st) -> dict | None:
    for e in load(db, row, s):
        if (e.get("proven") or {}).get("ok"):
            return e
    return None


def set_proof(db, row, path, res, s=st, now=None) -> None:
    """Store a proof's result on the entry. Failed: it moves down, and out when the refusal is
    durable (the caller says so). Nothing else changes."""
    es = load(db, row, s)
    now = time.time() if now is None else now
    drop = ()
    for e in es:
        if e["nzb"] == path:
            e["proven"] = {**res, "ts": now}
    if not res.get("ok") and res.get("durable"):
        es = [e for e in es if e["nzb"] != path]
        drop = (path,)
    sync(db, row, save(db, row, es, drop, s), s)
    s.log_event(db, row["id"], "backup_proof", {"ok": bool(res.get("ok")), "why": res.get("why"),
                                               "spots": res.get("spots")})


def _ids(paths_) -> frozenset:
    from .newznab import nzb_segment_ids, read_archived
    out = frozenset()
    for p in paths_:
        try:
            out |= nzb_segment_ids(read_archived(p))
        except Exception:  # noqa: BLE001  # an archive that cannot be read excludes nothing
            pass
    return out


def par2_ruled_out(db, row, read_nzb, now=None, s=st) -> bool:
    """True only when a PAR2 repair cannot help this row's own upload: it has no recovery volumes,
    or its last tries ended for good. Lost slices are not counted (that needs the PAR2 index and
    the stub, not a night's pass), so a row with recovery data is not ruled out."""
    from . import repair
    from .qualify import content_key
    try:
        raw = read_nzb(row["nzb_path"])
        if not sum(n for n, _ in repair.plan_vols(raw)):
            return True
        return not repair.allowed(s.kv_get(db, repair.KEY + str(row["id"])), content_key(raw),
                                  time.time() if now is None else now)
    except Exception:  # noqa: BLE001  # not readable: not ruled out
        return False


def prove_some(db, rows, prove, stop=None, s=st, now=None) -> int:
    """Prove up to PROVE_FILES backups of these rows: the first entry that is unproven (or failed
    long ago), rows with no proven backup first. `prove(row, path)` -> {"ok", "why", "durable",
    "facts", "spots"} (substitute.prove_backup). Returns how many were proven."""
    now = time.time() if now is None else now
    todo = []
    for r in rows:
        row = s.get(db, r["id"])
        if row is None or row["state"] != "offloaded":
            continue
        es = load(db, row, s)
        pend = [e for e in es if not e.get("proven")
                or (not e["proven"].get("ok") and now - float(e["proven"].get("ts") or 0) >= PROVE_RETRY_S)]
        if pend:
            todo.append((any((e.get("proven") or {}).get("ok") for e in es), str(row["id"]), row, pend[0]["nzb"]))
    todo.sort(key=lambda t: t[:2])
    n = 0
    for _, _, row, path in todo[:PROVE_FILES]:
        if stop is not None and stop():
            break
        try:
            res = prove(row, path)
        except Exception as e:  # noqa: BLE001  # a fault is no verdict: tried again next night
            log.warning("backup proof %s: %s", str(row["id"])[:8], type(e).__name__)
            continue
        set_proof(db, row, path, res, s, now)
        n += 1
    return n


def fill(db, rows, *, search, archive, stop=None, spent=None, now=None, day=DEFAULT_DAY, s=st) -> int:
    """Top short lists up, a few rows a night, those with the fewest backups first. `archive(row, raw, title)` -> path; `search(row,
    exclude_ids, need, over)` -> qualify.score_with_packs' result with its "candidates" (`over()` is
    true once the night's grab allowance is used: the verify it builds must then answer None).
    `spent()` -> (grabs, searches) the indexers' client has counted. Rows with no backup at all are
    left to the nightly's own search. `day`: (grabs, searches) the indexers allow in a day (day_budget).
    Returns how many rows were searched."""
    from .newznab import NewznabError
    from .qualify import content_key, source_resolution
    max_files, max_grabs, max_searches = fill_caps(day)
    now = time.time() if now is None else now
    spent = spent or (lambda: (0, 0))
    todo = []
    for r in rows:
        row = s.get(db, r["id"])
        if row is None or row["state"] != "offloaded" or not row.get("nzb_path"):
            continue
        n = len(load(db, row, s))
        if 1 <= n < MAX_BACKUPS and float(s.kv_get(db, NEXT + str(row["id"])) or 0) <= now:
            todo.append((n, str(row["id"]), row))
    todo.sort(key=lambda t: t[:2])
    g0, s0 = spent()
    done = 0
    for _, rid, row in todo:
        if done >= max_files or (stop is not None and stop()):
            break
        g, q = spent()
        if done and (g - g0 >= max_grabs or q - s0 >= max_searches):
            break
        s.kv_set(db, NEXT + rid, now + FILL_RETRY_S)  # before the search, as substitute does
        done += 1
        es = load(db, row, s)
        try:
            exclude = _ids([row["nzb_path"], *(e["nzb"] for e in es), *dead(db, row, s)])
            sc = search(row, exclude, MAX_BACKUPS - len(es), lambda: spent()[0] - g0 >= max_grabs)
        except NewznabError:  # every indexer failed or its budget is spent: tomorrow, not in 3 days
            s.kv_del(db, NEXT + rid)
            break
        except Exception as e:  # noqa: BLE001
            log.warning("backup top-up %s: %s", rid[:8], type(e).__name__)
            continue
        added = 0
        for c in sc.get("candidates") or []:
            if len(es) >= MAX_BACKUPS:
                break
            if any(e.get("hash") == content_key(c["nzb"]) for e in es):
                continue
            es.append(new_entry(archive(row, c["nzb"], c["title"]), c["nzb"],
                                {"title": c["title"], "resolution": c["resolution"],
                                 "source_resolution": source_resolution(row)}, seen=now))
            added += 1
        if added:
            sync(db, row, save(db, row, es, s=s), s)
            s.log_event(db, rid, "backup_added", {"count": added, "list": len(es)})
        if sc.get("unsure"):  # a provider or indexer did not answer: more rows would not fare better
            s.kv_del(db, NEXT + rid)
            break
    return done
