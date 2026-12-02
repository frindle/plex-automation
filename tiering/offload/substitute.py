"""Live substitute: replace a dead release while someone is watching it, with no local copy.

`ops.restore_from_path` copies the whole replacement to local disk before anything switches.
This module does not. It is the switch target of `switch_live` (the `restore` callable it is
given), and it keeps nothing on local disk but a head, a tail and a hole, like any offloaded row:

1. `choose`: the planned alternative (`nzb_path2`) when every article is on every provider;
   else, when it is missing, dead, not the same cut or its check fails, a live search of the
   indexers with the qualify rules (`qualify.score_restore`: at or above the quality floor, a
   different upload with no message-id shared with `nzb_path` or the planned one, every segment
   STATed on every provider) and the rules of `qualify.Fit`, because the viewer is not asked:
   the same cut and language words by its name, the nearest resolution first (the same, then
   higher, then lower). Last, the pick is imported and its first bytes are probed (`probe.py`)
   beside those of our own stub: the run time must agree within `runtime_tol` and the first
   sound track must be in the same language, or it is dropped as another cut. What cannot be
   proved is dropped too. A search that finds nothing, or could not be checked, changes
   nothing: the caller leaves the player alone and alerts, and the events `substitute_pick` and
   `substitute_failed` say why each candidate was dropped. It never guesses.
2. `build`: import the NZB through AltMount, make a remote-backed stub (head and tail read from
   the remote, the middle a hole) and a *pending* manifest (no chunk list yet), point the library
   path at the new tierfs entry, and move the row's identity over: the new release gets a new id
   and the row (`nzb_path` = the new release, `lib_path` = L); the old row is retired
   (`failed`, RESTORED_NOTE, so the orphan cleanup removes its stub after the grace days) and
   gets a `release_dead` event. A `restore_done` event on the old id names the new file, which
   is what `switch_live` reads to find it. `switch_live` then maps the offset and moves the player
   as soon as it can place it (about a minute), long before any hash exists.
3. the hash build: one background read of the new release at line rate, like promote's read-ahead.
   Until it ends tierfs serves the middle from the remote and checks each chunk for a zero run
   (AltMount zero-fills a missing segment): a zero run is EIO, never bad bytes. The same read
   feeds the whole file's SHA-256 (the stub's head, each chunk, the stub's tail). When every
   chunk is hashed the row gets that `sha256`, the chunk list is written and the manifest is
   rewritten without `pending`: from then on it is a row like any other, and promote checks
   what it fetches against these records (each chunk's BLAKE3, then the whole file's SHA-256).
   A substitute has no earlier copy to be compared with, so the records say "the bytes this
   release served when it was taken, with no missing segment", and a promote that reads
   anything else fails as it does for every row.

`restore_from_path` stays for the non-live "bring it back" case only. Everything the module
talks to (indexers, AltMount, providers, the NZB archive) is passed in, so tests use fakes.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Callable

import blake3

from . import ops
from . import state as st

log = logging.getLogger(__name__)

# AltMount zero-fills a whole missing article (about 384-768 KB decoded). Real media holds zero runs
# of tens of KB (digital silence in LPCM audio), so the threshold is well above that and below
# half of the smallest article: an article cut by a chunk boundary leaves one side of >= 192 KB.
ZERO_RUN = 128 * 1024
SEARCH_COOLDOWN_S = 6 * 3600.0  # a row whose live search found nothing is not searched again sooner
SEARCH_FAULT_RETRY_S = 600.0  # a search that could not be done or checked may be tried again this soon
DEAD_PREFIX = ".dead-"
PROBE_LEN = 8 * 1024 * 1024  # the first bytes of a file that are probed for its run time and sound
RUNTIME_TOL_S = 20.0  # two files of the same cut differ by less than this, or by RUNTIME_TOL_FRAC
RUNTIME_TOL_FRAC = 0.005
MAX_NAMED = 20  # dropped candidates named in one event


_ZEROS = b"\x00" * ZERO_RUN


def has_zero_run(b: bytes, n: int = ZERO_RUN) -> bool:
    return (_ZEROS if n == ZERO_RUN else b"\x00" * n) in b


@dataclass
class Deps:
    """What the substitute talks to. `stat_raw(raw)` is qualify's STAT of NZB bytes on every
    provider ("ok", "missing" or "unchecked"); `read_nzb(path)` gives the NZB as AltMount takes it;
    `archive(raw, title)` stores it and returns its path; `ids_of(raw)` its message-ids;
    `score(row, indexers, own_ids, stop_at, verify)` is `qualify.score_restore`. With `fit`
    (`qualify.Fit`) the search uses the substitute's name and nearest-resolution rules, and with
    `probe` (`probe.probe_bytes`) a pick's run time and sound are compared with our own file's
    before it is taken; without them neither check runs."""
    indexers: object
    importer: object
    reader: object
    stat_raw: Callable
    read_nzb: Callable
    archive: Callable
    ids_of: Callable
    score: Callable
    notify: Callable | None = None
    manifest_dir: str = ""
    tierfs_mount: str = ""
    path_map: object = None
    mount_wait: float = 30.0
    head_frac: float | None = None
    clock: Callable = time.time
    spawn: Callable = None  # spawn(fn): run the hash build; default: a daemon thread
    cooldown_s: float = SEARCH_COOLDOWN_S
    fit: Callable | None = None
    probe: Callable | None = None
    probe_len: int = PROBE_LEN
    runtime_tol_s: float = RUNTIME_TOL_S
    runtime_tol_frac: float = RUNTIME_TOL_FRAC
    reads: object = None  # bgreads.ReadCounter: the hash build's whole-file read takes one first
    plex: object = None  # snapshot(rk), rating_key_of(path), apply(rk, state): the watch state


def _fail(reason, **kw):
    return {"ok": False, "reason": reason, **kw}


def _first(langs):
    return langs[0] if langs else None


def own_facts(row, d: Deps) -> dict:
    """What our own file is, from the head its stub holds: {"duration_s", "audio", "height"}.
    The run time falls back to the one the arr measured (`play_ms`)."""
    facts = {"duration_s": None, "audio": [], "subs": [], "height": None}
    try:
        with open(row["stub_path"], "rb") as f:
            facts = d.probe(f.read(min(d.probe_len, int(row.get("head_len") or 0))))
    except Exception as e:  # noqa: BLE001  # no stub, no ffmpeg: the fallback decides
        log.warning("%s: our own file cannot be probed (%s)", row.get("id"), type(e).__name__)
    if not facts.get("duration_s") and row.get("play_ms"):
        facts = {**facts, "duration_s": int(row["play_ms"]) / 1000.0}
    return facts


def _langs_covered(own: list, new: list) -> bool:
    """Every labelled language of `own` is in `new`, and `new` has at least as many tracks."""
    have = {x for x in new if x}
    return len(new) >= len(own) and all(x in have for x in own if x)


def same_cut(own: dict, new: dict, d: Deps) -> str | None:
    """None when `new` is the same cut at the same resolution with sound and subtitles at least
    as good as `own`, else why not. A fact that cannot be read counts as a difference: nothing
    is taken on a guess. Subtitles are held to the same bar only when ours has any."""
    a, b = own.get("duration_s"), new.get("duration_s")
    if not b:
        return "its run time cannot be read, so the same cut cannot be proved"
    if not a:
        return "our own run time is not known, so the same cut cannot be proved"
    if abs(a - b) > max(d.runtime_tol_s, a * d.runtime_tol_frac):
        return f"another cut: its run time differs by {int(abs(a - b))} s"
    ha, hb = own.get("height"), new.get("height")
    if ha and hb and ha != hb:
        return f"another resolution: {hb} lines against our {ha}"
    if not new.get("audio"):
        return "no sound track was found in it"
    if _first(own.get("audio")) != _first(new.get("audio")):
        return "its first sound track is in another language, or one of the two is not labelled"
    if not _langs_covered(own.get("audio") or [], new.get("audio") or []):
        return "it has fewer sound tracks, or lacks a language ours has"
    if not _langs_covered(own.get("subs") or [], new.get("subs") or []):
        return "it has fewer subtitle tracks, or lacks a language ours has"
    return None


IMPORTS_KEY = "substitute_imports"
SWEEP_MAX = 5  # refused imports retried per choose()


def _imports(db) -> dict:
    v = st.kv_get(db, IMPORTS_KEY, {})
    return v if isinstance(v, dict) else {}


def _note_import(db, d: Deps, remote, row_id):
    """Record an import this code made for a candidate (AltMount's job id and the path it
    gave back), so a refused one can be removed again by that id and no other way. None when
    the importer does not tell its job ids."""
    job = (getattr(d.importer, "job_of", None) or (lambda _r: None))(remote)
    if not job:
        return None
    imp = _imports(db)
    imp[str(job)] = {"remote": remote, "row": row_id, "ts": d.clock()}
    st.kv_set(db, IMPORTS_KEY, imp)
    return str(job)


def forget_import(db, remote) -> None:
    """The release at `remote` became a row's file: its records are not candidates any more."""
    try:
        imp = _imports(db)
        keep = {j: r for j, r in imp.items() if r.get("remote") != remote}
        if len(keep) != len(imp):
            st.kv_set(db, IMPORTS_KEY, keep)
    except Exception as e:  # noqa: BLE001
        log.warning("substitute: import records not updated (%s)", type(e).__name__)


