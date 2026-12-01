"""Live substitute: replace a dead release while someone is watching it, with no local copy.

`ops.restore_from_path` copies the whole replacement to local disk before anything switches.
This module does not. It is the switch target of `switch_live` (the `restore` callable it is
given), and it keeps nothing on local disk but a head, a tail and a hole, like any offloaded row:

1. `choose`: the planned alternative (`nzb_path2`) when every article is on every provider;
   else, when it is missing, dead or its check fails, a live search of the indexers with the
   qualify rules (`qualify.score_restore`: at or above the quality floor, a different upload with
   no message-id shared with `nzb_path` or the dead planned one, every segment STATed on every
   provider). A search that finds nothing, or could not be checked, changes nothing: the caller
   leaves the player alone and alerts. It never guesses.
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
   (AltMount zero-fills a missing segment): a zero run is EIO, never bad bytes. When every chunk
   is hashed the chunk list is written and the manifest is rewritten without `pending`.

`restore_from_path` stays for the non-live "bring it back" case only. Everything the module
talks to (indexers, AltMount, providers, the NZB archive) is passed in, so tests use fakes.
"""
from __future__ import annotations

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
DEAD_PREFIX = ".dead-"


_ZEROS = b"\x00" * ZERO_RUN


def has_zero_run(b: bytes, n: int = ZERO_RUN) -> bool:
    return (_ZEROS if n == ZERO_RUN else b"\x00" * n) in b


@dataclass
class Deps:
    """What the substitute talks to. `stat_raw(raw)` is qualify's STAT of NZB bytes on every
    provider ("ok", "missing" or "unchecked"); `read_nzb(path)` gives the NZB as AltMount takes it;
    `archive(raw, title)` stores it and returns its path; `ids_of(raw)` its message-ids;
    `score(row, indexers, own_ids, stop_at, verify)` is `qualify.score_restore`."""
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


def _fail(reason, **kw):
    return {"ok": False, "reason": reason, **kw}


def choose(db, row, d: Deps) -> dict:
    """The release to switch to. {"ok": True, "source": "planned"|"unplanned", "nzb", "title",
    "path" (planned only), "dead_planned": bool} or {"ok": False, "reason": str}."""
    id = row["id"]
    try:
        own = d.ids_of(d.read_nzb(row["nzb_path"])) if row.get("nzb_path") else None
    except Exception as e:  # noqa: BLE001  # unreadable archive: nothing can be proved disjoint
        return _fail(f"the row's own NZB cannot be read ({type(e).__name__})")
    if not own:
        return _fail("the row's own NZB has no message-ids to compare with")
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
                if v == "ok":
                    return {"ok": True, "source": "planned", "nzb": raw, "path": p2,
                            "title": row.get("release_name") or "", "dead_planned": False}
                if v == "unchecked":
                    return _fail("the planned alternative could not be checked (a provider did "
                                 "not answer); leaving the player alone")
                dead_planned = True
    # unplanned: ask the indexers
    key = f"substitute_search:{id}"
    last = st.kv_get(db, key)
    if last and d.clock() - float(last) < d.cooldown_s:
        return _fail("a live search for this row found nothing recently; not asking again yet")
    st.kv_set(db, key, d.clock())

    def verify(raw):
        v = d.stat_raw(raw)
        return True if v == "ok" else (False if v == "missing" else None)

    try:
        sc = d.score(row, d.indexers, frozenset(own | planned_ids), stop_at=1, verify=verify)
    except Exception as e:  # noqa: BLE001  # no indexer answered, or any other fault
        return _fail(f"live search failed ({type(e).__name__}); leaving the player alone")
    cand = sc.get("candidate")
    if not cand:
        return _fail(f"no usable release found: {sc.get('note')}", unsure=bool(sc.get("unsure")))
    st.kv_set(db, key, 0)  # found one: the cooldown is for misses
    return {"ok": True, "source": "unplanned", "nzb": cand["nzb"], "title": cand["title"],
            "path": None, "dead_planned": dead_planned}


def _read_piece(reader, remote, off, n, what):
    raw = reader.read_range(remote, off, n)
    if len(raw) != n:
        raise ops.OpsError(f"short read of the {what} at {off}")
    if has_zero_run(raw):
        raise ops.OpsError(f"the {what} of the new release holds missing segments")
    return raw


