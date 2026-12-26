"""Bulk restore drill: bring every offloaded file back as a full local file, or prove that
the offloaded ones can still be read from the provider.

    python -m offload.runner bulk-restore [--apply] [--kind movie|episode] [--id ID]...
        [--limit N] [--max-files N] [--max-bytes N] [--fresh]
    python -m offload.runner bulk-restore --verify-only [--sample N] [--chunks K]
        [--stat-ids M] [--seed S] [--max-bytes N] [--kind ...] [--id ID]...

Restore mode (dry run unless --apply, which also needs TIERING_APPLY=1). Each selected row
(state offloaded, or promoting: a promote a crash cut short) goes through the ordinary
`ops.promote`: the middle is filled chunk by chunk against the chunk list, the whole file is
hashed against the row's sha256 before anything is swapped, and the swap is the promote's own
(L is never missing or dangling). Then:

* the file at L is hashed again and must equal the row's sha256 (a mismatch is a failure; the
  file is left as it is, nothing is deleted);
* the arr item and the Plex folder are rescanned (`notify`: never while tierfs is down).

Safety: the runner's lock is taken first (a running runner would offload the files again);
the per-id lock is the promote's (a busy row is deferred); a row a live switch holds is
skipped. Every row needs one slot of the whole-file read counter (TIERING_MAX_BG_READS) and
fits the byte budget (--max-bytes, default 100 GiB per call, the bytes still to fetch), so a
bulk run cannot pull the whole library from Usenet in one go; what does not fit is deferred
to the next call. Progress is kept in the state DB (kv `bulk_restore`), so a call after a
crash goes on where the last one stopped: a promoting row resumes at its recorded step, and a
row that was promoted but not yet rescanned is rescanned first.

Verify-only mode reads nothing into the library and writes nothing: for a sample of offloaded
rows it STATs a sample of the row's articles on the provider and reads a few chunks of the
middle from the remote, each checked against the chunk list.

Stopping the runner: --apply needs the runner's lock, so the runner must be stopped, but tierfs
must stay up (the rescans and the rows still offloaded need it). With the supervisor, create its
pause file (SUPERVISE_PAUSE_FILE, default <state dir>/runner.paused): the runner stops, tierfs
stays, and deleting the file starts the runner again. While the runner is stopped nothing fills
a title a player is waiting on: a player of a still-offloaded title waits up to TIERFS_WAIT_S
(900 s) and then gets an I/O error, and a seek inside the row the drill is filling waits for the
drill's sequential fill (the drill passes no `want`). Run it when nobody is watching, or in
small --limit batches.

With the front end dead: TIERING_RESTORE_DIRECT=1 makes restore mode read the articles itself
(usenet_read.DirectReader, NNTP_PRIMARY_* and NNTP_SECONDARY_*). It answers only for a plain post
or a stored RAR set; any other upload is refused before its promote starts. The checks are the
promote's own, so the chunk list and the sha256 still stand before anything is swapped.

Output is counts and opaque row ids only: no titles, no paths. A failure reason has every
path-like token replaced.
"""
from __future__ import annotations

import logging
import os
import random
import re
import signal
import sys
import threading
import time

log = logging.getLogger(__name__)

KV = "bulk_restore"
DEFAULT_MAX_BYTES = 100 * 1024 ** 3  # restore: bytes still to fetch per call
DEFAULT_VERIFY_BYTES = 1024 ** 3  # verify-only: bytes read per call
TRANSIENT_STOP = 3  # this many unfinished promotes in a row: the remote is down, stop
MAX_ERRORS = 3  # a row whose promote raised this many times is left alone
DEFAULT_MIN_FREE_GB = 20  # the drill leaves at least this much free on a library disk
FAIL_KEEP = 200  # failed ids kept in the progress record
# events a promote logs when the remote (or its reader) is what stalled it, and when the local
# disk did; any other unfinished result is a refusal about the row itself
READER_STALL = frozenset({"promote_short_read", "promote_read_error", "promote_repair_wait"})
LOCAL_STALL = frozenset({"promote_disk_full", "promote_write_error"})
# stalls that only happen after (some of) the middle was asked for
READ_ATTEMPT = frozenset({"promote_short_read", "promote_read_error", "promote_write_error"})
NO_SPACE_PREFIX = "not enough free space"  # promote's own check before the fill
DIRECT_ENV = "TIERING_RESTORE_DIRECT"  # "1": restore reads the providers itself (usenet_read), not the front end