def _drop_import(db, d: Deps, job) -> bool:
    """Remove the import recorded under `job` through AltMount's own API, when it was refused
    and no row uses its path. True when it is gone (or never was). A failure keeps the record
    so a later pass tries again. Only a recorded job id is ever removed, never a name."""
    imp = _imports(db)
    rec = imp.get(job)
    if not rec:
        return True
    rm = getattr(d.importer, "remove", None)
    if rm is None:
        return False
    remote = rec.get("remote")
    if db.execute("SELECT 1 FROM files WHERE remote_path=? OR twin_remote_path=? LIMIT 1",
                  (remote, remote)).fetchone():
        imp.pop(job, None)  # a row holds this path: it is no candidate now, and stays
        st.kv_set(db, IMPORTS_KEY, imp)
        return True
    if any(j != job and r.get("remote") == remote and not r.get("refused") for j, r in imp.items()):
        return False  # another candidate was imported to the same path and is not refused
    try:
        rm(job)
    except Exception as e:  # noqa: BLE001  # AltMount down, or the call failed
        log.warning("substitute: a refused import could not be removed (%s)", type(e).__name__)
        return False
    imp.pop(job, None)
    st.kv_set(db, IMPORTS_KEY, imp)
    return True


def _refuse_import(db, d: Deps, job) -> None:
    if not job:
        return
    imp = _imports(db)
    if job in imp:
        imp[job]["refused"] = True
        st.kv_set(db, IMPORTS_KEY, imp)
    _drop_import(db, d, job)


def sweep_imports(db, d: Deps) -> int:
    """Retry the removal of refused candidates an earlier try could not remove."""
    n = 0
    for job, rec in list(_imports(db).items()):
        if rec.get("refused") and n < SWEEP_MAX:
            n += 1
            _drop_import(db, d, job)
    return n


