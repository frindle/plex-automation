"""Nightly safety check for offloaded files, and its report.

There are no backups, so this is the safety net. A night checks its share of the offloaded rows
(ROTATION_DAYS, below), and for each of them:

- runs a 100% STAT of the row's NZB on both providers (the primary alone with
  TIERING_SINGLE_PROVIDER);
- re-checks the restore path;
- reads one random chunk of the middle back and compares it with the chunk list;
- flags the row for promotion at once if a segment is missing, a chunk is wrong or there is no
  restore path.

Spread. The rows are taken oldest ``last_check_ts`` first (never checked first), ceil(rows / 30) a
night, so every file and its backups get one full STAT a month. A share that is done is a finished
run; ``unreached`` is only what the time budget (or a stop) cut off from the share. Nights missed
leave rows older than the rotation: the share grows to cover them, at most CATCH_UP times, so the
backlog goes in a few nights and never all at once. A run with ``only`` is not limited.

Writes. Each result is written to the row as soon as it is known, through
``state.update_if(db, id, "offloaded", ...)`` and nothing else. If the runner
moved the row on (or it was deleted) the write returns False, the row is left
alone and the loop goes on. ``set_state`` is never called, and no row read at the
start is ever written back whole.

Unknown is not bad. A provider that cannot be asked (login refused, quota, link
down) never flags a row; it is "could not be checked", and the provider is not
asked again in that run, so a bad password cannot cause mass promotion or an
account lock. An indexer that fails or answers only in part makes the restore
check "unchecked", never "no restore path", and unchecked never promotes.
``last_check_ts`` is set on every checked row; ``last_stat_ok_ts`` only when both
providers found every segment. An alert is raised for a row whose
``last_stat_ok_ts`` is older than STALE_DAYS (the rotation and a month of slack).

Restore-path cost. Searches and NZB grabs are the indexers' quota (the client keeps
rolling 24-hour budgets, so the caller resets nothing). A row keeps the NZB of its
verified restore candidate in ``nzb_path2`` (qualify fills it). While that NZB is a
different upload from ``nzb_path`` (checked locally, by message-id) and its segments
are all present on both providers the restore path is OK and nothing is asked of an
indexer. When ``nzb_path2`` is missing, is the same upload as ``nzb_path``, or has lost
articles, the check searches and verifies candidates by grab and message-id (a
candidate that shares message-ids with ``nzb_path``, or with a dead ``nzb_path2``, is
never counted, whatever its name), STATs the candidate on every provider before it
counts, and stores it in ``nzb_path2``. If nothing new and live is found the loss is
flagged (an alert and a promote), ``nzb_path2`` is cleared, and the row is never
reported OK. The row's twin (``twin_nzb_path``, the same bytes on a second upload that a
promote reads when the first copy fails) is STATed the same way and dropped, with a
``twin_lost`` event, once an article of it is gone. A spent budget, a dropped indexer,
a failed grab or a provider that cannot be asked makes the row "unchecked", never "no
restore path".

Read-back. One random chunk (4 MiB, the chunk list's size) of the middle is read through WebDAV and
checked against the chunk list with ``ops.recheck_chunk_verdict``. A chunk that reads wrong is read again
after pauses (the remote can serve wrong bytes for a while); one that then reads right was a fluke. Wrong
every time is a loss: the row is flagged and handed on like a piece that is gone (``readback_wrong``),
at the end of the night, unless ``RB_TROUBLE_FILES`` files read wrong: that is trouble at a provider, one
alert and nothing flagged or swapped. A stop ends the pauses within a second.
Unknown (no answer) is no verdict; a row with no chunk list yet is skipped and counted.

``run_weekly`` returns the rows flagged for promotion. It promotes nothing; the
optional ``on_promote(entry)`` is called per row the moment it is flagged.
"""
from __future__ import annotations

import collections
import json
import logging
import math
import os
import random
import time
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone

from .newznab import NewznabError, archive_nzb, nzb_segment_ids, read_archived
from .nntp_stat import NntpUnavailable
from . import backups, lostlog, ops
from .qualify import (_SOFT, HASH_FAULT_PAUSES, Fit, _enough_for, _search, content_key, find_twin, identity, present,
                      release_name_of, score_with_packs, spot_ok, stat_nzb_bytes, stat_status, whole_copy)
from .state import twin_fields, twins_raw as twins_of  # the stored columns: a write back must not lose a path
from .substitute import BAD_KEY

log = logging.getLogger(__name__)

ROTATION_DAYS = 30  # every offloaded row is checked once in this many nights
TOPUP_IMPORT_S = 180.0  # the top-up waits this long for one import, not ImportClient's half hour: another night will do
CATCH_UP = 3  # after missed nights a night checks at most this many shares
# this many files that read back wrong bytes in one night are the provider's fault, not the files'
# (one or two is a damaged upload; WORN_STOP_ROWS in the runner draws the same line for lost pieces)
RB_TROUBLE_FILES = 3
RB_AGAIN_KEY = "readback_again:"  # kv prefix: the offset of a row's chunk that read wrong and is not decided yet
GONE_ASK_MAX = 100  # missing articles of a file asked for once more before it counts as lost
UNANSWERED_KEY = "check_unanswered:"  # kv prefix: nights in a row a provider answered for others, not for this file
UNANSWERED_NIGHTS = 3  # after so many the row waits for its next turn like the others
BACKUP_DAYS = 45  # a backup seen whole since then is not asked for again: every second turn of its row, so every 60 days
STALE_DAYS = 45  # no complete STAT check this long (the rotation plus slack) raises an alert