_PATHISH = re.compile(r"\S*[/\\]")


def clean(reason, limit=120) -> str:
    """A reason for a report. A path can hold spaces (a title), so nothing from the first
    path-like token on is kept; a marker stands in for it."""
    s = str(reason or "")
    m = _PATHISH.search(s)
    if m:
        s = s[:m.start()] + "<path>"
    return s[:limit]


class Opts:
    def __init__(self, apply=False, verify_only=False, kind=None, ids=(), limit=None,
                 max_files=None, max_bytes=None, fresh=False, sample=20, chunks=2, stat_ids=50,
                 seed=None, min_free=0):
        self.min_free = min_free
        self.apply, self.verify_only, self.kind = apply, verify_only, kind
        self.ids, self.limit, self.max_files = frozenset(ids), limit, max_files
        self.max_bytes = max_bytes
        self.fresh, self.sample, self.chunks, self.stat_ids, self.seed = \
            fresh, sample, chunks, stat_ids, seed


def need_bytes(row) -> int:
    """Bytes a promote still has to fetch for the row: its middle."""
    return max(0, int(row.get("size") or 0) - int(row.get("head_len") or 0)
               - int(row.get("tail_len") or 0))


def select(db, st, opts: Opts, limit=True, skip=()) -> list:
    """The rows to restore: promoting first (finish what was started), then offloaded, oldest
    first. A failed row is never picked: it needs a look, not a retry. `skip`: ids left out
    (stuck rows) before --limit is applied, so they do not use up the limit."""
    rows = [r for r in st.list_files(db)
            if r["state"] in ("promoting", "offloaded") and r["id"] not in skip]
    if opts.kind:
        rows = [r for r in rows if r.get("kind") == opts.kind]
    if opts.ids:
        rows = [r for r in rows if r["id"] in opts.ids]
    rows.sort(key=lambda r: r["state"] != "promoting")  # stable: created order kept
    return rows[:opts.limit] if (limit and opts.limit) else rows


def _load(db, st, fresh) -> dict:
    p = st.kv_get(db, KV) or {}
    if fresh or p.get("finished") or not p:
        p = {"started_ts": time.time(), "done": 0, "bytes": 0, "failed": {}, "rescan_due": [],
             "rescan_failed": 0, "finished": False}
    p.setdefault("rescan_due", [])
    p.setdefault("errors", {})
    p.setdefault("failed", {})
    return p


def _save(db, st, p) -> None:
    p["updated_ts"] = time.time()
    st.kv_set(db, KV, p)


def remaining(db, st, opts: Opts) -> dict:
    """Rows (within --kind/--id) that are not a whole local file yet, by state."""
    out: dict = {}
    for r in st.list_files(db):
        if r["state"] == "whole":
            continue
        if opts.kind and r.get("kind") != opts.kind:
            continue
        if opts.ids and r["id"] not in opts.ids:
            continue
        out[r["state"]] = out.get(r["state"], 0) + 1
    return out


def _fmt_remaining(rem) -> str:
    return ", ".join(f"{n} {k}" for k, n in sorted(rem.items())) or "none"