def choose(db, row, d: Deps, apply=True) -> dict:
    """The release to switch to. {"ok": True, "source": "planned"|"unplanned", "nzb", "title",
    "path" (planned only), "dead_planned": bool, "remote" (when it was imported for the probe),
    "facts": what the pick was measured as, "why", "rejected"} or {"ok": False, "reason": str,
    "why", "rejected"}. "why" counts the dropped candidates by reason and "rejected" names
    them ({title, why}), so the caller can say why each one was not taken."""
    id = row["id"]
    if apply:
        sweep_imports(db, d)
    try:
        own = d.ids_of(d.read_nzb(row["nzb_path"])) if row.get("nzb_path") else None
    except Exception as e:  # noqa: BLE001  # unreadable archive: nothing can be proved disjoint
        return _fail(f"the row's own NZB cannot be read ({type(e).__name__})")
    if not own:
        return _fail("the row's own NZB has no message-ids to compare with")
    why: dict = {}
    rejected: list = []
    own = frozenset(own)
    mine = own_facts(row, d) if d.probe else None
    taken: dict = {}

    def accept(rel, raw):
        """Import the candidate and probe its first bytes beside our own: None, or why not.
        A dry run imports nothing, so it cannot probe: its pick is unproven."""
        if not apply:
            return None
        title = (rel.title if rel is not None else row.get("release_name")) or "release"
        remote = job = None
        try:
            remote = d.importer.import_nzb(raw, title)
            job = _note_import(db, d, remote, id)
            n = min(d.probe_len, int(d.reader.size(remote)))
            head = _read_region(d.reader, remote, 0, n, "start")
            new = d.probe(head)
        except Exception as e:  # noqa: BLE001  # import, read or probe fault, missing segments
            _refuse_import(db, d, job)
            return f"it cannot be imported or read ({type(e).__name__})"
        no = same_cut(mine, new, d)
        if no is not None:
            _refuse_import(db, d, job)
        if no is None:
            taken.update(remote=remote, facts={
                "run_s": [mine.get("duration_s"), new.get("duration_s")],
                "audio": [_first(mine.get("audio")), _first(new.get("audio"))],
                "subs": [len(mine.get("subs") or []), len(new.get("subs") or [])],
                "height": [mine.get("height"), new.get("height")]})
        return no

    dead_planned, planned_ids = False, frozenset()
    p2 = row.get("nzb_path2")
    if p2:
        raw = None
        try:
            raw = d.read_nzb(p2)
            planned_ids = d.ids_of(raw)
        except Exception:  # noqa: BLE001
            dead_planned = True
        if raw is not None and not dead_planned:
            if not planned_ids or planned_ids & own:
                dead_planned = True  # no ids, or the same upload: not an alternative
            else:
                v = d.stat_raw(raw)
                no = accept(None, raw) if v == "ok" and d.probe else None
                if v == "ok" and no is None:
                    return {"ok": True, "source": "planned", "nzb": raw, "path": p2,
                            "title": row.get("release_name") or "", "dead_planned": False,
                            "why": why, "rejected": rejected, **taken}
                if v == "unchecked":
                    return _fail("the planned alternative could not be checked (a provider did "
                                 "not answer); leaving the player alone")
                dead_planned = True  # its articles are gone, or it is not the same cut
                no = no or "articles gone"
                why[no] = 1
                rejected.append({"title": "the planned alternative", "why": no})
    # unplanned: ask the indexers
    key = f"substitute_search:{id}"
    last = st.kv_get(db, key)
    if last and d.clock() - float(last) < d.cooldown_s:
        return _fail("a live search for this row found nothing recently; not asking again yet",
                     why=why, rejected=rejected)
    st.kv_set(db, key, d.clock())

    def soon():
        """The search could not be done or checked: that is no miss, so it may be tried again
        after SEARCH_FAULT_RETRY_S, not after the whole cooldown."""
        st.kv_set(db, key, d.clock() - max(0.0, d.cooldown_s - SEARCH_FAULT_RETRY_S))

    def verify(raw):
        v = d.stat_raw(raw)
        return True if v == "ok" else (False if v == "missing" else None)

    kw = {}
    if d.fit is not None:
        kw["fit"] = d.fit(accept=accept if d.probe else None)
    try:
        sc = d.score(row, d.indexers, frozenset(own | planned_ids), stop_at=1, verify=verify, **kw)
    except Exception as e:  # noqa: BLE001  # no indexer answered, or any other fault
        soon()
        return _fail(f"live search failed ({type(e).__name__}); leaving the player alone",
                     why=why, rejected=rejected)
    for k, n in (sc.get("why") or {}).items():
        why[k] = why.get(k, 0) + n
    rejected += list(sc.get("rejected") or [])[:MAX_NAMED]
    cand = sc.get("candidate")
    if not cand:
        if sc.get("unsure"):
            soon()
        return _fail(f"no usable release found: {sc.get('note')}", unsure=bool(sc.get("unsure")),
                     why=why, rejected=rejected)
    st.kv_set(db, key, 0)  # found one: the cooldown is for misses
    return {"ok": True, "source": "unplanned", "nzb": cand["nzb"], "title": cand["title"],
            "resolution": cand.get("resolution"), "path": None, "dead_planned": dead_planned,
            "why": why, "rejected": rejected, **taken}


def _read_piece(reader, remote, off, n, what):
    raw = reader.read_range(remote, off, n)
    if len(raw) != n:
        raise ops.OpsError(f"short read of the {what} at {off}")
    if has_zero_run(raw):
        raise ops.OpsError(f"the {what} of the new release holds missing segments")
    return raw


def _read_region(reader, remote, off, n, what):
    """Read n bytes into memory. Only for the probe, which is small (probe_len)."""
    out, got = [], 0
    while got < n:
        k = min(ops.CHUNK, n - got)
        out.append(_read_piece(reader, remote, off + got, k, what))
        got += k
    return b"".join(out)


def _pwrite_all(fd, buf, off):
    """pwrite may write fewer bytes than asked (Linux caps one call near 2 GiB): loop."""
    view, done = memoryview(buf), 0
    while done < len(view):
        done += os.pwrite(fd, view[done:], off + done)


