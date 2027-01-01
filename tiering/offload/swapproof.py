"""Proof that a swap's new file plays, before its original (the `.held` file) may be deleted.

Per swap (the new row `nid`, one record `swap_proof:<nid>` bound to this upload = the row's NZB):
(a) right after the swap: the new file against the held original (same run time, English sound with at
    least as many channels, HDR as ours) and SPOTS places over the part that is not on disk, read through the
    mount and decoded for a moment (`decode_spot`, on the GPU where there is one); about BOOK bytes, booked in
    their own day's ledger. Failed: the swap is undone. Not answered (Plex, mount, provider): later, nothing undone.
    The original's own head not probed, or with no run time (then the arr's `play_ms`): later too, one alert.
(b) from 6 days after the swap: one STAT of every article, strict: every checker has every article (a checker is
    itself a pool, `nntp_stat.Checker`: there when any of its providers has it). An article that no checker has:
    the original stays and an alert goes out; still on none 6 h later: the swap is undone. Only some checkers lack
    one: the original stays, one alert, asked again.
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
LEDGER = "swap_proof_bytes"  # its own day's ledger: the proofs must not use up the limit for new copies
DAY_CAP = 30_000_000_000
DAY = 86400
HOLD_S = 7 * DAY  # the original goes at the earliest this long after its swap
STAT_AT_S = 6 * DAY  # (b) runs in the 24 h before
ALERT_S = 10 * DAY  # no proof by then: one alert
STILL_MISSING_S = 6 * 3600
BAD_SPOT_TRIES = 3  # a spot that does not decode is tried this often, an hour apart, with a STAT between
LATER_S = 3600
SPOTS = 12
BOOK = 300_000_000  # 12 spots of about 25 MB each for a remux
MIN_FRAMES = 30  # of the 2 s decoded: a zero-filled stretch gives one picture, a real one 47 or 48
SPOT_S = 2  # seconds of picture decoded at each place


def get(db, nid) -> dict:
    return st.kv_get(db, f"{KEY}:{nid}") or {}


def put(db, nid, r) -> None:
    st.kv_set(db, f"{KEY}:{nid}", r)


def proven(db, nid, u, new, now) -> bool:
    """(a) and (b) are recorded for this row and this upload, and 7 days have passed since the swap."""
    r = get(db, nid)
    return bool(new and r.get("a") and r.get("b") and r.get("upload") == new.get("nzb_path")
                and now - float(u.get("swapped") or r.get("first") or now) >= HOLD_S)  # no `swapped` (before 12-17): since first seen


def compare(mine: dict, new: dict, d) -> str | None:
    """Why the new file is not the original's cut, sound or HDR; None when it is. English (with at least our
    channels) is asked only when ours has English, after `assume_lang`; else every language of ours (`audio_covered`)."""
    from . import substitute as sub
    a, b = mine.get("duration_s"), new.get("duration_s")
    if not a or not b:
        return "a run time cannot be read"
    if abs(a - b) > max(d.runtime_tol_s, a * d.runtime_tol_frac):
        return f"another cut: its run time differs by {int(abs(a - b))} s"
    if not sub._tracks(new):
        return "no sound track was found in it"
    own, new2 = sub.assume_lang(mine, new)
    eng = lambda f: [t for t in sub._tracks(f) if t.get("lang") == sub.ENG]  # noqa: E731
    if eng(own):
        if not eng(new2):
            return "it has no English sound"
        oc, nc = max(t.get("channels") or 0 for t in eng(own)), max(t.get("channels") or 0 for t in eng(new2))
        if oc and nc and nc < oc:
            return "its English sound has fewer channels"
    else:
        zero = lambda f: [{**t, "channels": t.get("channels") or 0} for t in sub._tracks(f)]  # noqa: E731  # unread = no bar
        bad = sub.audio_covered(zero(own), zero(new2))
        if bad:
            return bad
    return sub.hdr_kept(mine.get("hdr"), new.get("hdr"))


def spot_cmd(path, t) -> list:
    """ffmpeg under the name `swapproof-read` (a link to it, tiering/Dockerfile): tierfs never refuses that name's reads
    of the middle, whatever the day's background budget says."""
    from . import stitch
    return ["swapproof-read", "-nostdin", "-v", "error", "-nostats", "-progress", "pipe:1", *stitch.hw_dec(), "-ss", f"{t:.1f}", "-i", path,
            "-t", str(SPOT_S), "-map", "0:v:0", "-an", "-f", "null", "-"]


