"""Proof that a swap's new file plays, before its original (the `.held` file) may be deleted.

Per swap (the new row `nid`, one record `swap_proof:<nid>` bound to this upload = the row's NZB):
(a) right after the swap: the new file against the held original (same run time, English sound with at
    least as many channels, HDR as ours) and SPOTS places over the part that is not on disk, read through the
    mount and decoded for a moment (`decode_spot`, on the GPU where there is one); about BOOK bytes, booked in
    the day's ledger. Failed: the swap is undone. Not answered (Plex, mount, provider): later, nothing undone.
(b) from 6 days after the swap: one STAT of every article. Missing: the original stays and an alert goes out;
    still missing 6 h later: the swap is undone.
`substitute.prune_holds` deletes a hold only when `proven` (a and b recorded for this upload, 7 days passed).
Run by the swap queue (`Queue.proof_step`), one heavy step per call.
"""
from __future__ import annotations

import logging
import os
import subprocess

from . import state as st

log = logging.getLogger(__name__)

KEY = "swap_proof"
DAY = 86400
HOLD_S = 7 * DAY  # the original goes at the earliest this long after its swap
STAT_AT_S = 6 * DAY  # (b) runs in the 24 h before
ALERT_S = 10 * DAY  # no proof by then: one alert
STILL_MISSING_S = 6 * 3600
LATER_S = 3600
SPOTS = 12
BOOK = 200_000_000
SPOT_S = 2  # seconds of picture decoded at each place


def get(db, nid) -> dict:
    return st.kv_get(db, f"{KEY}:{nid}") or {}


def put(db, nid, r) -> None:
    st.kv_set(db, f"{KEY}:{nid}", r)


def proven(db, nid, u, new, now) -> bool:
    """(a) and (b) are recorded for this row and this upload, and 7 days have passed since the swap."""
    r = get(db, nid)
    return bool(new and r.get("a") and r.get("b") and r.get("upload") == new.get("nzb_path")
                and now - float(u.get("swapped") or now) >= HOLD_S)


def compare(mine: dict, new: dict, d) -> str | None:
    """Why the new file is not the original's cut, English sound or HDR; None when it is."""
    from . import substitute as sub
    a, b = mine.get("duration_s"), new.get("duration_s")
    if not a or not b:
        return "a run time cannot be read"
    if abs(a - b) > max(d.runtime_tol_s, a * d.runtime_tol_frac):
        return f"another cut: its run time differs by {int(abs(a - b))} s"
    eng = lambda f: max([t.get("channels") or 0 for t in sub._tracks(f) if t.get("lang") == sub.ENG] or [0])  # noqa: E731
    if not eng(new) or eng(new) < eng(mine):
        return "its English sound is missing or has fewer channels"
    return sub.hdr_kept(mine.get("hdr"), new.get("hdr"))


def decode_spot(path, t, timeout=180) -> str:
    """"ok" / "bad" (the bytes do not decode) / "later" (the mount did not answer). A couple of seconds of
    picture at second `t`, hardware decoding where the machine has it."""
    from . import stitch
    cmd = ["ffmpeg", "-nostdin", "-v", "error", *stitch.hw_dec(), "-ss", f"{t:.1f}", "-i", path,
           "-t", str(SPOT_S), "-map", "0:v:0", "-an", "-f", "null", "-"]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return "later"
    if p.returncode == 0 and not p.stderr.strip():
        return "ok"
    err = p.stderr.decode("utf-8", "replace").lower()
    if not os.access(path, os.R_OK) or any(w in err for w in ("input/output", "transport endpoint", "timed out", "no such file")):
        return "later"
    return "bad"


def prove_a(db, nid, u, new, d, book, decode):
    """("ok", "") / ("bad", why) / ("later", why)"""
    from . import substitute as sub
    held, stub = u.get("held"), new.get("stub_path")
    if not held or not stub or not d.probe:
        return "later", "nothing to compare with"
    try:
        with open(held, "rb") as f:
            mine = sub._probe(d, f.read(d.probe_len))
        with open(stub, "rb") as f:
            theirs = sub._probe(d, f.read(min(d.probe_len, new.get("head_len") or d.probe_len)))
    except (OSError, subprocess.TimeoutExpired):
        return "later", "a file could not be read"
    except sub._Unprobeable:
        return "bad", "its head cannot be probed"
    why = compare(mine, theirs, d)
    if why:
        return "bad", why
    size, dur = new.get("size") or 0, theirs["duration_s"]
    lo, hi = (new.get("head_len") or 0) / size, 1 - (new.get("tail_len") or 0) / size
    if size <= 0 or hi <= lo:
        return "bad", "no part of it lies off the disk"
    if not book(BOOK):
        return "later", "the day's data limit is used up"
    path = os.path.join(d.tierfs_mount, os.path.basename(stub)) if d.tierfs_mount else stub
    for k in range(SPOTS):
        r = decode(path, dur * (lo + (hi - lo) * (k + 0.5) / SPOTS))
        if r != "ok":
            return r, f"place {k + 1} of {SPOTS} did not decode" if r == "bad" else "the mount did not answer"
    return "ok", ""