def restore(db, st, opts: Opts, *, promote, resolve, hash_file, notify, counter=None,
            grab_running=None, stop=None, out=None, healthy=None, free=None,
            precheck=None) -> dict:
    """Run the drill over `db`. `promote(db, row) -> ops.Result`, `resolve(row) -> disk path or
    ""`, `hash_file(path) -> sha256`, `notify(row, share_path) -> dict`, `counter` a
    bgreads.ReadCounter (None: no counter), `grab_running(db, id) -> bool`, `stop` an Event,
    `healthy() -> bool` (tierfs answers; None: assumed), `free(row) -> bytes free on the row's
    disk or None`, `precheck(row) -> reason or ""` (what a promote of this row needs is
    readable; checked before a read slot is taken). Returns the summary dict; nothing is written in a dry run."""
    out = out or (lambda s: log.info("%s", s))
    stop = stop or threading.Event()
    budget = DEFAULT_MAX_BYTES if opts.max_bytes is None else opts.max_bytes
    floor = int(opts.min_free or 0)
    p = _load(db, st, opts.fresh)
    # error counts of rows that are whole (or gone) are dropped; a row counts as stuck only while
    # it is still promoting or offloaded inside the current filter
    for i in list(p["errors"]):
        r0 = st.get(db, i)
        if r0 is None or r0["state"] == "whole":
            del p["errors"][i]
    cand = {r["id"] for r in select(db, st, opts, limit=False)}
    stuck = {i for i, c in p["errors"].items() if c >= MAX_ERRORS and i in cand}
    rows = select(db, st, opts, skip=stuck)
    # (series, folder) -> rows of this call not processed yet: the one rescan of a series waits
    # for the last of them, so it runs after every swap it has to show
    pending: dict = {}
    for r in rows:
        k = _key(r)
        if k is not None:
            pending[k] = pending.get(k, 0) + 1
    total_need = sum(need_bytes(r) for r in rows)
    rem = remaining(db, st, opts)
    s = {"selected": len(rows), "bytes_to_fetch": total_need, "restored": 0, "failed": 0,
         "deferred": 0, "hash_bad": 0, "rescanned": 0, "rescan_failed": 0, "rescan_deferred": 0,
         "low_disk": 0, "stuck": len(stuck), "remaining": rem, "stopped": "",
         "dry_run": not opts.apply}
    slots = None
    if counter is not None:
        used = counter.used()
        slots = 0 if used is None else max(0, counter.limit - used)
        s.update(counter_used=used, counter_limit=counter.limit)
    if not opts.apply:
        fit = spent = 0
        for r in rows:
            n = need_bytes(r)
            if spent + n <= budget and (opts.max_files is None or fit < opts.max_files) \
                    and (slots is None or fit < slots):
                fit, spent = fit + 1, spent + n
        s.update(would_restore=fit, would_defer=len(rows) - fit)
        out(f"bulk-restore dry run: {len(rows)} rows ({total_need} bytes to fetch), "
            f"{fit} fit this call's budgets, {len(rows) - fit} would be deferred; "
            f"not whole yet: {_fmt_remaining(rem)}"
            + (f"; whole-file reads {s['counter_used']}/{s['counter_limit']} used"
               if counter is not None else ""))
        return s

    # a promote killed after it committed `whole` but before its hash check and rescan
    iv = p.get("inflight")
    if iv:
        row = st.get(db, iv)
        p["inflight"] = None
        if row is not None and row["state"] == "whole" and iv not in p["rescan_due"]:
            _finish(db, st, row, resolve, hash_file, notify, p, s, healthy, pending)
        _save(db, st, p)
    # a row promoted before a crash but not rescanned yet: rescan it first
    for id in list(p["rescan_due"]):
        row = st.get(db, id)
        if id not in p["rescan_due"]:
            continue  # a rescan of its series earlier in this loop covered it
        if row is None or row["state"] != "whole" or _rescan(db, st, row, notify, p, s, healthy):
            if id in p["rescan_due"]:
                p["rescan_due"].remove(id)
        _save(db, st, p)
    out(f"bulk-restore: {len(rows)} rows to restore ({total_need} bytes to fetch); "
        f"{p['done']} done in earlier calls")

    spent = files = transient = 0
    for i, row in enumerate(rows):
        k0 = _key(row)
        if k0 is not None:
            pending[k0] -= 1
        if stop.is_set():
            s["stopped"] = "stop signal"
            break
        id = row["id"]
        if opts.max_files is not None and files >= opts.max_files:
            s["deferred"] += len(rows) - i
            s["stopped"] = "file budget"
            break
        n = need_bytes(row)
        if spent + n > budget:
            s["deferred"] += 1  # a smaller row further on may still fit
            continue
        try:
            busy = grab_running is not None and grab_running(db, id)
        except Exception:  # noqa: BLE001  # an unreadable lock is a busy row, not a dead run
            busy = True
        if busy:
            s["deferred"] += 1
            continue
        if free is not None and floor:
            try:
                fr = free(row)
            except OSError:
                fr = None
            if fr is not None and fr - n < floor:
                s["deferred"] += 1  # the disk would end below the drill's floor
                s["low_disk"] += 1
                continue
        if precheck is not None and (row["state"] == "offloaded" or not row.get("step")):  # not filled yet
            try:
                why = precheck(row)
            except Exception as e:  # noqa: BLE001
                why = f"precheck raised {type(e).__name__}"
            if why:  # nothing can be fetched: no read slot, no bytes; the row is tried next call
                s["failed"] += 1
                _fail(db, st, id, p, clean(why))
                _save(db, st, p)
                continue
        if counter is not None and not counter.take():
            s["deferred"] += len(rows) - i
            s["stopped"] = "whole-file read counter full"
            break
        p["inflight"] = id
        _save(db, st, p)
        last = _last_seq(db, st, id)
        step0 = (st.get(db, id) or row).get("step") or 0
        try:
            res = promote(db, row)
        except Exception as e:  # noqa: BLE001  # one bad row never stops the drill
            p["inflight"] = None
            files, spent, transient = files + 1, spent + n, 0
            cur = st.get(db, id)
            if cur is not None and cur["state"] == "whole":
                # the promote committed, then raised: hash and rescan it like any other
                _finish(db, st, row, resolve, hash_file, notify, p, s, healthy, pending)
            else:
                p["errors"][id] = p["errors"].get(id, 0) + 1
                s["failed"] += 1
                _fail(db, st, id, p, f"promote raised {type(e).__name__}")
            _save(db, st, p)
            continue
        evs = list(st.events(db, id, after_seq=last))
        kinds = {e["kind"] for e in evs}
        step1 = (st.get(db, id) or row).get("step") or 0
        # bytes were asked for: the fill went on (the step moved), or a read or a write of the
        # middle failed; promote's pre-fill space check, a busy row and a refusal fetched nothing
        fetched = (res.state in ("whole", "failed") or step1 > step0 or bool(kinds & READ_ATTEMPT)
                   or any(e["kind"] == "promote_disk_full"
                          and not str(e.get("detail", {}).get("reason", "")).startswith(NO_SPACE_PREFIX)
                          for e in evs))
        if fetched:
            spent += n
        elif counter is not None:
            give = getattr(counter, "give_back", None)  # nothing was read: the slot is not used
            if give is not None:
                give()
        if res.state == "whole" and res.ok:
            files, transient = files + 1, 0
            p["errors"].pop(id, None)
            _finish(db, st, row, resolve, hash_file, notify, p, s, healthy, pending)
        elif res.state not in ("promoting", None):  # failed, or a refusal that no retry changes
            files, transient = files + 1, 0
            s["failed"] += 1
            _fail(db, st, id, p, clean(res.reason))
        else:  # busy, or a promote that did not finish: the row stays resumable
            s["deferred"] += 1
            if not kinds & READER_STALL:
                # never after a reader stall: ops counts consecutive read errors and short
                # reads per row, and an event of ours between two would reset that count
                st.log_event(db, id, "bulk_restore_deferred", {"why": clean(res.reason)})
            if res.state is None or kinds & LOCAL_STALL:
                pass  # busy or the local disk: neither the remote's fault nor the row's
            elif kinds & READER_STALL:
                transient += 1  # the remote cannot be read: enough of these end the call
                if transient >= TRANSIENT_STOP:
                    p["inflight"] = None
                    s["deferred"] += len(rows) - i - 1
                    s["stopped"] = f"{TRANSIENT_STOP} unfinished promotes in a row"
                    break
            else:  # a refusal about this row (stub missing, manifest unreadable, ...)
                p["errors"][id] = p["errors"].get(id, 0) + 1
        p["inflight"] = None
        _save(db, st, p)
        out(f"bulk-restore: {i + 1}/{len(rows)}: {s['restored']} restored, {s['failed']} failed, "
            f"{s['deferred']} deferred, {spent} bytes fetched")
    held = pending.get(None, set())
    pending.clear()
    for id in list(p["rescan_due"]):  # rescans held back for a series whose last row did not come
        if id not in held or id not in p["rescan_due"]:
            continue
        row = st.get(db, id)
        if row is None or row["state"] != "whole" or _rescan(db, st, row, notify, p, s, healthy,
                                                              pending):
            if id in p["rescan_due"]:
                p["rescan_due"].remove(id)
        _save(db, st, p)
    s["remaining"] = rem = remaining(db, st, opts)
    p["finished"] = (not s["stopped"] and not s["deferred"] and not s["failed"]
                     and not p["rescan_due"] and not s["stuck"])
    _save(db, st, p)
    s["done_total"] = p["done"]
    out(f"bulk-restore: done: {s['restored']} restored, {s['failed']} failed, "
        f"{s['deferred']} deferred, {s['hash_bad']} hash mismatches, {s['rescanned']} rescanned, "
        f"{len(p['rescan_due'])} rescans waiting"
        + (f", stopped: {s['stopped']}" if s["stopped"] else "")
        + f"; not whole yet: {_fmt_remaining(rem)}"
        + (f"; {s['stuck']} rows skipped after repeated errors" if s["stuck"] else ""))
    for id, why in list(p["failed"].items())[:20]:
        out(f"bulk-restore: failed {id}: {why}")
    return s


