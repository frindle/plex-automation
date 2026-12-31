"""A torrent that has seeded out (an arr's label, 21 days, saved in Downloads) and whose every video is a library file
the service may offload goes, with its data: the library file keeps its other name, and a file with one name only can
be offloaded. About once an hour, at most MAX_PER_PASS a pass. The library file is only ever stat'ed, never read, so
Plex sees no play. A library file that changed under a removal stops the feature for good (kv flag) and alerts."""
import logging
import os
import time

from . import paths, state as st, torrent

log = logging.getLogger("tiering.seededout")

DAY = 86400
MIN_SEED_S = 21 * DAY
BIG = 5 * 10**7  # a video of this size or more must be a library file; smaller ones (samples) are not looked at
MAX_PER_PASS = 10
INTERVAL_S = 3600
FIRST_S = 600
KEEP_TOP = 30  # Penn 11-21: the 30 labelled torrents with the most upload keep seeding; one constant, it may go
MIN_LISTED = 300  # a Deluge that lists fewer is odd: nothing happens
GONE_WAIT_S = 60
FLAG = "seeded_out_stopped"
KEYS = ["name", "label", "save_path", "progress", "is_finished", "seeding_time", "files", "total_uploaded"]


def _lib(cfg, db, may):
    """(st_dev, st_ino) -> (row id, disk path, stat) of the whole library files with more than one name that we may offload."""
    out = {}
    for r in db.execute("SELECT * FROM files WHERE state='whole'"):
        r = dict(r)
        lp = str(r.get("lib_path") or "")
        if not lp or "/adult" in lp.lower() or not may(r):
            continue
        for p in paths.disk_paths(lp, cfg.path_map)[:1]:
            try:
                s = os.lstat(p)
            except OSError:
                continue
            if s.st_nlink > 1:
                out[(s.st_dev, s.st_ino)] = (r["id"], p, s)
    return out


def fits(cfg, t, lib):
    """The library files [(Downloads path, id, library path, stat)] of the torrent, or a reason (a str) why it stays."""
    if (t.get("label") or "") not in torrent.ARR_LABELS:
        return "label"
    if (t.get("seeding_time") or 0) < MIN_SEED_S:
        return "young"
    if not t.get("is_finished") or (t.get("progress") or 0) < 100:
        return "unfinished"
    if not str(t.get("save_path") or "").startswith("/data/Downloads"):
        return "not in Downloads"
    out = []
    for f in t.get("files") or []:
        if (f.get("size") or 0) < BIG:
            continue
        p = os.path.normpath(os.path.join(str(t.get("save_path")), str(f.get("path") or "")))
        d = torrent.disk_of(p, cfg.gate_path_map) if p.startswith("/data/Downloads/") else None
        try:
            s = os.lstat(d) if d else None
        except OSError:
            s = None
        m = s and lib.get((s.st_dev, s.st_ino))  # the inode decides, never the size
        if not m:
            return "a video is not a library file"
        out.append((d, m[0], m[1], m[2]))
    return out or "no video"


def run_once(cfg, db, may, deluge, alert, stop, sleep=time.sleep):
    """One pass. Returns the number of torrents removed."""
    if st.kv_get(db, FLAG):
        return 0
    lib = _lib(cfg, db, may)
    if not lib:
        return 0
    try:
        listed = deluge._call("core.get_torrents_status", {}, KEYS)
    except Exception as e:  # noqa: BLE001  # Deluge silent: next hour
        log.info("seeded-out: Deluge did not answer (%s)", type(e).__name__)
        return 0
    if not isinstance(listed, dict) or len(listed) < MIN_LISTED:
        return 0
    top = {h for _, h in sorted(((-(t.get("total_uploaded") or 0), h) for h, t in listed.items()
                                 if (t.get("label") or "") and (t.get("total_uploaded") or 0) > 0))[:KEEP_TOP]}
    todo = []
    for h, t in listed.items():
        x = fits(cfg, t, lib)
        if not isinstance(x, str) and h not in top:
            todo.append((sum(m[3].st_size for m in x), h, x))
    todo.sort(key=lambda a: -a[0])
    done = files = freed = 0
    for size, h, x in todo[:MAX_PER_PASS]:
        if stop.is_set():
            break
        try:  # right before the removal: this one torrent, asked again
            t = (deluge._call("core.get_torrents_status", {"id": [h]}, KEYS) or {}).get(h)
        except Exception:  # noqa: BLE001
            break
        y = fits(cfg, t, lib) if t else "gone"
        if isinstance(y, str) or {m[2] for m in y} != {m[2] for m in x}:
            continue
        try:
            if not deluge.remove(h, True):
                break
        except Exception:  # noqa: BLE001
            break
        for _ in range(GONE_WAIT_S):
            if not any(os.path.lexists(m[0]) for m in x):
                break
            sleep(1)
        bad = []
        for _d, id_, p, s in x:
            try:
                n = os.lstat(p)
                ok = (n.st_ino, n.st_dev, n.st_size, n.st_blocks, n.st_nlink) == (s.st_ino, s.st_dev, s.st_size, s.st_blocks, s.st_nlink - 1)
            except OSError:
                ok = False
            if not ok:
                bad.append(id_)
        if bad:
            st.kv_set(db, FLAG, {"ts": time.time(), "ids": bad[:5]})
            alert("seeded_out_stopped", bad[0], ids=bad[:5])
            log.error("seeded-out: a library file changed under a removal; the feature is off")
            return done
        days = round((t.get("seeding_time") or 0) / DAY)
        for _d, id_, _p, s in x:
            st.log_event(db, id_, "torrent_removed", {"seeding_days": days, "size": s.st_size})
        done += 1
        files += len(x)
        freed += size
    if done:
        log.info("seeded-out: removed %d torrents, %d library files now have one name, %.1f GB", done, files, freed / 1e9)
    return done


def forever(runner) -> None:
    """The service thread (`Runner.run_forever`): about once an hour."""
    from . import runner as R
    cfg, stop = runner.cfg, runner.stop
    stop.wait(FIRST_S)
    while not stop.is_set():
        try:
            tc = torrent.load_cfg()
            if tc:
                db = st.open_db(cfg.db)
                try:
                    run_once(cfg, db, runner._may_demote, torrent.Deluge(tc),
                             lambda kind, id, **kw: R.raise_alert(cfg, time.time(), kind, id, **kw), stop)
                finally:
                    db.close()
        except Exception as e:  # noqa: BLE001  # the type only, a message can hold a URL
            log.error("seeded-out: pass failed: %s", type(e).__name__)
        stop.wait(INTERVAL_S)