def _write_region(reader, remote, fd, off, n, what):
    """Copy remote[off:off+n] into the stub one piece at a time; return its BLAKE3 hex."""
    h, got = blake3.blake3(), 0
    while got < n:
        raw = _read_piece(reader, remote, off + got, min(ops.CHUNK, n - got), what)
        _pwrite_all(fd, raw, off + got)
        h.update(raw)
        got += len(raw)
    return h.hexdigest()


def _hash_region(path, off, n):
    """BLAKE3 hex of path[off:off+n], read back from disk one piece at a time."""
    h, got = blake3.blake3(), 0
    fd = os.open(path, os.O_RDONLY)
    try:
        while got < n:
            raw = os.pread(fd, min(ops.CHUNK, n - got), off + got)
            if not raw:
                break
            h.update(raw)
            got += len(raw)
    finally:
        os.close(fd)
    return h.hexdigest()


def build(db, row, pick, d: Deps, *, apply=True) -> ops.Result:
    """Import the chosen release and make it the row's file. Holds the old id's lock."""
    id = row["id"]
    with ops._id_lock(db, id) as mine:
        if not mine:
            return ops.Result(False, row["state"], int(row.get("step") or 0), ops._BUSY)
        return _build(db, id, pick, d)


def _build(db, id, pick, d: Deps) -> ops.Result:
    row = st.get(db, id)
    if row is None or row["state"] not in ("offloaded", "failed"):
        return ops.Result(False, row and row["state"], 0, "row cannot be substituted now")
    state = row["state"]

    def fail(reason, **detail):
        log.error("%s: substitute: %s", id, reason)
        st.log_event(db, id, "substitute_failed", {"reason": reason, **detail})
        return ops.Result(False, state, int(row.get("step") or 0), reason)

    share, old_stub = row.get("lib_path"), row.get("stub_path")
    if not (share and old_stub):
        return fail("row is missing facts needed to substitute")
    lib, why = ops._resolve_lib(share, d.path_map)
    if why:
        return fail(why)
    if not os.path.islink(lib) or os.path.basename(os.readlink(lib)) != os.path.basename(old_stub):
        return fail("L is not the tierfs symlink of this row; not touching it")
    stub_root, why = ops._pick_stub_root(lib, None)
    if why:
        return fail(why)
    title = pick["title"] or row.get("release_name") or "release"
    st.log_event(db, id, "substitute_start", {"source": pick["source"], "title": title})
    nzb_path = pick["path"] or d.archive(pick["nzb"], title)
    try:
        remote = pick.get("remote") or d.importer.import_nzb(pick["nzb"], title)
        size = int(d.reader.size(remote))
        lay = ops.plan_layout(share, size, d.head_frac) if d.head_frac is not None \
            else ops.plan_layout(share, size)
    except Exception as e:  # noqa: BLE001  # import, size, layout, remote faults
        return fail(f"the new release cannot be imported or read ({type(e).__name__}: {e})")
    ext = os.path.splitext(remote)[1]
    name = ops._restore_name(remote, lib, True)
    bad = ops._restore_name_ok(name, lib)
    if bad:
        return fail(bad)
    new_lib = os.path.join(os.path.dirname(lib), name)
    new_share = os.path.join(os.path.dirname(share), name)
    if new_lib != lib and os.path.lexists(new_lib):
        return fail(f"{name} already exists beside L; not overwriting")

    nid = ops.new_id(db)
    stub = os.path.join(stub_root, f"{nid}{ext}")
    target = os.path.join(d.tierfs_mount, f"{nid}{ext}") if d.tierfs_mount else stub
    dead = f"{DEAD_PREFIX}{id}-{os.path.basename(share)}"
    rec = {"op": "swap", "phase": "prepared", "old": id, "nid": nid, "lib": lib,
           "new_lib": new_lib, "share": share, "new_share": new_share,
           "old_name": os.path.basename(old_stub), "target": target, "stub": stub, "ext": ext,
           "remote": remote, "name": name, "size": size, "source": pick["source"],
           "nzb_path": nzb_path, "old_nzb": row.get("nzb_path"),
           "old_nzb2": row.get("nzb_path2"), "old_state": state, "old_note": row.get("restore_note"),
           "dead": os.path.join(os.path.dirname(share), dead), "ts": d.clock(),
           "watch": _watch_snapshot(d, row)}
    # the journal comes first: a crash from here on is rolled back or forward by recover_swaps
    journal_put(db, rec)
    try:
        fd = os.open(stub, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            os.ftruncate(fd, size)
            head_b3 = _write_region(d.reader, remote, fd, 0, lay.head_len, "head")
            tail_b3 = _write_region(d.reader, remote, fd, size - lay.tail_len, lay.tail_len, "tail")
            os.fsync(fd)
            sst = os.fstat(fd)
        finally:
            os.close(fd)
        # the stub on disk, not the buffers, is what viewers are served: read it back
        if (_hash_region(stub, 0, lay.head_len) != head_b3
                or _hash_region(stub, size - lay.tail_len, lay.tail_len) != tail_b3):
            raise ops.OpsError("the stub on disk does not match what was written")
    except Exception as e:  # noqa: BLE001  # remote faults, missing segments, disk faults
        _rollback_prepared(db, rec, d)
        return fail(f"the new release cannot be imported or read ({type(e).__name__}: {e})")
    manifest = {"v": 1, "id": nid, "ext": ext, "size": size, "mtime_ns": sst.st_mtime_ns,
                "head_len": lay.head_len, "tail_len": lay.tail_len, "stub_path": stub,
                "remote_path": remote, "head_b3": head_b3,
                "tail_b3": tail_b3, "chunk_size": ops.CHUNK_SIZE,
                "pending": True}
    ops.write_manifest(d.manifest_dir, manifest)
    keep = {k: row.get(k) for k in ("title", "year", "imdb_id", "tvdb_id", "season", "episode",
                                    "kind", "is4k", "rating_key", "play_ms")}
    st.upsert(db, {"id": nid, "lib_path": None, "stub_path": stub, "remote_path": remote,
                   "size": size, "mtime_ns": sst.st_mtime_ns, "head_len": lay.head_len,
                   "tail_len": lay.tail_len, "head_b3": manifest["head_b3"],
                   "tail_b3": manifest["tail_b3"], "dev": sst.st_dev, "ino": sst.st_ino,
                   "nzb_path": nzb_path, "release_name": title, "state": "offloaded", "step": 0,
                   **keep})
    if d.tierfs_mount and not ops._wait_for(lambda: ops._mount_serves(target, size), d.mount_wait):
        _rollback_prepared(db, rec, d)
        return fail("tierfs did not serve the new entry in time")
    rec["phase"] = "linking"
    journal_put(db, rec)
    err = _complete(db, rec, d)
    if err:
        return fail(err)
    return ops.Result(True, "failed", 0, ops.RESTORED_NOTE)


# ---- the swap journal: every step of a swap is either undone or finished after a crash

JOURNAL_KEY = "substitute_swaps"
UNDO_KEY = "substitute_undo"
PLEX_KEY = "substitute_plex"
PLEX_GIVE_UP_S = 24 * 3600.0
HASH_SIZE_NOTE = "the size of the release changed"


def _kv_dict(db, key) -> dict:
    v = st.kv_get(db, key, {})
    return v if isinstance(v, dict) else {}


def journal_put(db, rec) -> None:
    j = _kv_dict(db, JOURNAL_KEY)
    j[rec["nid"]] = rec
    st.kv_set(db, JOURNAL_KEY, j)


def journal_drop(db, nid) -> None:
    j = _kv_dict(db, JOURNAL_KEY)
    if j.pop(nid, None) is not None:
        st.kv_set(db, JOURNAL_KEY, j)


def _watch_snapshot(d: Deps, row) -> dict | None:
    """Plex's watch state of the row, taken before anything moves (None: not known)."""
    if d.plex is None or not row.get("rating_key"):
        return None
    try:
        snap = d.plex.snapshot(str(row["rating_key"]))
    except Exception as e:  # noqa: BLE001  # Plex down: the swap does not wait for it
        log.warning("substitute: Plex state not read (%s)", type(e).__name__)
        return None
    return {"rk": str(row["rating_key"]), "state": snap} if snap else None


def _unlink_quiet(p):
    try:
        os.unlink(p)
    except OSError:
        pass


def _rollback_prepared(db, rec, d: Deps) -> None:
    """The new entry never became L's target: remove what was made for it. The old row, its
    stub and L were not touched."""
    nid = rec["nid"]
    for p in (ops.manifest_path(d.manifest_dir, nid), rec.get("stub")):
        if p:
            _unlink_quiet(p)
    with db:
        db.execute("DELETE FROM files WHERE id=? AND lib_path IS NULL", (nid,))
    journal_drop(db, nid)


def _owner_move(db, rec) -> None:
    """One transaction: the library path moves from the loser to the winner (it is unique).
    Idempotent. A swap: winner = the new row, loser = the old one; an undo the other way."""
    win, lose = rec["winner"], rec["loser"]
    with db:
        db.execute("UPDATE files SET state='failed', restore_note=?, lib_path=?, updated_ts=? "
                   "WHERE id=? AND (lib_path IS NOT ? OR state!='failed')",
                   (ops.RESTORED_NOTE, rec["loser_lib"], time.time(), lose, rec["loser_lib"]))
        db.execute("UPDATE files SET state='offloaded', restore_note=NULL, lib_path=?, "
                   "updated_ts=? WHERE id=? AND (lib_path IS NOT ? OR state!='offloaded')",
                   (rec["winner_lib"], time.time(), win, rec["winner_lib"]))


def _owner_back(db, rec) -> None:
    """Reverse of `_owner_move` for a swap whose link could not be made."""
    with db:
        db.execute("UPDATE files SET lib_path=NULL, updated_ts=? WHERE id=?",
                   (time.time(), rec["nid"]))
        db.execute("UPDATE files SET state=?, restore_note=?, lib_path=?, updated_ts=? WHERE id=?",
                   (rec["old_state"], rec.get("old_note"), rec["share"], time.time(), rec["old"]))


def _link_state(rec):
    """Where L stands: "old" (still the old entry), "new" (the new one) or "other"."""
    for path, key in ((rec["new_lib"], "new"), (rec["lib"], "old")):
        if os.path.islink(path):
            base = os.path.basename(os.readlink(path))
            if key == "new" and base == os.path.basename(rec["target"]):
                return "new"
            if key == "old" and base == rec["old_name"]:
                return "old"
    return "other"


def _complete(db, rec, d: Deps) -> str | None:
    """Finish a swap whose journal says `linking`: the row, then the link, then the rest, each
    step safe to run again. None when done, else why it could not be (nothing is half done:
    a failure to link puts the rows back)."""
    id, nid = rec["old"], rec["nid"]
    rec.update(winner=nid, winner_lib=rec["new_share"], loser=id, loser_lib=rec["dead"])
    if _link_state(rec) == "other":
        _owner_back(db, rec)
        _rollback_prepared(db, rec, d)
        return "L is not the tierfs symlink of this row any more; nothing was switched"
    _owner_move(db, rec)
    try:
        if _link_state(rec) != "new":
            _swap_link(rec["lib"], rec["new_lib"], rec["old_name"], rec["target"])
        elif rec["new_lib"] != rec["lib"] and os.path.islink(rec["lib"]) \
                and os.path.basename(os.readlink(rec["lib"])) == rec["old_name"]:
            os.unlink(rec["lib"])  # crash between the two steps of a rename
    except OSError as e:
        _owner_back(db, rec)
        _rollback_prepared(db, rec, d)
        return f"cannot point L at the new entry ({type(e).__name__})"
    if rec["new_share"] != rec["share"]:  # another extension: the allowlist entry follows
        try:
            st.note_only_follow(db, rec["share"], rec["new_share"])
        except Exception as e:  # noqa: BLE001
            log.warning("%s: substitute: the allowlist could not follow the row (%s)", id,
                        type(e).__name__)
    forget_import(db, rec["remote"])
    if not any(e["kind"] == "restore_done" and e["detail"].get("substitute") == nid
               for e in st.events(db, id)):
        st.log_event(db, id, "release_dead", {"nzb_path": rec.get("old_nzb"),
                                              "nzb_path2": rec.get("old_nzb2"),
                                              "replaced_by": nid, "source": rec["source"]})
        st.log_event(db, id, "restore_done", {"name": rec["name"], "size": rec["size"],
                                              "substitute": nid})
        st.log_event(db, nid, "substituted", {"replaces": id, "source": rec["source"],
                                              "nzb_path": rec["nzb_path"], "hashed": False})
    # the way back: the original's stub and manifest stay until the new file is proven
    u = _kv_dict(db, UNDO_KEY)
    u[nid] = {k: rec[k] for k in ("old", "lib", "new_lib", "share", "new_share", "old_name",
                                  "ext", "target", "dead", "old_state", "old_note")}
    st.kv_set(db, UNDO_KEY, u)
    if rec.get("watch"):
        p = _kv_dict(db, PLEX_KEY)
        p[nid] = {"path": rec["new_share"], "ts": d.clock(), **rec["watch"]}
        st.kv_set(db, PLEX_KEY, p)
    journal_drop(db, nid)
    log.info("%s: substitute %s is the row's file (%s); hashing in the background", id, nid,
             rec["source"])
    if d.notify:
        try:
            d.notify(st.get(db, nid), rec["new_share"])
        except Exception as e:  # noqa: BLE001  # best effort, like a restore's
            log.warning("%s: substitute notify failed: %s", id, type(e).__name__)
    dbfile = _db_file(db)

    def hashing():
        # the build runs on another thread, and an sqlite3 connection belongs to the thread
        # that made it: it gets its own
        own = st.open_db(dbfile) if dbfile else db
        try:
            hash_build(own, nid, d)
        finally:
            if own is not db:
                own.close()
    (d.spawn or _thread)(hashing)
    return None


def recover_swaps(db, d: Deps) -> dict:
    """After a crash (or at every runner start): finish or undo each swap the journal still
    holds. A swap that had not reached the link is rolled back (L, the old row and its stub were
    never touched); one that had is rolled forward. Returns {"back": n, "forward": n, "stuck": n}."""
    out = {"back": 0, "forward": 0, "stuck": 0}
    for nid, rec in list(_kv_dict(db, JOURNAL_KEY).items()):
        try:
            with ops._id_lock(db, rec["old"]) as mine:
                if not mine:
                    out["stuck"] += 1
                    continue
                if rec.get("op") == "undo":
                    err = _undo_complete(db, rec, d)
                    out["forward" if err is None else "stuck"] += 1
                elif rec.get("phase") != "linking":
                    _rollback_prepared(db, rec, d)
                    st.log_event(db, rec["old"], "substitute_failed",
                                 {"reason": "a crash stopped the swap before the link; rolled back"})
                    out["back"] += 1
                elif st.get(db, nid) is None or not os.path.exists(rec["stub"]):
                    _owner_back(db, {**rec, "winner": nid})
                    _rollback_prepared(db, rec, d)
                    out["back"] += 1
                else:
                    err = _complete(db, rec, d)
                    if err:
                        st.log_event(db, rec["old"], "substitute_failed", {"reason": err})
                        out["back"] += 1
                    else:
                        out["forward"] += 1
        except Exception as e:  # noqa: BLE001  # looked at again at the next pass
            log.error("%s: swap recovery failed: %s", rec.get("old"), type(e).__name__)
            out["stuck"] += 1
    return out


# ---- undo: put the original back

def undo_substitute(db, nid, d: Deps, apply=True) -> ops.Result:
    """Put the original entry back as L's target. `python -m offload --undo-substitute <new id>`
    (TIERING_APPLY=1). Only while the original's stub and manifest are still there (they are
    kept until the substitute is proven, then for the orphan grace days). The substitute is
    retired like any replaced row."""
    u = _kv_dict(db, UNDO_KEY).get(nid)
    new = st.get(db, nid)
    if not u or new is None:
        return ops.Result(False, new and new["state"], 0, "no swap is recorded for this id")
    old_id = u["old"]
    with ops._id_lock(db, old_id) as mine:
        if not mine:
            return ops.Result(False, new["state"], 0, ops._BUSY)
        old = st.get(db, old_id)
        if old is None or not old.get("stub_path") or not os.path.exists(old["stub_path"]) \
                or not os.path.exists(ops.manifest_path(d.manifest_dir, old_id)):
            return ops.Result(False, new["state"], 0, "the original's stub or manifest is gone")
        if new["state"] != "offloaded" or new.get("lib_path") != u["new_share"]:
            return ops.Result(False, new["state"], 0, "the substitute no longer owns the library path")
        otarget = os.path.join(d.tierfs_mount, os.path.basename(old["stub_path"])) \
            if d.tierfs_mount else old["stub_path"]
        rec = {"op": "undo", "phase": "linking", "old": old_id, "nid": nid, "lib": u["new_lib"],
               "new_lib": u["lib"], "share": u["new_share"], "new_share": u["share"],
               "old_name": os.path.basename(new["stub_path"]), "target": otarget,
               "winner": old_id, "winner_lib": u["share"], "loser": nid,
               "loser_lib": os.path.join(os.path.dirname(u["new_share"]),
                                         f"{DEAD_PREFIX}{nid}-{os.path.basename(u['new_share'])}")}
        if _link_state(rec) == "other":
            return ops.Result(False, new["state"], 0, "L is not the substitute's link; not touching it")
        if not apply:
            return ops.Result(True, new["state"], 0, "dry run: would restore the original",
                              dry_run=True)
        journal_put(db, rec)
        err = _undo_complete(db, rec, d)
        if err:
            return ops.Result(False, new["state"], 0, err)
    return ops.Result(True, "offloaded", 0, "the original is back")


def _undo_complete(db, rec, d: Deps) -> str | None:
    nid, old_id = rec["nid"], rec["old"]
    if _link_state(rec) == "other":
        journal_drop(db, nid)
        return "L is not the substitute's link; not touching it"
    _owner_move(db, rec)
    try:
        if _link_state(rec) != "new":
            _swap_link(rec["lib"], rec["new_lib"], rec["old_name"], rec["target"])
        elif rec["new_lib"] != rec["lib"] and os.path.islink(rec["lib"]) \
                and os.path.basename(os.readlink(rec["lib"])) == rec["old_name"]:
            os.unlink(rec["lib"])
    except OSError as e:
        return f"cannot point L back at the original ({type(e).__name__})"  # journal stays: retried
    if rec["new_share"] != rec["share"]:
        try:
            st.note_only_follow(db, rec["share"], rec["new_share"])
        except Exception:  # noqa: BLE001
            pass
    st.log_event(db, old_id, "substitute_undone", {"substitute": nid})
    st.log_event(db, nid, "substitute_undone", {"restored": old_id})
    u = _kv_dict(db, UNDO_KEY)
    u.pop(nid, None)
    st.kv_set(db, UNDO_KEY, u)
    p = _kv_dict(db, PLEX_KEY)
    if p.pop(nid, None) is not None:
        st.kv_set(db, PLEX_KEY, p)
    journal_drop(db, nid)
    if d.notify:
        try:
            d.notify(st.get(db, old_id), rec["new_share"])
        except Exception as e:  # noqa: BLE001
            log.warning("%s: undo notify failed: %s", old_id, type(e).__name__)
    return None


def original_held(db, id) -> bool:
    """True while the original `id` of a swap must be kept: its substitute is not proven yet
    (a hash build that has not ended gives it no sha256) or the swap is not finished."""
    try:
        for nid, u in _kv_dict(db, UNDO_KEY).items():
            if u.get("old") != id:
                continue
            new = st.get(db, nid)
            if new is not None and new["state"] == "offloaded" and not new.get("sha256"):
                return True
        return any(r.get("old") == id for r in _kv_dict(db, JOURNAL_KEY).values())
    except Exception:  # noqa: BLE001  # cannot tell: keep it
        return True


def settle_plex(db, d: Deps) -> int:
    """Watch state: Plex keeps an item by its path, so a swap under the same name keeps the
    ratingKey and with it the watched flag and the resume point. Where the key did change
    (another file name), the state taken before the swap is put on the new item. Plex scans
    in its own time, so this is asked at every runner pass until the item shows or
    PLEX_GIVE_UP_S pass. Returns how many records were settled."""
    if d.plex is None:
        return 0
    p = _kv_dict(db, PLEX_KEY)
    done = 0
    for nid, rec in list(p.items()):
        try:
            rk = d.plex.rating_key_of(rec["path"])
        except Exception:  # noqa: BLE001  # Plex down: later
            rk = None
        if rk is None:
            if d.clock() - float(rec.get("ts") or 0) > PLEX_GIVE_UP_S:
                st.log_event(db, nid, "substitute_plex_unsettled", {"was": rec.get("rk")})
                p.pop(nid)
                done += 1
            continue
        if str(rk) != str(rec["rk"]):
            try:
                d.plex.apply(str(rk), rec.get("state") or {})
            except Exception as e:  # noqa: BLE001
                log.warning("%s: Plex watch state not carried over (%s)", nid, type(e).__name__)
                continue
            with db:
                db.execute("UPDATE files SET rating_key=? WHERE id=?", (str(rk), nid))
            st.log_event(db, nid, "substitute_plex_migrated", {"from": rec["rk"], "to": str(rk)})
        else:
            st.log_event(db, nid, "substitute_plex_kept", {"rating_key": str(rk)})
        p.pop(nid)
        done += 1
    st.kv_set(db, PLEX_KEY, p)
    return done


def _db_file(db) -> str:
    r = db.execute("PRAGMA database_list").fetchone()
    return (r["file"] if r else "") or ""


def no_spawn(fn):
    """`Deps.spawn` for a process that ends soon (a by-hand switch): the hash build is not
    started here. The manifest stays `pending` and the runner builds it (`_resume_hashes`)."""


def _thread(fn):
    threading.Thread(target=fn, daemon=True, name="substitute-hash").start()


def _swap_link(lib, new_lib, old_name, target):
    """Point the library name at `target`. Same name: one atomic replace of the symlink. New
    name (the release's extension differs): link the new name first, then drop the old one."""
    tmp = f"{new_lib}.sub-tmp.{os.getpid()}"
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    os.symlink(target, tmp)
    try:
        os.replace(tmp, new_lib)
    except OSError:
        os.unlink(tmp)
        raise
    if new_lib != lib and os.path.islink(lib) and os.path.basename(os.readlink(lib)) == old_name:
        os.unlink(lib)
    ops._fsync_dir(os.path.dirname(new_lib) or ".")


_hashing: set = set()
_hashing_mu = threading.Lock()


def hash_build(db, nid, d: Deps, *, stop: threading.Event | None = None) -> bool | None:
    """Read the whole middle once, record each chunk's BLAKE3 and refuse any chunk with a zero
    run; the same pass makes the whole file's SHA-256 (the stub's head and tail are read from
    disk and must still be what was written). On success the row gets its `sha256`, the chunk
    list and the final manifest are written and it returns True: the row can be promoted like
    any other. On a zero run or a read fault the manifest stays pending (tierfs keeps checking
    for zero runs), the row keeps no `sha256` and an event `substitute_hash_failed` says why.
    One build per id at a time: None when this process or another one (a by-hand switch beside
    the runner) is already building it, or when the row is not `offloaded` now (retired by a
    later substitute, or failed by hand): nothing is read, and the caller may ask again later.
    False means the build ran and stopped (a zero run, a read fault, a stop request)."""
    with _hashing_mu:
        if nid in _hashing:
            return None  # already being built in this process: not a stopped build
        _hashing.add(nid)
    try:
        with ops._id_lock(db, f"{nid}.hash") as mine:
            if not mine:
                return None
            return _hash_build(db, nid, d, stop)
    finally:
        with _hashing_mu:
            _hashing.discard(nid)


def _stub_part(stub, off, n, want_b3, sha, what):
    """Feed [off, off+n) of the stub to `sha`. It must still be what the build wrote."""
    b3 = blake3.blake3()
    with open(stub, "rb") as f:
        f.seek(off)
        left = n
        while left:
            b = f.read(min(ops.CHUNK, left))
            if not b:
                raise ops.OpsError(f"the stub's {what} is short")
            b3.update(b)
            sha.update(b)
            left -= len(b)
    if b3.hexdigest() != want_b3:
        raise ops.OpsError(f"the stub's {what} is not what was written")


def _hash_build(db, nid, d, stop):
    row = st.get(db, nid)
    if row is None:
        return False
    if row["state"] != "offloaded":
        return None  # a retired row is never read again: its whole file would be fetched for nothing
    if d.reads is not None and not d.reads.take():
        return None  # the rolling cap on background whole-file reads: asked again later
    remote, size = row["remote_path"], int(row["size"])
    head, tail, cs = int(row["head_len"]), int(row["tail_len"]), ops.CHUNK_SIZE
    mid_end = size - tail
    sums, off = [], head
    sha = hashlib.sha256()
    try:
        if int(d.reader.size(remote)) != size:
            raise ops.OpsError(HASH_SIZE_NOTE)
        _stub_part(row["stub_path"], 0, head, row["head_b3"], sha, "head")
        while off < mid_end:
            if stop is not None and stop.is_set():
                return False
            n = min(cs, mid_end - off)
            raw = d.reader.read_range(remote, off, n)
            if len(raw) != n:
                raise ops.OpsError(f"short read at {off}")
            if has_zero_run(raw):
                raise ops.OpsError(f"missing segments at {off}")
            sums.append(blake3.blake3(raw).digest())
            sha.update(raw)
            off += n
        _stub_part(row["stub_path"], mid_end, tail, row["tail_b3"], sha, "tail")
    except Exception as e:  # noqa: BLE001
        log.error("%s: substitute hash build stopped: %s", nid, e)
        st.log_event(db, nid, "substitute_hash_failed", {"reason": str(e)[:200], "offset": off})
        return False
    blob = b"".join(sums)
    # the row's sha256 first, the manifest last: a stop in between leaves the manifest pending,
    # so the build runs again; a row never has a final manifest without its sha256
    with db:
        cur = db.execute("UPDATE files SET sha256=?, updated_ts=? WHERE id=?",
                         (sha.hexdigest(), time.time(), nid))
    if cur.rowcount != 1:
        st.log_event(db, nid, "substitute_hash_failed", {"reason": "the row is gone"})
        return False
    ops.write_chunks(d.manifest_dir, nid, blob)
    try:
        with open(ops.manifest_path(d.manifest_dir, nid)) as f:
            man = json.load(f)
    except (OSError, ValueError):
        st.log_event(db, nid, "substitute_hash_failed", {"reason": "manifest unreadable"})
        return False
    man.pop("pending", None)
    man["chunks_b3"] = blake3.blake3(blob).hexdigest()
    ops.write_manifest(d.manifest_dir, man)
    st.log_event(db, nid, "substitute_hashed", {"chunks": len(sums), "sha256": True})
    # proven: the original's grace days start now, not at the swap
    u = _kv_dict(db, UNDO_KEY).get(nid)
    if u:
        with db:
            db.execute("UPDATE files SET updated_ts=? WHERE id=?", (time.time(), u["old"]))
    log.info("%s: substitute hash build done (%d chunks)", nid, len(sums))
    return True


def substitute_release(db, row, d: Deps, apply=True) -> ops.Result:
    """The one switch target: pick the release, import it, make it the row's file. This is the
    `restore` callable `switch_live` and `auto_switch` take (signature `(db, row, apply, keep_name)`
    via `make_restore`). A failure changes nothing and its reason says why the player was left."""
    pick = choose(db, row, d, apply)
    said = {"why": pick.get("why") or {}, "rejected": (pick.get("rejected") or [])[:MAX_NAMED]}
    if not pick["ok"]:
        st.log_event(db, row["id"], "substitute_failed", {"reason": pick["reason"], **said})
        return ops.Result(False, row["state"], int(row.get("step") or 0), pick["reason"])
    st.log_event(db, row["id"], "substitute_pick", {
        "source": pick["source"], "title": pick["title"], "resolution": pick.get("resolution"),
        **(pick.get("facts") or {}), **said})
    if not apply:
        return ops.Result(True, row["state"], 0, f"dry run: would switch to the {pick['source']} "
                          "release (nothing was imported, so its cut is not proved)", dry_run=True)
    return build(db, row, pick, d)


def make_restore(d: Deps):
    """`restore(db, row, apply, keep_name=True)` for `switch_live`, backed by the substitute."""
    def restore(db, row, apply, keep_name=True):
        return substitute_release(db, row, d, apply)
    return restore