def _last_seq(db, st, id) -> int:
    ev = st.events(db, id)
    return ev[-1]["seq"] if ev else 0


def _finish(db, st, row, resolve, hash_file, notify, p, s, healthy=None, pending=None) -> None:
    id = row["id"]
    cur = st.get(db, id) or row
    lib = resolve(cur)
    got = ""
    try:
        if not lib or os.path.islink(lib) or not os.path.isfile(lib):
            got = "not a regular file"
        elif cur.get("size") and os.path.getsize(lib) != int(cur["size"]):
            got = "size differs"
        else:
            ls = os.stat(lib)
            try:
                same = hash_file(lib) == cur.get("sha256")
            finally:
                try:  # our own read must not look like a viewer's (the runner's atime idle clock);
                    # in ns: the row's mtime_ns must stay exact, and only for the inode hashed
                    if os.stat(lib).st_ino == ls.st_ino:
                        os.utime(lib, ns=(ls.st_mtime_ns, ls.st_mtime_ns))
                except OSError:
                    pass
            if not same:
                got = "sha256 differs"
    except OSError as e:
        got = f"unreadable ({type(e).__name__})"
    p["inflight"] = None
    if got:  # the promote's own check passed, yet L does not match: report it, touch nothing
        s["hash_bad"] += 1
        s["failed"] += 1
        st.log_event(db, id, "bulk_restore_hash_bad", {"why": got})
        _fail(db, st, id, p, f"after promote: {got}")
        return
    s["restored"] += 1
    p["done"] += 1
    p["bytes"] += need_bytes(row)
    p["failed"].pop(id, None)
    st.log_event(db, id, "bulk_restore_done", {})
    p["rescan_due"].append(id)
    _save(db, st, p)  # promoted and verified: only the rescan is left, and a crash keeps it
    if _rescan(db, st, cur, notify, p, s, healthy, pending) and id in p["rescan_due"]:
        p["rescan_due"].remove(id)