def sweep(db, d, book, alert, now, decode=decode_spot, stop=None, torrents=None, relabel=None, pairs=()) -> str | None:
    """One heavy step for the oldest swap that needs one (and every cheap alert). "failed" when a proof
    failed (the swap is undone): the queue halts. "done" after a heavy step, else None. With `torrents` (Deluge's
    status of every torrent) and `relabel(hash)`: the torrent that had a proven swap's original is labelled."""
    res = _heavy(db, d, book, alert, now, decode, stop)
    if torrents and relabel and res != "failed":
        _relabels(db, now, torrents, relabel, pairs)
    return res


def _relabels(db, now, torrents, relabel, pairs):
    """After (a), once per swap: the torrent that has the held original's inode is labelled `superseded` (its own
    clean-up keeps its 21 days of seeding). A pack only when every file of it that has another name is the held
    original of a swap that passed (a). No match, no answer, a pack not yet through: asked again in an hour."""
    from . import substitute as sub, torrent
    held = {}
    for nid, u in sub.undo_all(db).items():
        try:
            s = os.stat(u.get("held") or "")
        except OSError:
            continue
        if get(db, nid).get("a"):
            held[(s.st_dev, s.st_ino)] = nid
    got = None
    for (dev, ino), nid in held.items():
        r = get(db, nid)
        if r.get("torrent") or r.get("torrent_next", 0) > now:
            continue
        r["torrent_next"] = now + LATER_S
        try:
            got = got if got is not None else torrents()
            hit = torrent.torrent_of_file(sub.undo_all(db)[nid]["held"], got, pairs)
            if hit is None:
                r["torrent_why"] = "no torrent has this file (same size and inode)"
            elif any(not _in(held, torrent.disk_of(os.path.join(str(got[hit[0]].get("save_path") or ""), str(f.get("path") or "")), pairs))
                     for f in got[hit[0]].get("files") or []):
                r["torrent_why"] = "a pack: a file with another name is not a swapped and proven movie yet"
            elif hit[2] == "superseded" or relabel(hit[0]):
                r.update(torrent={"hash": hit[0], "at": now}, torrent_why=None)
            else:
                r["torrent_why"] = "the torrent was not relabelled"
        except Exception as e:  # noqa: BLE001  # Deluge or the route did not answer
            r["torrent_why"] = f"no answer ({type(e).__name__})"
        put(db, nid, r)


def _in(held, disk) -> bool:
    """The file has no other name, or it is the held original of a swap that passed (a)."""
    try:
        s = os.stat(disk)
    except (OSError, TypeError):
        return True  # not on a disk here: not a file of the library
    return s.st_nlink == 1 or (s.st_dev, s.st_ino) in held


def _heavy(db, d, book, alert, now, decode, stop):
    from . import ops, substitute as sub
    todo = []
    for nid, u in sub.undo_all(db).items():
        new = st.get(db, nid)
        if not (u.get("local") and u.get("held")) or new is None or new["state"] not in ("offloaded", "whole"):
            continue
        r = get(db, nid)
        if r.get("upload") != new.get("nzb_path"):  # another upload: its proof starts over
            r = {"upload": new.get("nzb_path"), "first": now}
        age = now - float(u.get("swapped") or now)
        if not (r.get("a") and r.get("b")) and not r.get("alerted") and min(now - float(r.get("first") or now), age) >= ALERT_S:
            r["alerted"] = True
            alert("swap_unproven", nid, why="no proof 10 days after the swap; the original stays")
        put(db, nid, r)
        if r.get("next", 0) <= now and not (r.get("a") and r.get("b")) and (not r.get("a") or age >= STAT_AT_S):
            todo.append((float(u.get("swapped") or 0), nid, u, new, r))
    if not todo or (stop and stop.is_set()):
        return None
    _, nid, u, new, r = min(todo, key=lambda x: x[0])

    def undo(why):
        res = sub.undo_substitute(db, nid, d)
        alert("swap_proof_failed", nid, why=why, undone=bool(res.ok))
        st.kv_del(db, f"{KEY}:{nid}")
        return "failed"
    if not r.get("a"):
        v, why = prove_a(db, nid, u, new, d, book, decode)
        if v == "bad":
            return undo(why)
        r.update(a=now if v == "ok" else None, next=now + (0 if v == "ok" else LATER_S), why=why)
    else:
        try:
            got = d.stat_raw(ops._read_restore_nzb(new["nzb_path"]))  # every article, on every provider
        except Exception as e:  # noqa: BLE001
            got = "unchecked"
            log.info("swapproof: %s: stat failed (%s)", nid, type(e).__name__)
        if got == "ok":
            r.update(b=now, missing=None, next=0)
        elif got == "missing":
            if not r.get("missing"):
                r.update(missing=now, next=now + STILL_MISSING_S)
                alert("swap_proof_missing", nid, why="articles of the new file are missing; the original stays")
            else:
                put(db, nid, r)
                return undo("articles of the new file are still missing")
        else:
            r["next"] = now + LATER_S
    put(db, nid, r)
    return "done"