def spot_frames(out: bytes) -> int:
    n = [int(x[6:]) for x in out.decode("utf-8", "replace").split() if x.startswith("frame=") and x[6:].isdigit()]
    return n[-1] if n else 0


NO_ANSWER = "the mount did not answer"
NO_ORIGINAL = "the original's head cannot be probed, or gives no run time"


def spot_verdict(rc, out: bytes, err: bytes, path) -> str:
    """"ok" (exit code 0 and MIN_FRAMES pictures decoded) / "bad" / "later" (the mount did not answer). stderr is
    not the verdict while the pictures are there: healthy files print lines at exit 0. A refused read (the mount's daily
    budget for background reads is spent) ends with exit 0 too, with no picture and an input/output error."""
    if rc == 0 and spot_frames(out) >= MIN_FRAMES:
        return "ok"
    err = err.decode("utf-8", "replace").lower()
    if not os.access(path, os.R_OK) or any(w in err for w in ("input/output", "transport endpoint", "timed out", "no such file")):
        return "later"
    return "bad"


def decode_spot(path, t, timeout=180) -> str:
    """A couple of seconds of picture at second `t`, hardware decoding where the machine has it."""
    try:
        p = subprocess.run(spot_cmd(path, t), capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return "later"
    return spot_verdict(p.returncode, p.stdout, p.stderr, path)


def original_head(db, u, d) -> bytes:
    """The first bytes of the original: the hold, or (an original that was offloaded) its stub's head."""
    p = u.get("held") if u.get("local") else (st.get(db, u.get("old")) or {}).get("stub_path")
    with open(p or "", "rb") as f:
        return f.read(d.probe_len)


def prove_a(db, nid, u, new, d, book, decode):
    """("ok", "") / ("bad", why: the file is another) / ("bad_spot", why) / ("later", why)"""
    from . import substitute as sub
    stub = new.get("stub_path")
    if not stub or not d.probe:
        return "later", "nothing to compare with"
    try:
        with open(stub, "rb") as f:
            theirs = sub._probe(d, f.read(min(d.probe_len, new.get("head_len") or d.probe_len)))
    except (OSError, subprocess.TimeoutExpired):
        return "later", "a file could not be read"
    except sub._Unprobeable:
        return "bad", "its head cannot be probed"
    try:  # a fault of the original is not the new file's: nothing is undone for it
        mine = sub._probe(d, original_head(db, u, d))
    except (OSError, subprocess.TimeoutExpired):
        return "later", "a file could not be read"
    except sub._Unprobeable:
        return "later", NO_ORIGINAL
    if not mine.get("duration_s"):  # the rule of `substitute.own_facts`: the run time the arr measured
        ms = (st.get(db, u.get("old")) or {}).get("play_ms")
        if not ms:
            return "later", NO_ORIGINAL
        mine = {**mine, "duration_s": int(ms) / 1000.0}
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
            return ("bad_spot", f"place {k + 1} of {SPOTS} did not decode") if r == "bad" else ("later", NO_ANSWER)
    return "ok", ""


def sweep(db, d, book, alert, now, decode=decode_spot, stop=None, torrents=None, relabel=None, pairs=()) -> str | None:
    """One heavy step for the oldest swap that needs one (and every cheap alert). "failed" when a proof
    failed (the swap is undone): both queues halt, "episode failed": the episodes' only. "done" after a heavy step, else None. With `torrents` (Deluge's
    status of every torrent) and `relabel(hash)`: the torrent that had a proven swap's original is labelled."""
    res = _heavy(db, d, book, alert, now, decode, stop)
    if torrents and relabel and res not in ("failed", "episode failed"):
        _relabels(db, now, torrents, relabel, pairs)
    return res


def _relabels(db, now, torrents, relabel, pairs):
    """After (a) and (b), once per swap: the one torrent that has the held original's inode, when its label is an
    arr's, is labelled `superseded` (its own clean-up keeps its 21 days of seeding). A pack only when every file of it
    that has another name is the held original of a proven swap. A hold with one name has no torrent. Deluge is
    asked once for all. No match, no answer, a pack not yet through: asked again in an hour."""
    from . import substitute as sub, torrent
    undo = sub.undo_all(db)
    held, todo = {}, []
    for nid, u in undo.items():
        r = get(db, nid)
        try:
            s = os.stat(u.get("held") or "")
        except OSError:
            continue
        if r.get("a") and r.get("b") and u.get("local"):
            held[(s.st_dev, s.st_ino)] = nid
            if not r.get("torrent") and r.get("torrent_next", 0) <= now:
                r["torrent_next"] = now + LATER_S
                if s.st_nlink == 1:
                    r["torrent_why"] = "the hold has one name"
                    put(db, nid, r)
                else:
                    todo.append((nid, r))
    if not todo:
        return
    try:
        got = torrents()
    except Exception as e:  # noqa: BLE001  # Deluge did not answer
        for nid, r in todo:
            put(db, nid, {**r, "torrent_why": f"no answer ({type(e).__name__})"})
        return
    for nid, r in todo:
        hit = torrent.torrent_of_file(undo[nid]["held"], got, pairs)
        if hit is None:
            r["torrent_why"] = "no single torrent has this file (same size and inode)"
        elif hit[2] not in torrent.ARR_LABELS and hit[2] != "superseded":
            r["torrent_why"] = "its label is not an arr's"
        elif any(not _in(held, torrent.disk_of(os.path.join(str(got[hit[0]].get("save_path") or ""), str(f.get("path") or "")), pairs))
                 for f in got[hit[0]].get("files") or []):
            r["torrent_why"] = "a pack: a file with another name is not a swapped and proven movie yet"
        else:
            try:
                ok = hit[2] == "superseded" or relabel(hit[0])
            except Exception as e:  # noqa: BLE001
                ok, r["torrent_why"] = False, f"no answer ({type(e).__name__})"
            if ok:
                r.update(torrent={"hash": hit[0], "at": now}, torrent_why=None)
            else:
                r["torrent_why"] = r.get("torrent_why") or "the torrent was not relabelled"
        put(db, nid, r)


def _in(held, disk) -> bool:
    """The file has no other name, or it is the held original of a proven swap."""
    try:
        s = os.stat(disk)
    except (OSError, TypeError):
        return True  # not on a disk here: not a file of the library
    return s.st_nlink == 1 or (s.st_dev, s.st_ino) in held


def _linked(u) -> bool:
    """A hold with another name (a torrent has it): it costs no space, and waits for its torrent's label."""
    try:
        return bool(u.get("local") and u.get("held") and os.lstat(u["held"]).st_nlink > 1)
    except OSError:
        return False


def hold_free(db, nid, u) -> bool:
    """prune_holds may delete this hold: it has no other name, or its torrent was labelled."""
    return not _linked(u) or bool(get(db, nid).get("torrent"))


def _stat(d, new):
    try:
        return d.stat_verdict(new["nzb_path"])  # "ok" (every provider has every article), "gone", "partial", "unchecked"
    except Exception as e:  # noqa: BLE001
        log.info("swapproof: stat failed (%s)", type(e).__name__)
        return "unchecked"


def _failed(row) -> str:
    return "episode failed" if row is not None and row["kind"] == "episode" else "failed"


def _heavy(db, d, book, alert, now, decode, stop):
    from . import substitute as sub
    undo_all = sub.undo_all(db)
    for nid, r in st.kv_list(db, KEY + ":").items():  # a kill inside an undo that went through: the halt and the alert still come
        if isinstance(r, dict) and r.get("undoing") and nid not in undo_all:
            st.kv_del(db, f"{KEY}:{nid}")
            alert("swap_proof_failed", nid, why=r["undoing"], undone=True)
            return _failed(st.get(db, nid))
    todo = []
    for nid, u in undo_all.items():
        new = st.get(db, nid)
        up = new.get("nzb_path") if new else None
        r = get(db, nid)
        if r and r.get("upload") != up:  # another upload: its proof starts over
            r = {"first": r.get("first")}
        r.setdefault("first", now)
        r["upload"] = up
        age = now - float(u.get("swapped") or r["first"])
        stuck = not (r.get("a") and r.get("b")) or (_linked(u) and not r.get("torrent"))  # proven, but a torrent still has it
        if stuck and not r.get("alerted") and min(now - float(r["first"]), age) >= ALERT_S:
            r["alerted"] = True  # whatever the row's state: a hold that can never go is somebody's to look at
            alert("swap_unproven", nid, why="no proof, or its torrent not labelled, 10 days after the swap; the original stays")
        put(db, nid, r)
        orig = (u.get("local") and u.get("held")) or (not u.get("local") and (st.get(db, u.get("old")) or {}).get("stub_path"))
        if not orig or new is None or new["state"] not in ("offloaded", "whole") or r.get("next", 0) > now:
            continue
        if r.get("failed") or (not r.get("a")) or (not r.get("b") and age >= STAT_AT_S):
            todo.append((0 if r.get("failed") else 1, float(u.get("swapped") or r["first"]), nid, u, new, r))
    if not todo or (stop and stop.is_set()):
        return None
    _, _, nid, u, new, r = min(todo, key=lambda x: x[:2])

    def undo(why):
        """The first time a proof fails the answer is `_failed` (the queue halts), whatever happens to the undo."""
        first = not r.get("told")
        if not (u.get("local") and u.get("held") or u.get("nohash")):  # a replacement of a lost upload: its original is no way back
            r.update(failed=None, next=now + DAY)
            if not r.get("undo_alerted"):
                r["undo_alerted"] = True
                alert("swap_proof_no_undo", nid, why=why)
            put(db, nid, r)
            return "done"
        idle = getattr(d, "idle_of", None)
        if idle and not idle(new):  # somebody plays it: not now
            r.update(failed=why, next=now + LATER_S, told=True)
            put(db, nid, r)
            return _failed(new) if first else "done"
        r.update(failed=why, undoing=why)
        put(db, nid, r)
        res = sub.undo_substitute(db, nid, d)
        if res.ok:
            st.kv_del(db, f"{KEY}:{nid}")
            alert("swap_proof_failed", nid, why=why, undone=True)
            return _failed(new)
        r.update(undoing=None, next=now + LATER_S, told=True)  # refused: the swap stays
        if not r.get("undo_alerted"):
            r["undo_alerted"] = True
            alert("swap_proof_undo_refused", nid, why=why)
        put(db, nid, r)
        return _failed(new) if first else "done"
    if r.get("failed"):
        return undo(r["failed"])
    if not r.get("a"):
        if r.get("bad_n") or r.get("why") == NO_ANSWER:  # a spot was not read or not decoded before: the articles are asked about first
            v = _stat(d, new)
            if v == "gone":  # twice, 6 h apart, as in (b)
                if r.get("missing"):
                    return undo("articles of the new file are on no provider")
                r.update(missing=now, next=now + STILL_MISSING_S)
                alert("swap_proof_missing", nid, why="articles of the new file are on no provider; the original stays")
                put(db, nid, r)
                return "done"
            r["missing"] = None
            if v == "unchecked":
                r["next"] = now + LATER_S
                put(db, nid, r)
                return "done"
        v, why = prove_a(db, nid, u, new, d, book, decode)
        if v == "bad":
            return undo(why)
        if why == NO_ORIGINAL and not r.get("orig_alerted"):  # asked again every hour, told once
            r["orig_alerted"] = True
            alert("swap_proof_original", nid, why=why + "; the original stays")
        if v == "bad_spot":
            r["bad_n"] = r.get("bad_n", 0) + 1
            if r["bad_n"] >= BAD_SPOT_TRIES:
                return undo(why)
            r.update(next=now + LATER_S, why=why)
        else:
            r.update(a=now if v == "ok" else None, next=now + (0 if v == "ok" else LATER_S), why=why)
    else:
        v = _stat(d, new)
        if v == "ok":
            r.update(b=now, missing=None, partial=None, next=0)
        elif v == "gone":
            if not r.get("missing"):
                r.update(missing=now, next=now + STILL_MISSING_S)
                alert("swap_proof_missing", nid, why="articles of the new file are on no provider; the original stays")
            else:
                return undo("articles of the new file are still on no provider")
        else:
            r["next"] = now + LATER_S
            if v == "partial" and not r.get("partial"):  # a provider lacks some: kept, asked again
                r["partial"] = now
                alert("swap_proof_partial", nid, why="a provider lacks articles of the new file; the original stays")
    put(db, nid, r)
    return "done"