def _key(row):
    """(series, folder) of an episode row, else None: one rescan covers all of them."""
    if row.get("kind") == "episode" and row.get("tvdb_id") not in (None, ""):
        return (str(row["tvdb_id"]), os.path.dirname(row["lib_path"]))
    return None


def _rescan(db, st, row, notify, p, s, healthy=None, pending=None) -> bool:
    """Rescan the arr item and the Plex folder. False: not done yet (tierfs is down, the
    Plex scan was deferred, or more episodes of the series follow in this call), the id stays
    due. Never while tierfs is down: the arrs would see the dangling links of the rows not
    restored yet. One rescan per (series, folder) is sent, after the last episode of it in the
    call; it covers every episode of it that is due (all of them are swapped by then)."""
    key = _key(row)
    if key is not None and pending is not None and pending.get(key, 0) > 0:
        pending.setdefault(None, set()).add(row["id"])  # held for the last episode of the series
        return False
    try:
        up = True if healthy is None else bool(healthy())
    except Exception:  # noqa: BLE001
        up = False
    if not up:
        s["rescan_deferred"] += 1
        return False
    try:
        r = notify(row, row["lib_path"]) or {}
    except Exception as e:  # noqa: BLE001  # a rescan never undoes a verified restore
        r = {"arr": f"failed: {type(e).__name__}"}
    if str(r.get("plex", "")).startswith("deferred"):
        s["rescan_deferred"] += 1  # that scan sits in a map that dies with this process
        return False
    arr = str(r.get("arr", ""))
    arr_bad = arr.startswith(("failed", "skipped"))
    plex_bad = str(r.get("plex", "")).startswith("failed")
    covered = [row["id"]]
    if key is not None:  # the other due episodes of this series and folder
        for oid in p["rescan_due"]:
            o = st.get(db, oid)
            if oid != row["id"] and o is not None and o["state"] == "whole" and _key(o) == key:
                covered.append(oid)
    if arr_bad or plex_bad:
        s["rescan_failed"] += len(covered)
        p["rescan_failed"] = p.get("rescan_failed", 0) + len(covered)
        for oid in covered:
            st.log_event(db, oid, "bulk_restore_rescan_incomplete",
                         {"arr": arr.split(":")[0] if arr_bad else "ok",
                          "plex": "failed" if plex_bad else "ok"})
    else:
        s["rescanned"] += len(covered)
    for oid in covered[1:]:
        if oid in p["rescan_due"]:
            p["rescan_due"].remove(oid)
    return True