def _read_region(reader, remote, off, n, what):
    out, got = [], 0
    while got < n:
        k = min(ops.CHUNK, n - got)
        out.append(_read_piece(reader, remote, off + got, k, what))
        got += k
    return b"".join(out)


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
        remote = d.importer.import_nzb(pick["nzb"], title)
        size = int(d.reader.size(remote))
        lay = ops.plan_layout(share, size, d.head_frac) if d.head_frac is not None \
            else ops.plan_layout(share, size)
        head = _read_region(d.reader, remote, 0, lay.head_len, "head")
        tail = _read_region(d.reader, remote, size - lay.tail_len, lay.tail_len, "tail")
    except Exception as e:  # noqa: BLE001  # import, size, layout, remote faults, missing segments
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
    fd = os.open(stub, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        os.ftruncate(fd, size)
        os.pwrite(fd, head, 0)
        os.pwrite(fd, tail, size - lay.tail_len)
        os.fsync(fd)
        sst = os.fstat(fd)
    finally:
        os.close(fd)
    manifest = {"v": 1, "id": nid, "ext": ext, "size": size, "mtime_ns": sst.st_mtime_ns,
                "head_len": lay.head_len, "tail_len": lay.tail_len, "stub_path": stub,
                "remote_path": remote, "head_b3": blake3.blake3(head).hexdigest(),
                "tail_b3": blake3.blake3(tail).hexdigest(), "chunk_size": ops.CHUNK_SIZE,
                "pending": True}
    ops.write_manifest(d.manifest_dir, manifest)
    keep = {k: row.get(k) for k in ("title", "year", "imdb_id", "tvdb_id", "season", "episode",
                                    "kind", "is4k", "rating_key", "play_ms")}

    def undo():
        for p in (ops.manifest_path(d.manifest_dir, nid), stub):
            try:
                os.unlink(p)
            except OSError:
                pass
        with db:
            db.execute("DELETE FROM files WHERE id=?", (nid,))

    st.upsert(db, {"id": nid, "lib_path": None, "stub_path": stub, "remote_path": remote,
                   "size": size, "mtime_ns": sst.st_mtime_ns, "head_len": lay.head_len,
                   "tail_len": lay.tail_len, "head_b3": manifest["head_b3"],
                   "tail_b3": manifest["tail_b3"], "dev": sst.st_dev, "ino": sst.st_ino,
                   "nzb_path": nzb_path, "release_name": title, "state": "offloaded", "step": 0,
                   **keep})
    target = os.path.join(d.tierfs_mount, f"{nid}{ext}") if d.tierfs_mount else None
    if target and not ops._wait_for(lambda: ops._mount_serves(target, size), d.mount_wait):
        undo()
        return fail("tierfs did not serve the new entry in time")
    try:
        _swap_link(lib, new_lib, os.path.basename(old_stub), target or stub)
    except OSError as e:
        undo()
        return fail(f"cannot point L at the new entry ({type(e).__name__})")
    dead = f"{DEAD_PREFIX}{id}-{os.path.basename(share)}"
    with db:  # the library path moves to the new row in one step (it is unique)
        db.execute("UPDATE files SET state='failed', restore_note=?, lib_path=?, updated_ts=? "
                   "WHERE id=?", (ops.RESTORED_NOTE, os.path.join(os.path.dirname(share), dead),
                                  time.time(), id))
        db.execute("UPDATE files SET lib_path=?, updated_ts=? WHERE id=?",
                   (new_share, time.time(), nid))
    st.log_event(db, id, "release_dead", {"nzb_path": row.get("nzb_path"),
                                          "nzb_path2": row.get("nzb_path2"),
                                          "replaced_by": nid, "source": pick["source"]})
    st.log_event(db, id, "restore_done", {"name": name, "size": size, "substitute": nid})
    st.log_event(db, nid, "substituted", {"replaces": id, "source": pick["source"],
                                          "nzb_path": nzb_path, "hashed": False})
    log.info("%s: substitute %s is the row's file (%s); hashing in the background", id, nid,
             pick["source"])
    if d.notify:
        try:
            d.notify(st.get(db, nid), new_share)
        except Exception as e:  # noqa: BLE001  # best effort, like a restore's
            log.warning("%s: substitute notify failed: %s", id, type(e).__name__)
    (d.spawn or _thread)(lambda: hash_build(db, nid, d))
    return ops.Result(True, "failed", 0, ops.RESTORED_NOTE)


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


def hash_build(db, nid, d: Deps, *, stop: threading.Event | None = None) -> bool:
    """Read the whole middle once, record each chunk's BLAKE3 and refuse any chunk with a zero
    run. On success write the chunk list and the final manifest and return True. On a zero run or
    a read fault the manifest stays pending (tierfs keeps checking for zero runs) and an event
    `substitute_hash_failed` says why."""
    with _hashing_mu:
        if nid in _hashing:
            return False  # already being built in this process
        _hashing.add(nid)
    try:
        return _hash_build(db, nid, d, stop)
    finally:
        with _hashing_mu:
            _hashing.discard(nid)


def _hash_build(db, nid, d, stop):
    row = st.get(db, nid)
    if row is None:
        return False
    remote, size = row["remote_path"], int(row["size"])
    head, tail, cs = int(row["head_len"]), int(row["tail_len"]), ops.CHUNK_SIZE
    mid_end = size - tail
    sums, off = [], head
    try:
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
            off += n
    except Exception as e:  # noqa: BLE001
        log.error("%s: substitute hash build stopped: %s", nid, e)
        st.log_event(db, nid, "substitute_hash_failed", {"reason": str(e)[:200], "offset": off})
        return False
    blob = b"".join(sums)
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
    st.log_event(db, nid, "substitute_hashed", {"chunks": len(sums)})
    log.info("%s: substitute hash build done (%d chunks)", nid, len(sums))
    return True


def substitute_release(db, row, d: Deps, apply=True) -> ops.Result:
    """The one switch target: pick the release, import it, make it the row's file. This is the
    `restore` callable `switch_live` and `auto_switch` take (signature `(db, row, apply, keep_name)`
    via `make_restore`). A failure changes nothing and its reason says why the player was left."""
    pick = choose(db, row, d)
    if not pick["ok"]:
        st.log_event(db, row["id"], "substitute_failed", {"reason": pick["reason"]})
        return ops.Result(False, row["state"], int(row.get("step") or 0), pick["reason"])
    if not apply:
        return ops.Result(True, row["state"], 0, f"dry run: would switch to the {pick['source']} "
                          "release", dry_run=True)
    return build(db, row, pick, d)


def make_restore(d: Deps):
    """`restore(db, row, apply, keep_name=True)` for `switch_live`, backed by the substitute."""
    def restore(db, row, apply, keep_name=True):
        return substitute_release(db, row, d, apply)
    return restore
