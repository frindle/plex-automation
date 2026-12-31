"""A torrent that has seeded out (an arr's label, 21 days, saved in Downloads) and whose every video is a library file
the service may offload goes, with its data: the library file keeps its other name, and a file with one name only can
be offloaded. About once an hour, at most MAX_PER_PASS a pass. The library file is only ever stat'ed, never read, so
Plex sees no play. A library file that changed under a removal stops the feature for good (kv flag) and alerts."""
import logging
import os
import re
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
VIDEO = (".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".wmv", ".mpg", ".mpeg", ".webm")
DL_ROOT = re.compile(r"/mnt/disk\d+/data/Downloads/")
FLAG = "seeded_out_stopped"
KEYS = ["name", "label", "save_path", "progress", "is_finished", "seeding_time", "files", "total_uploaded"]


def _lib(cfg, db, may, only=None):
    """(st_dev, st_ino) -> (row id, disk path, stat) of the whole library files with more than one name that we may offload.
    Rows are read now; `only` limits them to these ids."""
    out = {}
    for r in db.execute("SELECT * FROM files WHERE state='whole'"):
        r = dict(r)
        lp = str(r.get("lib_path") or "")
        if not lp or "/adult" in lp.lower() or (only is not None and r["id"] not in only) or not may(r):
            continue
        for p in paths.disk_paths(lp, cfg.path_map):  # the first disk that has it
            try:
                s = os.lstat(p)
            except OSError:
                continue
            if s.st_nlink >= 2:
                out[(s.st_dev, s.st_ino)] = (r["id"], p, s)
            break
    return out


def _file(cfg, t, f):
    """(path in Deluge's namespace, disk path, lstat) of a torrent file; the disk path is None unless exactly one disk has it."""
    p = os.path.normpath(os.path.join(str(t.get("save_path") or ""), str(f.get("path") or "")))
    have = [c for c in torrent.disk_candidates(p, cfg.gate_path_map) if os.path.lexists(c)]
    d = have[0] if len(have) == 1 else None
    try:
        return p, d, os.lstat(d) if d else None
    except OSError:
        return p, None, None


def fits(cfg, t, lib, owners=None, h=None):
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
        big = (f.get("size") or 0) >= BIG
        name = str(f.get("path") or "").lower()
        if not big and (not name.endswith(VIDEO) or "sample" in name):
            continue
        p, d, s = _file(cfg, t, f)
        m = s and lib.get((s.st_dev, s.st_ino))  # the inode decides, never the size
        if not m:
            return "a video is not a library file"
        if not DL_ROOT.match(d) or os.path.realpath(d) != d or d == m[1] or s.st_nlink < 2:
            return "not a plain second name in Downloads"
        if owners and any(o != h for k in (p, (s.st_dev, s.st_ino)) for o in owners.get(k, ())):
            return "cross-seeded"
        out.append((d, m[0], m[1], m[2]))
    return out or "no video"


def _owners(cfg, listed):
    """path or (st_dev, st_ino) -> the hashes of the torrents that have that file."""
    out = {}
    for h, t in listed.items():
        for f in t.get("files") or []:
            if (f.get("size") or 0) >= BIG:
                p, _d, s = _file(cfg, t, f)
                for k in (p, s and (s.st_dev, s.st_ino)):
                    if k:
                        out.setdefault(k, set()).add(h)
    return out


def run_once(cfg, db, may, deluge, alert, stop, sleep=time.sleep, two=None):
    """One pass. Returns the number of torrents removed. `two`: ids the runner would offload but for a second name."""
    if st.kv_get(db, FLAG):
        return 0
    live, two = two, (set(two) if two is not None else None)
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
    owners = _owners(cfg, listed)
    top = {h for _, h in sorted(((-(t.get("total_uploaded") or 0), h) for h, t in listed.items()
                                 if (t.get("label") or "") and (t.get("total_uploaded") or 0) > 0))[:KEEP_TOP]}
    todo = []
    for h, t in listed.items():
        x = fits(cfg, t, lib, owners, h)
        if not isinstance(x, str) and h not in top and (two is None or any(m[1] in two for m in x)):
            todo.append((sum(m[3].st_size for m in x), h, x))
    todo.sort(key=lambda a: -a[0])
    done = files = freed = 0
    for size, h, x in todo[:MAX_PER_PASS]:
        if stop.is_set():
            break
        try:  # right before the removal: this torrent asked again, its rows and library files read again
            t = (deluge._call("core.get_torrents_status", {"id": [h]}, KEYS) or {}).get(h)
        except Exception:  # noqa: BLE001
            break
        y = fits(cfg, t, _lib(cfg, db, may, {m[1] for m in x}), owners, h) if t else "gone"
        if isinstance(y, str) or {m[2] for m in y} != {m[2] for m in x} or (two is not None and not any(m[1] in two for m in y)):
            continue
        x = y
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
        if live is not None:
            live.difference_update(m[1] for m in x)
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
                             lambda kind, id, **kw: R.raise_alert(cfg, time.time(), kind, id, **kw), stop, two=runner.two_names)
                finally:
                    db.close()
        except Exception as e:  # noqa: BLE001  # the type only, a message can hold a URL
            log.error("seeded-out: pass failed: %s", type(e).__name__)
        stop.wait(INTERVAL_S)