def _fail(db, st, id, p, why) -> None:
    p["failed"][id] = why
    while len(p["failed"]) > FAIL_KEEP:
        p["failed"].pop(next(iter(p["failed"])))
    st.log_event(db, id, "bulk_restore_failed", {"why": why})


# --------------------------------------------------------------------------
# verify-only


def verify(db, st, opts: Opts, *, stat_sample, read_chunk, out=None) -> dict:
    """STAT plus sample reads on a sample of offloaded rows. `stat_sample(row, n, rng) ->
    "ok" | "missing" | "unchecked"` STATs n of the row's articles; `read_chunk(row, offset) ->
    bool` reads the chunk of the middle holding `offset` and checks it against the chunk list.
    Reads nothing into the library and writes nothing."""
    out = out or (lambda s: log.info("%s", s))
    rng = random.Random(opts.seed)
    pool = [r for r in select(db, st, opts, limit=False) if r["state"] == "offloaded"]
    if opts.limit:
        pool = pool[:opts.limit]
    picked = rng.sample(pool, min(len(pool), opts.sample))
    budget = DEFAULT_VERIFY_BYTES if opts.max_bytes is None else opts.max_bytes
    chunk = 4 * 1024 ** 2
    s = {"offloaded": len(pool), "sampled": 0, "ok": 0, "stat_missing": 0, "read_bad": 0,
         "unchecked": 0, "skipped_budget": 0, "failed": []}
    spent = 0
    for row in picked:
        lo, hi = int(row.get("head_len") or 0), int(row["size"]) - int(row.get("tail_len") or 0)
        k = opts.chunks if hi > lo else 0
        if spent + k * chunk > budget:
            s["skipped_budget"] += 1
            continue
        s["sampled"] += 1
        bad = ""
        try:
            stat = stat_sample(row, opts.stat_ids, rng)
        except Exception as e:  # noqa: BLE001
            stat = "unchecked"
            log.warning("verify: STAT could not run (%s)", type(e).__name__)
        if stat == "missing":
            bad = "stat_missing"
        for _ in range(k):
            spent += chunk
            try:
                ok = read_chunk(row, rng.randrange(lo, hi))
            except Exception:  # noqa: BLE001
                ok = False
            if not ok:
                bad = bad or "read_bad"
        if bad:
            s[bad] += 1
            s["failed"].append(row["id"])
        elif stat == "unchecked":
            s["unchecked"] += 1  # the provider could not be asked: neither proof nor a fault
        else:
            s["ok"] += 1
    out(f"bulk-restore verify: {s['sampled']} of {s['offloaded']} offloaded rows sampled: "
        f"{s['ok']} ok, {s['stat_missing']} with missing articles, {s['read_bad']} with a bad "
        f"read, {s['unchecked']} not checkable, {s['skipped_budget']} left out by the byte budget")
    for id in s["failed"][:20]:
        out(f"bulk-restore verify: failed {id}")
    return s


def sample_ids(raw_ids, n, rng) -> list:
    """Reservoir sample of n ids from an iterator."""
    keep: list = []
    for i, m in enumerate(raw_ids):
        if len(keep) < n:
            keep.append(m)
        else:
            j = rng.randrange(i + 1)
            if j < n:
                keep[j] = m
    return keep


# --------------------------------------------------------------------------
# command line