def _title(row: dict) -> str:
    return (row.get("title") or os.path.basename(str(row.get("lib_path") or ""))
            or str(row.get("id")))


def _human(n: int) -> str:
    x = float(n)
    for u in ("B", "KiB", "MiB", "GiB", "TiB"):
        if x < 1024 or u == "TiB":
            return f"{x:.1f} {u}" if u != "B" else f"{int(x)} B"
        x /= 1024
    return f"{n} B"


def _share(rows: list[dict], now: float) -> int:
    """How many of the rows (oldest check first) tonight takes: ceil(rows / ROTATION_DAYS), more
    when nights were missed (rows past the rotation, never checked ones too), at most CATCH_UP times."""
    n = math.ceil(len(rows) / ROTATION_DAYS)
    late = sum(1 for r in rows if (r.get("last_check_ts") or 0) < now - ROTATION_DAYS * 86400)
    return min(len(rows), max(n, min(late, CATCH_UP * n)))


def _stopped_in(seconds: float, stop) -> bool:
    """Wait `seconds` in steps of a second; True as soon as `stop()` is, so a runner stop does not
    wait out a read-back's pauses."""
    while seconds > 0 and not (stop is not None and stop()):
        ops._sleep(min(1.0, seconds))
        seconds -= 1.0
    return stop is not None and bool(stop())


def _archive_dir(row: dict, default: str | None) -> str:
    """Where this row's NZBs are archived: beside its own; a torrent-only row's backup may be dead (None), so `default`."""
    return os.path.dirname(row.get("nzb_path") or row.get("nzb_path2") or "") or default