def parse(args) -> Opts | str:
    """Opts, or a usage error."""
    o = Opts(min_free=DEFAULT_MIN_FREE_GB * 1024 ** 3)
    it = iter(args)
    ints = {"--limit": "limit", "--max-files": "max_files", "--max-bytes": "max_bytes",
            "--sample": "sample", "--chunks": "chunks", "--stat-ids": "stat_ids", "--seed": "seed", "--min-free-gb": "min_free_gb"}
    for a in it:
        if a == "--apply":
            o.apply = True
        elif a == "--verify-only":
            o.verify_only = True
        elif a == "--fresh":
            o.fresh = True
        elif a in ("--kind", "--id") or a in ints:
            v = next(it, None)
            if v is None or v.startswith("--"):
                return f"{a} needs a value"
            if a == "--kind":
                if v not in ("movie", "episode"):
                    return "--kind is movie or episode"
                o.kind = v
            elif a == "--id":
                o.ids = o.ids | {v}
            else:
                try:
                    n = int(v)
                except ValueError:
                    return f"{a} needs a number"
                if n < 0:
                    return f"{a} must not be negative"
                if a == "--min-free-gb":
                    o.min_free = n * 1024 ** 3
                else:
                    setattr(o, ints[a], n)
        else:
            return f"unknown argument {a}"
    if o.apply and o.verify_only:
        return "--verify-only reads only; it takes no --apply"
    return o


def main(args, env=None, deps=None) -> int:
    """`bulk-restore ...`. `deps` (tests): dict with `st`, `promote`, `resolve`, `hash_file`,
    `notify`, `counter`, `grab_running`, `stat_sample`, `read_chunk`."""
    from . import runner
    e = os.environ if env is None else env
    opts = parse([a for a in args if a != "bulk-restore"])
    if isinstance(opts, str):
        log.error("bulk-restore: %s", opts)
        return 2
    try:  # the apply switch is this command's own flag (checked above): the runner's APPLY-only
        # settings (gate map, stub roots) are not needed for a promote
        cfg = runner.Config.from_env({**e, "TIERING_APPLY": "0"})
    except ValueError as ex:
        log.error("config: %s", ex)
        return 2
    d = deps or {}
    if opts.apply and e.get("TIERING_APPLY") != "1":
        log.error("bulk-restore: --apply needs TIERING_APPLY=1")
        return 2
    if not d:
        if opts.apply and not cfg.manifests:
            log.error("bulk-restore: --apply needs TIERFS_MANIFESTS")
            return 2
        if (opts.apply and e.get(DIRECT_ENV) != "1" or opts.verify_only) and not e.get("TIERFS_REMOTE_BASE"):
            log.error("bulk-restore: TIERFS_REMOTE_BASE is not set")
            return 2
        if opts.apply and e.get(DIRECT_ENV) == "1" and not _providers(e):  # else every row is refused, one by one
            log.error("bulk-restore: %s=1 needs a provider (NNTP_PRIMARY_*)", DIRECT_ENV)
            return 2
        if not os.path.exists(cfg.db):  # nothing to look at; never create a database here
            log.error("bulk-restore: no state database")
            return 2
    lock = None
    if opts.apply:  # a running runner would offload the files again, and fight for the rows
        lock = runner.acquire_lock(cfg.db)
        if lock is None:
            log.error("bulk-restore: the runner holds the lock for this database; stop it first "
                      "without taking tierfs down: create the supervisor's pause file "
                      "(SUPERVISE_PAUSE_FILE, default <state dir>/runner.paused), wait for the "
                      "runner to exit, run the drill, then delete the file. Players of titles "
                      "that are still offloaded wait while no runner fills them (see the module "
                      "notes)")
            return 1
    try:
        if d:
            st = d["st"]
        else:
            from . import state as st
        db = st.open_db(cfg.db)
        try:
            if opts.verify_only:
                wire = d or _wire_verify(cfg, e)
                s = verify(db, st, opts, stat_sample=wire["stat_sample"],
                           read_chunk=wire["read_chunk"])
                return 1 if (s["stat_missing"] or s["read_bad"]) else 0
            if opts.apply:
                wire = d or _wire_restore(cfg, e)
            else:  # a dry run needs no clients, only the read counter
                wire = d or _wire_plan(cfg)
            stop = threading.Event()
            if threading.current_thread() is threading.main_thread():
                def on_signal(num, _frame):
                    stop.set()
                    if num == signal.SIGINT:  # a second Ctrl-C ends it at once
                        signal.signal(signal.SIGINT, signal.SIG_DFL)
                for sig in (signal.SIGTERM, signal.SIGINT):
                    signal.signal(sig, on_signal)
            s = restore(db, st, opts, promote=wire.get("promote"), resolve=wire.get("resolve"),
                        hash_file=wire.get("hash_file"), notify=wire.get("notify"),
                        counter=wire.get("counter"), grab_running=wire.get("grab_running"),
                        precheck=wire.get("precheck"), stop=stop, healthy=wire.get("healthy"), free=wire.get("free"))
            return 1 if (s["failed"] or s["hash_bad"]) else 0
        finally:
            db.close()
    finally:
        if lock is not None:
            lock.close()


def _wire_plan(cfg) -> dict:
    from . import bgreads
    return {"counter": bgreads.ReadCounter(cfg.db, cfg.max_bg_reads)}


def _providers(e) -> list:
    from . import nntp_stat
    return [pc for pc in (nntp_stat.ProviderCfg.from_env(n, e) for n in ("primary", "secondary")) if pc]


def _wire_restore(cfg, e) -> dict:
    import shutil
    from . import altmount, bgreads, ops, usenet_read
    from . import notify as notify_mod
    direct = e.get(DIRECT_ENV) == "1"
    reader = None if direct else altmount.WebDavReader()
    cfgs = _providers(e)
    made = {}  # row id -> its direct reader, from the precheck to the end of its promote

    def reader_for(row):
        if not direct:
            return reader
        if row["id"] not in made:
            made[row["id"]] = usenet_read.DirectReader(
                {row.get("remote_path"): row.get("nzb_path"),
                 row.get("twin_remote_path"): row.get("twin_nzb_path")},
                int(row.get("size") or 0), ops._read_restore_nzb, cfgs)
        return made[row["id"]]

    def drop(row):
        r = made.pop(row["id"], None)
        if r is not None:
            r.close()

    def promote(db, row):
        try:
            return ops.promote(db, row["id"], reader_for(row), apply=True, manifest_dir=cfg.manifests,
                               path_map=cfg.path_map)
        finally:
            drop(row)

    def resolve(row):
        lib, _ = ops._resolve_lib(row["lib_path"], cfg.path_map)
        return lib

    def free(row):
        return shutil.disk_usage(os.path.dirname(resolve(row))).free

    def precheck(row):
        """What a promote of an offloaded row reads must be there before a slot is spent."""
        if ops.torrent_row(row):
            return "the only exact copy is a torrent; the promote starts it, not a restore by hand"
        if not cfg.manifests or not os.path.isdir(cfg.manifests):
            return "manifest directory is not readable"
        for f in (ops.manifest_path(cfg.manifests, row["id"]),
                  ops.chunks_path(cfg.manifests, row["id"])):
            if not os.access(f, os.R_OK):
                return "manifest or chunk list is not readable"
        if direct:  # a packed upload is refused here: a promote would count read errors against the row
            try:
                reader_for(row).read_range(row["remote_path"], row["head_len"], 1)
            except (usenet_read.ProviderDown, usenet_read.NoConnection):
                pass  # an outage or a busy provider says nothing about the upload, and the promote waits it out
            except usenet_read.CannotTell as ex:
                drop(row)
                return f"the direct reader cannot read this upload: {ex}"
        return ""

    return {"promote": promote, "resolve": resolve, "hash_file": ops._sha256_file,
            "precheck": precheck,
            "notify": notify_mod.notify_from_env(e),
            "counter": bgreads.ReadCounter(cfg.db, cfg.max_bg_reads),
            "grab_running": ops.grab_running, "free": free,
            "healthy": lambda: notify_mod.tierfs_healthy(e)}


def _wire_verify(cfg, e) -> dict:
    from . import altmount, nntp_stat, ops
    from . import wiring
    reader = altmount.WebDavReader()
    c = wiring.clients(e)
    checkers = [x for x in (c.stat_primary, getattr(c, "stat_secondary", None)) if x is not None]

    def stat_sample(row, n, rng):
        path = row.get("nzb_path")
        if not path or not os.path.exists(path):
            return "unchecked"
        ids = sample_ids(nntp_stat.iter_nzb_ids(path), n, rng)
        if not ids:
            return "missing"
        try:
            for ck in checkers:
                r = ck.check_ids(ids)
                if r["missing"]:
                    return "missing"
        except nntp_stat.NntpUnavailable:
            return "unchecked"
        return "ok"

    def read_chunk(row, offset):
        return ops.recheck_chunk(row, reader, offset, cfg.manifests, pauses=(0.0,))

    return {"stat_sample": stat_sample, "read_chunk": read_chunk}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    sys.exit(main(sys.argv[1:]))