def _pick_chunk(row: dict, manifest_dir, rng, at=None) -> tuple[int, int, int] | None:
    """(offset, bytes, chunks) of a random chunk of the middle (`at`: the one at this offset), None when
    the row has no chunk list."""
    try:
        with open(ops.manifest_path(manifest_dir, row["id"])) as f:
            cs = int(json.load(f).get("chunk_size") or 0)
        start, end = row["head_len"], row["size"] - row["tail_len"]
        if cs <= 0 or end <= start or not os.path.exists(ops.chunks_path(manifest_dir, row["id"])):
            return None
    except (OSError, ValueError, TypeError, KeyError):
        return None
    n = -(-(end - start) // cs)
    k = rng.randrange(n) if at is None else min(max(0, (at - start) // cs), n - 1)
    return start + k * cs, min(cs, end - start - k * cs), n


def run_weekly(db, *, stat_primary, stat_secondary, indexers, report_path: str,
               state=None, reader=None, manifest_dir=None, now: float | None = None,
               alert=None, on_promote=None, budget_s: float | None = None, clock=time.time,
               summary: dict | None = None, lost_hook=None, only=None, on_trouble=None,
               stop=None, is_test=None, rng=random, archive_dir: str | None = None,
               importer=None, uses_path=None) -> list[dict]:
    """The nightly check of tonight's share of the rows (see the module text). ``budget_s``: stop
    starting rows once this many seconds have passed (rows are taken oldest check first, so the
    rows of the share not reached go first the next night). ``summary`` (a dict) is filled with
    ``finished`` (the share is done, or the check ran out of time or was stopped: False), ``unreached``
    (ids of the share not reached), ``provider_trouble`` and ``lost`` (rows whose exact file cannot
    be rebuilt; a row with pieces gone names them in ``ids`` and says when it was decided in ``ts``). ``lost_hook(lost, info)`` is called once, before the report is written.
    ``reader`` and ``manifest_dir``: the read-back of one chunk per row; without either it is
    not done. ``only`` (a set of ids): check just these rows, as a play-screen open asks; no
    limit to a share, no read-back, no report. ``on_trouble(why)``: called as soon as the check finds
    something wrong (a row flagged, a provider that could not be asked, a wrong chunk), while it is
    still running. ``stop()`` true: the check ends like a spent budget, at the next row: the rows not
    reached go first next time, and nothing is recorded as failed. ``is_test(id)``: rows of a test, left
    out of the lost-pieces log's totals."""
    if state is None:
        from . import state as _state
        state = _state
    now = time.time() if now is None else now

    t0 = clock()
    rows = state.list_files(db, "offloaded") + state.list_files(db, "promoting")
    if only is not None:
        rows = [r for r in rows if r["id"] in only]
    rows.sort(key=lambda r: (r.get("last_check_ts") or 0, str(r["id"])))
    todo = rows if only is not None else rows[:_share(rows, now)]
    res: dict[str, dict] = {}
    trouble = False  # a provider could not be asked at some point
    lost_rows: list[dict] = []
    early: list[dict] = []  # lost rows a page open already handed on
    reached: list[dict] = []
    stopped = False
    dead: dict[str, str] = {}  # provider label -> kind, once it cannot be asked
    answered: set[str] = set()  # provider labels that answered for a file
    providers = present((("primary", stat_primary), ("secondary", stat_secondary)))
    promote: list[dict] = []
    alerts: list[str] = []
    rb = {"files": 0, "bytes": 0, "wrong": 0, "fluke": 0, "unknown": 0, "no_list": 0}
    rb_wrong: list[tuple] = []  # (r, offset, nbytes, twin status, STAT stamp) of each chunk that reads wrong every time
    do_rb = reader is not None and manifest_dir is not None and only is None

    def found(why: str) -> None:
        if on_trouble is not None:
            on_trouble(why)

    def raise_alert(row: dict, msg: str) -> None:
        text = f"{_title(row)}: {msg}"
        alerts.append(text)
        state.log_event(db, row["id"], "alert", {"msg": msg})
        if alert is not None:
            alert(text)

    def write(r: dict, **fields) -> bool:
        ok = state.update_if(db, r["row"]["id"], r["row"]["state"], **fields)
        if not ok:
            r["moved"] = True
        return ok

    def flag(r: dict, reason: str, detail: str = "", **extra) -> bool:
        """Mark the row for promotion now: persist the flag, log it, tell the caller."""
        if reason not in r["flags"]:
            r["flags"].append(reason)
        note = "promote flagged: " + ", ".join(r["flags"]) + (f"; {detail}" if detail else "")
        fields = {"last_check_ts": now, "restore_note": note, **extra}
        if not write(r, **fields):
            return False
        row = r["row"]
        state.log_event(db, row["id"], "weekly_flag", {"reasons": list(r["flags"])})
        found(reason)
        if r["entry"] is None:
            r["entry"] = {**row, "promote_reasons": r["flags"]}
            promote.append(r["entry"])
            if on_promote is not None:
                on_promote(r["entry"])
        return True

    def stat_restore(path: str) -> str:
        """STAT the stored restore NZB: ok, missing or unchecked."""
        return stat_status(path, providers, dead)

    def check_backup(rid, nzb, own, n2):
        """(status, ids) of one backup: ok, missing or unchecked as stat_restore says, or dead
        when it is no alternative at all (gone from the archive, empty, the same upload as ours,
        or a swap found it junk or another cut)."""
        if not os.path.exists(n2):
            return "dead", frozenset()
        try:
            ids2 = nzb_segment_ids(read_archived(n2))
        except Exception:  # noqa: BLE001
            ids2 = frozenset()
        if not ids2 or n2 == nzb or not ids2.isdisjoint(own) \
                or n2 in (state.kv_get(db, f"{BAD_KEY}:{rid}") or ()):
            return "dead", ids2
        return stat_restore(n2), ids2

    def confirm_gone(ids, small=False) -> set:
        """STAT the ids once more on every provider; those missing on all of them. A fully remote row is asked as it was (both
        providers, BODY of what one claims): the plain chain would trust the STAT that was just found wrong."""
        nonlocal trouble
        still = set(sorted(ids)[:GONE_ASK_MAX])
        for label, fn in providers:
            chk = getattr(fn, "check_ids", None)
            if chk is None or label in dead:
                return set()
            try:
                out = chk(sorted(still), both=True) if small else chk(sorted(still))
            except NntpUnavailable as e:
                if e.kind != "busy":  # busy: no slot free, cannot tell
                    trouble = True
                    found("a provider could not be asked")
                if e.kind in _SOFT:
                    dead[label] = e.kind
                return set()
            except Exception:  # noqa: BLE001
                return set()
            if out["total"] != len(still):
                return set()
            still &= set(out.get("missing_ids") or ())
            if not still:
                break
        return still

    for row in todo:
        if (budget_s is not None and clock() - t0 >= budget_s) or (stop is not None and stop()):
            stopped = True
            break
        reached.append(row)
        rid = row["id"]
        r = {"row": row, "flags": [], "unchecked": [], "failed": [], "lost": False,
             "stat_done": 0, "moved": False, "entry": None, "miss": {}, "refused": set()}
        res[rid] = r
        nzb = row.get("nzb_path")
        has_nzb = bool(nzb and os.path.exists(nzb))
        small = ops.is_small(manifest_dir, rid)  # fully remote: a flag would fetch all of it, so only a sure loss gets one
        tor = ops.torrent_row(row)  # its only exact copy is a torrent: no NZB to STAT, its backups are checked below
        if not has_nzb:
            if not tor:
                r["unchecked"].append("no_nzb")
        else:
            for label, fn in providers:
                if label in dead:
                    r["unchecked"].append(f"{label}_{dead[label]}")
                    r["no_answer"] = True
                    continue
                try:
                    out = fn(nzb, both=True) if small and hasattr(fn, "confirm") else fn(nzb)  # fully remote: every provider, every article
                except NntpUnavailable as e:
                    r["no_answer"] = True
                    if e.kind == "busy":  # no slot free: cannot tell, not a failed check and no streak
                        r["unchecked"].append(f"{label}_busy")
                        if e.cause:  # one of several providers is down: may last, so not first in line for good
                            r["refused"].add(label)
                        continue
                    trouble = True
                    found("a provider could not be asked")
                    if e.kind in _SOFT:
                        dead[label] = e.kind
                        r["unchecked"].append(f"{label}_{e.kind}")
                    else:
                        r["failed"].append(f"{label}_{e.kind}")
                        r["refused"].add(label)
                    continue
                except Exception as e:  # a bad NZB file must not stop the run
                    r["failed"].append(f"{label}_{type(e).__name__}")
                    continue
                if out["total"] == 0:
                    r["failed"].append(f"{label}_empty_nzb")
                    continue
                r["stat_done"] += 1
                answered.add(label)
                if small:  # too many articles only one provider claims: checked, but not a copy to keep the file by
                    if out.get("why"):
                        state.kv_set(db, f"unfit_full:{rid}", {"why": out["why"], "ts": now})
                        out = {**out, "missing": 0, "missing_ids": []}
                    else:
                        state.kv_del(db, f"unfit_full:{rid}")
                if out["missing"]:
                    r["miss"][label] = set(out.get("missing_ids") or ())
                if out["missing"] and not small and not flag(r, f"missing_segments_{label}"):
                    break  # the runner moved this row on
        if r["moved"]:
            continue

        # the STAT result, written as soon as both providers are done
        # a row a provider could not answer for stays at the front of the queue: it was not fully checked,
        # and its next turn is not a month away
        cand = set.intersection(*r["miss"].values()) if len(r["miss"]) == r["stat_done"] == len(providers) else set()
        upd: dict = {} if r.get("no_answer") or small and cand else {"last_check_ts": now}
        all_found = r["stat_done"] == len(providers) and not (
            cand if small else any(f.startswith("missing_segments") for f in r["flags"]))
        if all_found:
            upd["last_stat_ok_ts"] = now
        if upd and not write(r, **upd):
            continue

        # the twin (the same bytes on a second upload, read by a promote when the first
        # copy fails): STATed like the restore NZB, dropped once an article is gone
        tws = [(t, stat_restore(t[1]) if t[1] and os.path.exists(t[1]) else "missing") for t in twins_of(row)]
        live = [t for t, v in tws if v != "missing"]
        # a twin on the row's own path (one AltMount path serves one upload) is not a readable second copy: it neither
        # hides a loss nor counts as "ok"; its NZB stays on the row as a way back (and for the import it gets again)
        rtws = [(t, v) for t, v in tws if not (t[0] and t[0] == row.get("remote_path"))]
        rlive = [t for t, v in rtws if v != "missing"]
        twin_status = "missing" if rtws else "none"
        if rlive:
            twin_status = "ok" if any(v == "ok" for _, v in rtws) else "unchecked"
            if any(v == "unchecked" for _, v in rtws):
                trouble = True
                found("a provider could not be asked")
        if len(live) < len(tws):
            if not write(r, **twin_fields(live)):  # the second one moves up
                continue
            state.log_event(db, rid, "twin_lost", {})
            state.kv_del(db, backups.NEXT + str(rid))  # another is searched tonight, not a month after the last search
            r["twin_lost"] = True
        last_ok = row.get("last_stat_ok_ts")
        if not all_found and not tor and (last_ok is None or now - float(last_ok) > STALE_DAYS * 86400):
            raise_alert(row, f"no complete STAT check in over {STALE_DAYS} days")

        # lost: an article of nzb_path is gone on EVERY provider (a real "no such article")
        # and there is no live twin. Confirmed by STATing those ids once more.
        if cand:
            sure = confirm_gone(cand, small) if not rlive else set()
            if not sure and (small or only is not None):
                log.warning("%s: %d articles are on no provider, but no swap: %s", rid[:8], len(cand),
                            "its identical second upload has them" if rlive else "the second look did not confirm it")
            if small and twin_status == "ok":
                write(r, last_check_ts=now, last_stat_ok_ts=now)
            if sure:
                # the decision goes with the row (which pieces, when), so a swap can look at just these again;
                # no ids when only a part was asked for (confirm_gone): that part coming back proves nothing
                lost_rows.append({"id": rid, "title": _title(row), "articles": len(sure),
                                  "ids": sorted(sure) if len(cand) <= GONE_ASK_MAX else [], "ts": clock()})
                posted, where = lostlog.nzb_facts(nzb, sure)
                state.log_event(db, rid, "articles_gone", {
                    "articles": len(sure), "found": "page open" if only is not None else "nightly check",
                    "providers": [lb for lb, _ in providers], "posted": posted, "where": where})
                if only is not None and lost_hook is not None:
                    # a page open: the swap starts before the backups are STATed (that is another 15 s)
                    early.append(lost_rows[-1])
                    lost_hook([lost_rows[-1]], {"provider_trouble": trouble or bool(dead), "finished": True})
                if small and not any(backups._tier(e) < 2 for e in backups.load(db, row, state)):
                    flag(r, "missing_segments")  # no other copy to put in its place

        # restore path: every backup on the row's list is STATed (no grab); an indexer is asked
        # only when none is left. Short lists are topped up after the rows, in `backups.fill`.
        if has_nzb or tor:
            n2_dead = False
            try:
                prev = row.get("restore_score")
                extra: dict = {}
                own = nzb_segment_ids(read_archived(nzb)) if nzb else frozenset()
                exclude = own  # a dead one is excluded only from tonight's search: an upload that came back may be taken again
                keep, gone, ok_n, unch = [], [], 0, False
                was_dead = backups.dead(db, row, state)
                fresh = now - BACKUP_DAYS * 86400 if only is None and not tor and not any(
                    lr["id"] == rid for lr in lost_rows) else now  # a file that lost a piece needs to know tonight
                for e in backups.load(db, row, state):
                    if float(e.get("seen") or 0) > fresh and e.get("hash") and os.path.exists(e["nzb"]) or ok_n and backups.refused(e):
                        ok_n += 1
                        keep.append(e)
                        continue
                    status, ids2 = check_backup(rid, nzb, own, e["nzb"])
                    if status == "ok":
                        e["seen"] = now
                        ok_n += 1
                        if not e.get("hash"):  # an old row's nzb_path2 has none yet
                            e["hash"] = content_key(read_archived(e["nzb"]))
                    elif status == "unchecked":
                        unch = True
                    else:
                        gone.append(e["nzb"])  # dead or missing: never accepted again
                        exclude |= ids2
                        continue
                    keep.append(e)
                n2_dead = bool(gone)
                if tor:  # its backups are its only STAT: a night they could not be asked is no check, as for a Usenet row
                    if unch:
                        write(r, last_check_ts=row.get("last_check_ts"))
                        r["no_answer"] = True
                        if not dead:  # not a provider's own trouble: released below, as a Usenet row is
                            r["refused"].update(lb for lb, _ in providers)
                        last_ok = row.get("last_stat_ok_ts")
                        if last_ok is None or now - float(last_ok) > STALE_DAYS * 86400:
                            raise_alert(row, f"no complete STAT check in over {STALE_DAYS} days")
                    elif ok_n:
                        write(r, last_stat_ok_ts=now)
                if ok_n:
                    sc = {"count": max(1, int(prev or 0)), "unsure": False, "partial": False,
                          "note": "restore path OK: stored alternative, all segments present"}
                elif unch:
                    sc = {"count": 0, "unsure": True, "partial": False,
                          "note": "restore path unchecked (a provider could not be asked)"}
                else:
                    # no usable stored candidate: search, verify by grab, message-id and STAT
                    def verify(raw: bytes):
                        v = stat_nzb_bytes(raw, providers, _archive_dir(row, archive_dir), dead)
                        return True if v == "ok" else (False if v == "missing" else None)

                    sc = score_with_packs(row, indexers, exclude, stop_at=1, verify=verify)
                    cand = sc.get("candidate")
                    if cand:
                        keep = [backups.new_entry(
                            archive_nzb(cand["nzb"], _archive_dir(row, archive_dir), cand["title"]), cand["nzb"],
                            {"title": cand["title"], "resolution": cand["resolution"]}, seen=now)]
                if sc["count"] or not sc["unsure"]:  # an unchecked 0 changes nothing, as before
                    first = backups.merge(db, row, keep, gone, state, was_dead)
                    if first != row.get("nzb_path2"):
                        extra["nzb_path2"] = first
                note = sc["note"]
                if r["flags"]:
                    note = "promote flagged: " + ", ".join(r["flags"]) + "; " + note
                if sc["count"] == 0 and sc["unsure"]:
                    if n2_dead:  # known dead, replacement not found yet: keep it, say so
                        raise_alert(row, "restore NZB is dead and the search for a "
                                         "replacement was not complete")
                        state.log_event(db, rid, "restore_nzb_lost", {"unsure": True})
                    if not r["failed"]:  # a row that failed its STAT already says why
                        r["unchecked"].append("indexers_partial" if sc["partial"]
                                              else "restore_unsure")
                elif sc["count"] == 0:
                    r["lost"] = prev is None or prev > 0
                    if n2_dead:
                        raise_alert(row, "restore NZB lost and no live replacement found")
                        state.log_event(db, rid, "restore_nzb_lost", {})
                    flag(r, "no_restore_path", sc["note"], restore_score=0, **extra)
                else:
                    write(r, restore_score=sc["count"], restore_note=note, **extra)
            except NewznabError:
                if n2_dead:  # every indexer failed and the stored NZB is known dead
                    raise_alert(row, "restore NZB is dead and no indexer could be asked "
                                     "for a replacement")
                    state.log_event(db, rid, "restore_nzb_lost", {"unsure": True})
                r["unchecked"].append("indexers_unreachable")
            except Exception as e:
                r["failed"].append(f"restore_{type(e).__name__}")
            if r["moved"]:
                continue

        # read-back: one random chunk of the middle against the chunk list (the same one again if it is undecided)
        pick = _pick_chunk(row, manifest_dir, rng, state.kv_get(db, RB_AGAIN_KEY + rid)) if do_rb and not tor else None
        if do_rb and not tor and pick is None:
            rb["no_list"] += 1
        elif pick is not None:
            offset, nbytes, _n = pick
            verdict = ops.recheck_chunk_verdict(row, reader, offset, manifest_dir)
            if verdict == "wrong":  # the remote can serve wrong bytes for a while: ask again after pauses
                # decided only at the end of the night: a crash or a stop before that must not forget the
                # chunk for a month, so the row goes first the next night, at this chunk
                state.kv_set(db, RB_AGAIN_KEY + rid, offset)
                write(r, last_check_ts=row.get("last_check_ts"))
                verdict = "unknown"  # wrong only when a later read is wrong too and none is right
                for pause in (0.0, *HASH_FAULT_PAUSES):
                    if _stopped_in(pause, stop):
                        verdict = "unknown"  # a stop is no verdict
                        break
                    again = ops.recheck_chunk_verdict(row, reader, offset, manifest_dir)
                    verdict = verdict if again == "unknown" else again
                    if verdict == "right":
                        break
                else:
                    if verdict == "unknown" and upd:
                        write(r, **upd)  # no answer: its next turn is soon enough
                rb["fluke"] += verdict == "right"
            rb["files"] += verdict != "unknown"
            rb["bytes"] += nbytes if verdict != "unknown" else 0
            rb["unknown"] += verdict == "unknown"
            if verdict == "right":
                write(r, last_ok_ts=now, **upd)
                state.kv_del(db, RB_AGAIN_KEY + rid)
            elif verdict == "wrong":
                rb["wrong"] += 1
                rb_wrong.append((r, offset, nbytes, twin_status, upd))
                found("a chunk reads wrong")
        if r["moved"]:
            continue

    # a file one provider never answers for (an id it refuses) while it answers for others would hold
    # the front of the queue, and mark every night as provider trouble, for good
    for rid, r in res.items() if only is None else ():
        if r["refused"] and r["refused"] <= answered:
            n = int(state.kv_get(db, UNANSWERED_KEY + rid) or 0) + 1
            if n < UNANSWERED_NIGHTS:
                state.kv_set(db, UNANSWERED_KEY + rid, n)
            elif write(r, last_check_ts=now):
                state.kv_del(db, UNANSWERED_KEY + rid)
        elif not r.get("no_answer") and state.kv_get(db, UNANSWERED_KEY + rid):
            state.kv_del(db, UNANSWERED_KEY + rid)  # answered: only nights in a row count

    if len(rb_wrong) >= RB_TROUBLE_FILES:
        trouble = True  # no swap tonight: a backup read through the same provider would fail its proof too
        found("the read-back reads wrong on many files")
        text = (f"{len(rb_wrong)} files read back wrong bytes tonight: taken as trouble at a provider or "
                "AltMount, not as losses; none is flagged or swapped, each is read again on its next turn")
        alerts.append(text)
        if alert is not None:
            alert(text)
        for r, *_, upd in rb_wrong:
            if upd:
                write(r, **upd)
        rb_wrong = []
    for r, offset, nbytes, twin_status, _ in rb_wrong:
        row, rid = r["row"], r["row"]["id"]
        if flag(r, "readback_wrong", f"the chunk at {offset} reads wrong every time"):
            state.kv_del(db, RB_AGAIN_KEY + rid)
            posted, _ = lostlog.nzb_facts(row.get("nzb_path"), ())
            state.log_event(db, rid, "readback_wrong", {
                "offset": offset, "found": "read-back", "posted": posted,
                "where": [round(offset / row["size"], 4), round((offset + nbytes) / row["size"], 4)]})
            raise_alert(row, "a chunk of the middle reads wrong every time; flagged")
            # the same road as a piece that is gone, unless a live twin can be read instead
            if twin_status in ("none", "missing") and all(x["id"] != rid for x in lost_rows):
                lost_rows.append({"id": rid, "title": _title(row), "articles": 1})

    # rows not reached keep their old last_stat_ok_ts; a stale one still alerts (a share not yet
    # due is not unreached: its row was checked inside the rotation)
    seen = {r["id"] for r in reached}
    unreached = [r for r in todo if r["id"] not in seen]
    for row in ([] if stop is not None and stop() else [r for r in rows if r["id"] not in seen]):  # a stop is not the rows' fault
        last_ok = row.get("last_stat_ok_ts")
        if last_ok is not None and now - float(last_ok) > STALE_DAYS * 86400:
            raise_alert(row, f"no complete STAT check in over {STALE_DAYS} days")

    trouble = trouble or bool(dead)
    if summary is not None:
        summary.update(finished=not stopped, unreached=[r["id"] for r in unreached],
                       provider_trouble=trouble, lost=list(lost_rows), share=len(todo))
    if lost_hook is not None:
        lost_hook([x for x in lost_rows if x not in early], {"provider_trouble": trouble, "finished": not stopped})

    # a provider nobody needed tonight, or one the others stood in for, fails without a trace otherwise
    if only is None and not (stop is not None and stop()):
        try:
            silent = getattr(stat_primary, "silent", dict)()
            alerts += [f"Usenet provider {n} does not answer ({kind})" for n, kind in silent.items()]
            if summary is not None:
                summary["silent"] = silent
        except Exception as e:  # the night's check itself is done
            log.warning("asking each Usenet provider failed: %s", type(e).__name__)

    # short backup lists are topped up last, a few rows a night: the files' own check is done and the
    # lost rows are handed on, so no search can hold either up
    if only is None and not stopped and not (stop is not None and stop()):
        asked: dict = {}  # upload -> ok or missing: a season pack is asked for once, not for each of its episodes
        film = [(label, getattr(p, "film", p)) for label, p in providers]
        late, came = backups.Late(db, now, state), set()

        def search_more(row, exclude, need, over):
            def verify(raw: bytes):
                if over():
                    return None
                k = content_key(raw)
                if k in gone:
                    return False
                if k not in asked:
                    v = stat_nzb_bytes(raw, providers, _archive_dir(row, archive_dir), dead)
                    if v == "missing":  # PAR2, an nfo or a picture refuses nothing: the film alone decides
                        v = stat_nzb_bytes(raw, film, _archive_dir(row, archive_dir), dead)
                    if v not in ("ok", "missing"):
                        return None
                    asked[k] = v
                if asked[k] == "missing":
                    gone.append(k)
                    state.kv_set(db, backups.GONE + row["id"], [since, gone])
                return asked[k] == "ok"
            if over():
                return {"unsure": True}
            late.rid = str(row["id"])
            twins = importer is not None and manifest_dir and row.get("nzb_path") and backups.wants_twin(db, row, state)
            slow = twins and late.slow(late.rid)
            if slow and not need:
                return {"twin_unsure": True}  # nothing else is wanted: another night
            since, gone = state.kv_get(db, backups.GONE + row["id"]) or (now, [])
            if now - since >= backups.FILL_RETRY_S:
                since, gone = now, []
            ident, twin, unsure = identity(row), None, {}
            found = _search(indexers, ident, _enough_for(row, ident))
            if slow:
                unsure["AltMount is slow"] = ""
            elif twins:
                # first of all the very same file once more: it mends a play piece by piece, without any encoding
                stats, where = [p for _, p in providers], _archive_dir(row, archive_dir)
                by, cfgs, last = backups.by_twins(db, row, state), [x for p in stats for x in getattr(p, "cfgs", ())], [b""]

                def same_file(raw):
                    if over() or late.slow(late.rid):
                        return None
                    last[0] = raw
                    return whole_copy(raw, stats, where, row.get("size")) if by else \
                        verify(raw) and spot_ok(raw, cfgs, pool=True, size=row.get("size"))
                quick = importer.within(TOPUP_IMPORT_S, over, late) if hasattr(importer, "within") else importer
                twin = find_twin(found, release_name_of(row), exclude, row["stub_path"], indexers=indexers, importer=quick,
                                 reader=reader, verify=same_file, uses_path=uses_path, unsure=unsure,
                                 same=lambda path: ops.same_chunks(reader, path, manifest_dir, row["id"]))
                if late.job(last[0]):
                    exclude = exclude | nzb_segment_ids(last[0])  # no backup: its import goes on, for the twin
            if not unsure:
                came.add(late.rid)
            sc = {} if not need or over() else score_with_packs(
                row, indexers, exclude | (nzb_segment_ids(twin["nzb"]) if twin else frozenset()), stop_at=need,
                found=found, verify=verify, fit=Fit(kept_first=True))  # never worse than ours by its name and size
            if summary is not None and "altmount_suspect" in unsure:
                summary.setdefault("suspect", {})[str(row["id"])] = unsure["altmount_suspect"]
            return {**sc, "twin": twin, "twin_unsure": bool(unsure or twin)}

        try:
            # every offloaded row, not tonight's thirtieth: the sites' budgets (the last 15 % stays for plays) and the
            # hours are the limit
            with getattr(indexers, "background", nullcontext)():
                backups.fill(db, rows, search=search_more,
                             archive=lambda row, raw, title: archive_nzb(raw, _archive_dir(row, archive_dir), title),
                             stop=lambda: (stop is not None and stop()) or (
                                 budget_s is not None and clock() - t0 >= budget_s),
                             now=now, s=state, day=backups.day_budget(indexers),
                             counted=getattr(indexers, "counted", None), searches=lambda: getattr(indexers, "searches", 0))
                late.clear(importer, uses_path, came)
        except Exception as e:  # noqa: BLE001  # a top-up never fails the night
            log.warning("backup top-up failed: %s", type(e).__name__)

    # classify for the report
    flagged, unchecked_rows, failed_rows = [], [], []
    ok = checked = moved = 0
    reasons: collections.Counter = collections.Counter()
    for row in reached:
        r = res[row["id"]]
        if r["moved"]:
            moved += 1
            continue
        if r["flags"]:
            checked += 1
            flagged.append(r)
        elif r["unchecked"]:
            unchecked_rows.append(r)
            for x in set(r["unchecked"]):
                reasons[x] += 1
        elif r["failed"]:
            failed_rows.append(r)
            for x in set(r["failed"]):
                reasons[x] += 1
        else:
            checked += 1
            ok += 1

    lost = sum(1 for r in res.values() if r["lost"])
    twins_lost = sum(1 for r in res.values() if r.get("twin_lost"))
    twins = sum(1 for r in rows if r.get("twin_nzb_path")) - twins_lost
    if only is not None:  # the nightly report stays the whole set's
        return promote
    failed_state = state.list_files(db, "failed")
    lost_line = ""
    if db is not None:  # the log of lost pieces beside the report; a night never fails over it
        try:
            lost_line = lostlog.write(db, os.path.join(os.path.dirname(report_path) or ".", lostlog.FILE),
                                      now, state=state, is_test=is_test)
        except Exception as e:  # noqa: BLE001
            log.warning("lost-pieces log not written: %s", type(e).__name__)
    _write_report(report_path, now=now, rows=rows, checked=checked, ok=ok,
                  flagged=flagged, failed=failed_rows, unchecked=unchecked_rows,
                  reasons=reasons, dead=dead, promote=promote, lost=lost,
                  twins=twins, twins_lost=twins_lost, rb=rb if do_rb else None, moved=moved,
                  alerts=alerts, failed_state=failed_state, unreached=len(unreached),
                  share=len(todo), lost_line=lost_line)
    return promote


def _write_report(path, *, now, rows, checked, ok, flagged, failed, unchecked, reasons,
                  dead, promote, lost, rb, moved, alerts, failed_state, twins=0, twins_lost=0,
                  unreached=0, share=0, lost_line=""):
    total_bytes = sum(int(r.get("size") or 0) for r in rows)
    day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
    L = [f"# Offload weekly check, {day}", ""]
    L += [f"Files offloaded: {len(rows)}.",
          f"Bytes offloaded: {_human(total_bytes)}.",
          f"Files checked: {checked}.",
          f"Files OK: {ok}.",
          f"Files flagged: {len(flagged)}.",
          f"Files that failed to check: {len(failed)}.",
          f"Files that could not be checked: {len(unchecked)}.",
          f"Files changed by the runner during the run: {moved}.",
          f"Promotions requested: {len(promote)}.",
          f"Restore paths lost: {lost}.",
          f"Files with a twin (a second upload of the same bytes): {twins}; "
          f"twins lost this run: {twins_lost}.", ""]
    busy = sum(1 for r in unchecked if any(x.endswith("_busy") for x in r["unchecked"]))
    if busy:
        L += [f"Files not checked because no provider link was free: {busy}.", ""]
    if share < len(rows):
        L += [f"Tonight's share: {share} of {len(rows)} files, the oldest check first (every file once in "
              f"{ROTATION_DAYS} nights).", ""]
    if unreached:
        L += [f"Time budget spent: {unreached} files of tonight's share not reached; they go first tomorrow.", ""]
    if rb is None:
        L += ["No read-back tonight (no reader or chunk lists given).", ""]
    else:
        L += [f"Read-back: {rb['files']} chunks, {_human(rb['bytes'])}, {rb['wrong']} wrong every time, "
              f"{rb['fluke']} wrong once then right, {rb['unknown']} unknown, "
              f"{rb['no_list']} files without a chunk list yet.", ""]
    if lost_line:
        L += [lost_line, ""]
    for label, kind in sorted(dead.items()):
        why = {"auth": "refused the login", "quota": "reported a quota or service limit"}[kind]
        L.append(f"The {label} provider {why}. Its checks were skipped and nothing was flagged for it.")
    if dead:
        L.append("")
    L.append("## Alerts")
    L += [f"- {a}" for a in alerts] or ["None."]
    L += ["", "## Failed files (state failed)"]
    if failed_state:
        for fr in sorted(failed_state, key=lambda x: _title(x).lower()):
            L.append(f"- {_title(fr)}: {fr.get('restore_note') or 'no note'}; "
                     f"restore path: {fr.get('nzb_path2') or 'none archived'}")
    else:
        L.append("None.")
    L += ["", "## Lost files (exact file cannot be rebuilt; re-download asked of the arr)"]
    lostrows = [fr for fr in failed_state if str(fr.get("restore_note") or "").startswith("lost:")]
    if lostrows:
        for fr in sorted(lostrows, key=lambda x: str(x.get("id"))):
            L.append(f"- {fr.get('id')} ({_title(fr)}): {fr.get('restore_note')}")
    else:
        L.append("None.")
    L += ["", "## Could not be checked"]
    if reasons:
        for k, n in sorted(reasons.items()):
            L.append(f"- {k}: {n} files")
    else:
        L.append("None.")
    L += ["", "## Flagged files (first 20 by title)"]
    if flagged:
        for r in sorted(flagged, key=lambda r: _title(r["row"]).lower())[:20]:
            L.append(f"- {_title(r['row'])}: {', '.join(dict.fromkeys(r['flags']))}")
        if len(flagged) > 20:
            L.append(f"- and {len(flagged) - 20} more.")
    else:
        L.append("None.")
    L.append("")
    tmp = f"{path}.{uuid.uuid4().hex}.tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(L))
    os.replace(tmp, path)
