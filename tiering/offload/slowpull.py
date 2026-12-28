"""Slow whole-file replacement of a few movies the owner approved, at a fixed byte rate.

`/state/slow-swap/plan.json` = {"mbit": 1, "rows": [row id, ...]} names the rows and their order and is read
again on every round, so the rate, the order and the removal of a row take effect without a deploy. No plan: the
thread sleeps. Per row the lead's check job leaves `<id>.nzb` and `<id>.json` (movie, radarr, size, quality...)
beside it. Only a listed row is ever touched, one movie at a time.

What a range read makes AltMount fetch is not documented in this repo: `WebDavReader.read_range` is one GET with a
Range header on a fresh connection, answered 206, and AltMount decodes whole articles (a missing one is zero-filled,
384-768 KB: `substitute.ZERO_RUN`). Nothing here says whether it reads ahead or caches beyond the range, so the
ranges are `STEP` (1 MiB, about one article and a half), one at a time on one connection, paced by a schedule
(`Pace`), and the lead measures the wire rate live. A schedule that falls 30 s behind is moved up, never caught up.

1. Staging: `<L>.slowpull-tmp` beside L (same disk; no media extension, so Plex, Radarr, the mover and the scans
   ignore it, and not `.restore-tmp`, which `ops._drop_restore_leftovers` removes after a promote). The row's db
   record `slowpull:<id>` holds the bytes safely on disk, the sha256 state and the identity of L at the start: a
   restart, a deploy or an AltMount restart goes on from there. A vanished import is imported again from the
   NZB, and the last piece already on disk is read from it and compared before a byte is added.
2. Done: size, no zero run, `refusal` (what the old file has and the new lacks); else the staging file is removed and
   the reason is logged, in the status file and alerted.
3. The swap, under the id lock and only when nobody has L open or plays it and the row is still the same whole
   file: RENAME_EXCHANGE of the staging file and L (L never is missing), then the old file moves to
   `<stub root>/<id>.held` (`substitute.HOLD`; the UNDO record makes `substitute.prune_holds` remove it after the
   grace days, only when it is that inode). A journal record lets `finish` complete or undo a swap after a crash
   at any step. The row stays `whole`; its proof is this NZB and its sha256.
4. `python -m offload.slowpull --undo ID` puts the held file back.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import stat
import sys
import time

from . import ops, probe as probe_mod, sha256resume, state as st, substitute as sub

log = logging.getLogger("tiering.slowpull")

BASE = "/state/slow-swap"
STAGE = ".slowpull-tmp"
STEP = 1 << 20
VERIFY = 256 * 1024  # the piece re-read from a new import to prove it is the file on disk
CKPT = 8 << 20  # bytes between an fsync and the note of how far the file is safe
LAG_S = 30.0  # a schedule this far behind is moved up, so a stall is never made up in a burst
PLAN_EVERY_S = 30.0
IDLE_S = 60.0
STUCK_S = 86400.0
REC = "slowpull"
JRN = "slowpull_swap"
RATE_B = 125000  # 1 Mbit/s


class Refuse(Exception):
    """The release cannot replace the file; nothing a later try changes."""


class Wait(Exception):
    """Not now; the same try again later."""


def _ino(p):
    try:
        s = os.lstat(p)
        return s.st_ino if stat.S_ISREG(s.st_mode) else None
    except OSError:
        return None


def _ident(s) -> dict:
    return {"dev": s.st_dev, "ino": s.st_ino, "size": s.st_size, "mtime_ns": s.st_mtime_ns}


class Pace:
    """`due()` seconds until the next read may start so that the bytes sent stay at `rate` per second."""

    def __init__(self, rate, clock):
        self.rate, self.clock = float(rate), clock
        self.t0, self.sent = clock(), 0

    def due(self) -> float:
        d = self.t0 + self.sent / self.rate - self.clock()
        if d < -LAG_S:
            self.t0 = self.clock() - self.sent / self.rate
            return 0.0
        return d


def refusal(own: dict, new: dict, d) -> str | None:
    """Why `new` must not replace `own` (probe results), or None. Only what the owner's approval does not cover:
    English sound, English subtitles, HDR and Dolby Vision, sound channels, Atmos, picture size, bit depth, run time. A
    lost non-English sound or subtitle track is fine. Uses substitute's helpers where they fit (`same_cut` also
    demands every subtitle language and the same first language, more than was approved)."""
    a, b = own.get("duration_s"), new.get("duration_s")
    if not b or not a:
        return "a run time cannot be read, so the same cut cannot be proved"
    if abs(a - b) > max(d.runtime_tol_s, a * d.runtime_tol_frac):
        return f"another cut: its run time differs by {int(abs(a - b))} s"
    bad = sub.hdr_kept(own.get("hdr"), new.get("hdr"))
    if bad:
        return bad
    ra = own.get("res") or probe_mod.res_class(own.get("width"), own.get("height"))
    rb = new.get("res") or probe_mod.res_class(new.get("width"), new.get("height"))
    if ra and (not rb or rb < ra):  # the class of width and height together: a cropped scope picture is of its width's
        return f"a smaller picture: class {rb or '?'} against our {ra}"
    if own.get("bit_depth") and (not new.get("bit_depth") or new["bit_depth"] < own["bit_depth"]):
        return f"a lower bit depth: {new.get('bit_depth') or '?'} against our {own['bit_depth']}"
    if not new.get("audio"):
        return "no sound track was found in it"
    own, new = sub.assume_lang(own, new)
    bad = sub.audio_covered(sub._tracks(sub.english_bar(own)), sub._tracks(new)) or sub.objects_kept(own, new)
    if bad:
        return bad
    if sub.ENG in (own.get("subs") or []) and sub.ENG not in (new.get("subs") or []):
        return "it has no English subtitles, ours has"
    if sub.ENG in (own.get("subs_forced") or []) and sub.ENG not in (new.get("subs_forced") or []):
        return "it lacks the forced English subtitles ours has"
    return None


def _plex_idle(row) -> bool:
    """As runner._plex_idle: only an answered Plex with no session on the file is "nobody"."""
    try:
        from . import switch_live
        return not switch_live.find_sessions(switch_live.Plex(), row.get("lib_path"))
    except Exception as e:  # noqa: BLE001
        log.info("%s: Plex not answered (%s); waiting", row.get("id"), type(e).__name__)
        return False


def finish(db, j) -> str | None:
    """Complete (or find undone) the exchange journaled in `j`, each step safe to run again: `lib` must hold
    inode `want`, the other name then holds `gone` and goes to `to` (or is removed), the row and the records are
    written. None when finished, else why not (the journal stays and is tried at the next round)."""
    lib, tmp = j["lib"], j["tmp"]
    here = _ino(lib)
    if here == j["want"]:
        if _ino(tmp) == j["gone"]:
            if j.get("to"):
                os.rename(tmp, j["to"])
            else:
                os.unlink(tmp)
            for dr in {os.path.dirname(lib), os.path.dirname(j.get("to") or tmp)}:
                ops._fsync_dir(dr)
    elif here != j["gone"]:
        return "L is neither of the two files; nothing was finished"
    else:
        sub._del(db, JRN, j["id"])  # the exchange never happened: L is still the old file
        return None
    if not st.update_if(db, j["id"], "whole", **j["row"]):
        return "the row is not whole; its record was not written"
    if j.get("undo"):
        sub._put(db, sub.UNDO_KEY, j["id"], j["undo"])
        if j.get("arr"):
            sub._put(db, sub.ARR_KEY, j["id"], j["arr"])
    else:
        sub._del(db, sub.UNDO_KEY, j["id"])
        sub._del(db, sub.ARR_KEY, j["id"])
    sub._del(db, JRN, j["id"])
    return None


class Puller:
    def __init__(self, db, d, stop, alert, base=BASE, radarrs=None, idle=None, clock=time.time):
        self.db, self.d, self.stop, self.alert = db, d, stop, alert
        self.base, self.radarrs, self.idle, self.clock = base, radarrs or [], idle or _plex_idle, clock
        self.planned = (0.0, [])
        self.read_at = None

    # ---- the plan, the records, the status file
    def plan(self, force=False):
        if not force and self.read_at is not None and self.clock() - self.read_at < PLAN_EVERY_S:
            return self.planned
        self.read_at = self.clock()
        try:
            with open(os.path.join(self.base, "plan.json")) as f:
                p = json.load(f)
            rate = float(p.get("mbit") or 0) * RATE_B
            rows = [str(x) for x in p.get("rows") or []]
            self.planned = (rate, rows) if rate > 0 else (0.0, [])
        except (OSError, ValueError, TypeError, AttributeError):
            self.planned = (0.0, [])
        return self.planned

    def rec(self, rid) -> dict:
        return st.kv_get(self.db, f"{REC}:{rid}", None) or {}

    def put(self, rid, rec) -> None:
        st.kv_set(self.db, f"{REC}:{rid}", rec)
        self.status()

    def status(self) -> None:
        rate, rows = self.planned
        out = {}
        for rid in rows:
            r = self.rec(rid)
            size = int(r.get("size") or 0)
            done = int(r.get("done") or 0)
            eta = self.clock() + (size - done) / rate if rate and size and r.get("state") == "pulling" else None
            waiting = not r.get("state") or (r.get("reason") and r["state"] not in ("done", "refused"))
            out[rid] = {"state": "waiting" if waiting else r["state"], "bytes_done": done, "size": size,
                        "percent": round(100.0 * done / size, 1) if size else 0.0,
                        "expected_finish": eta, "reason": r.get("reason")}
        try:
            tmp = os.path.join(self.base, "status.json.tmp")
            with open(tmp, "w") as f:
                json.dump({"updated": self.clock(), "mbit": rate / RATE_B, "rows": out}, f)
            os.replace(tmp, os.path.join(self.base, "status.json"))
        except OSError as e:
            log.warning("slowpull: status file not written (%s)", type(e).__name__)

    # ---- a round: finish journals, then work on the first row of the plan that is not finished
    def round(self) -> bool:
        """True when a row was worked on."""
        for rid, j in sub._all(self.db, JRN).items():
            why = finish(self.db, j)
            if why:
                log.error("%s: swap not finished: %s", rid, why)
            elif j.get("undo") and _ino(j["lib"]) == j["want"]:  # a swap a crash cut short, now complete
                self.done(rid, self.rec(rid), self.meta(rid))
        rate, rows = self.plan(force=True)
        self.status()
        for rid in rows:
            if self.rec(rid).get("state") not in ("done", "refused"):
                self.work(rid)
                return True
        return False

    def work(self, rid) -> None:
        rec = self.rec(rid)
        try:
            self._work(rid, rec)
            rec.pop("reason", None)
        except Refuse as e:
            return self.refuse(rid, rec, str(e))
        except Wait as e:
            rec["reason"] = str(e)
        except Exception as e:  # noqa: BLE001  # AltMount down, a read that failed: the same again later
            rec.update(reason=f"{type(e).__name__}: {e}"[:200], fails=int(rec.get("fails") or 0) + 1)
        self.stuck(rid, rec)
        self.put(rid, rec)
        if rec.get("reason"):
            self.stop.wait(min(IDLE_S * (1 + int(rec.get("fails") or 0)), 900.0))

    def stuck(self, rid, rec) -> None:
        now = self.clock()
        if not rec.get("reason"):
            rec.pop("wait_since", None)
            return
        rec.setdefault("wait_since", now)
        if now - rec["wait_since"] > STUCK_S and not rec.get("alerted"):
            rec["alerted"] = True
            self.alert("slowpull_stuck", rid, reason=rec.get("reason"), hours=int((now - rec["wait_since"]) // 3600))

    def refuse(self, rid, rec, why) -> None:
        if rec.get("lib") and not sub._all(self.db, JRN).get(rid):  # an open swap journal: that name may hold the old file
            sub._unlink_quiet(self.stage(rid, rec))
        rec.update(state="refused", reason=why)
        log.error("%s: slow replacement refused: %s", rid, why)
        self.alert("slowpull_refused", rid, reason=why)
        self.put(rid, rec)

    def stage(self, rid, rec) -> str:
        return rec["lib"] + STAGE

    # ---- one row
    def _work(self, rid, rec) -> None:
        base = os.path.join(self.base, rid)
        try:
            with open(base + ".json") as f:
                meta = json.load(f)
            with open(base + ".nzb", "rb") as f:
                raw = f.read()
        except (OSError, ValueError):
            raise Wait("its .json or .nzb is not readable") from None
        row = st.get(self.db, rid)
        if row is None or meta.get("row") != rid:
            raise Wait("the row is not known")
        lib, why = ops._resolve_lib(row["lib_path"], self.d.path_map)
        if why:
            raise Wait(why)
        if not rec.get("lib"):
            s = os.lstat(lib)  # the file the owner approved a replacement for: if it changes, refuse
            if meta.get("own_size") not in (None, s.st_size):
                raise Refuse("the library file is not the one the check looked at (size differs)")
            if row["state"] != "whole" or not stat.S_ISREG(s.st_mode) or s.st_nlink != 1:
                raise Wait("the row is not a whole, single regular file")
            rec.update(state="pulling", lib=lib, ident=_ident(s), size=int(meta["size"]), done=0, hstate=None,
                       zcarry=0, started=self.clock(), pct=0)
            log.info("%s: slow replacement started, %d bytes", rid, rec["size"])
        if int(meta["size"]) != rec["size"]:
            raise Refuse("the NZB's size changed")
        if rec["state"] == "ready":
            return self.swap(rid, rec, meta, raw)
        self.pull(rid, rec, meta, raw, lib)
        if rec["done"] >= rec["size"] and rec["state"] == "pulling":
            self.complete(rid, rec, raw)
            self.put(rid, rec)
            if rec["state"] == "ready":
                self.swap(rid, rec, meta, raw)

    def remote(self, rid, rec, raw, meta) -> str:
        """The import's path, imported again from the NZB when AltMount lost it."""
        remote = rec.get("remote")
        try:
            n = self.d.reader.size(remote) if remote else None
        except Exception as e:  # noqa: BLE001
            if "status 404" not in str(e):  # as lostcheck.ensure_remote: only a 404 means gone; a timeout is not a new import
                raise
            n = None
        if n is None:
            remote = self.d.importer.import_nzb(raw, meta.get("sceneName") or f"slowpull {rid[:8]}",
                                                want_size=rec["size"])
            n = self.d.reader.size(remote)
            rec["remote"] = remote
            rec["imports"] = int(rec.get("imports") or 0) + 1
            log.info("%s: imported (%d)", rid, rec["imports"])
        if int(n) != rec["size"]:
            raise Refuse("the import's size is not the NZB's size from the check")
        return remote

    def pull(self, rid, rec, meta, raw, lib) -> None:
        s = os.lstat(lib)
        if _ident(s) != rec["ident"]:
            raise Refuse("the library file changed since the replacement started")
        stage = self.stage(rid, rec)
        have = rec["done"]
        free = shutil.disk_usage(os.path.dirname(lib)).free
        if free < rec["size"] - have + ops.RESTORE_SPACE_MARGIN:
            raise Wait("the disk is too full for the new file beside the old one")
        ops._require_real_fs(os.path.dirname(lib))
        fd = os.open(stage, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.fstat(fd).st_size < have:
                have, rec["hstate"], rec["zcarry"] = 0, None, 0
            os.ftruncate(fd, have)  # what the last checkpoint made safe; later bytes were never noted
            h = sha256resume.new(bytes.fromhex(rec["hstate"]) if rec.get("hstate") else None)
            if have and (h is None or not rec.get("hstate")):  # no saved state (no libcrypto): hash what is on disk again
                h = sha256resume.new()
                for off in range(0, have, 8 << 20):
                    h.update(os.pread(fd, min(8 << 20, have - off), off))
            rec["done"] = have
            remote = self.remote(rid, rec, raw, meta)
            pace = Pace(self.plan()[0] or RATE_B, self.clock)
            if have:  # the new import must be the file on disk: its piece there is read and compared
                k = min(VERIFY, have)
                same = sub._read_piece(self.d.reader, remote, have - k, k, "piece already on disk") \
                    == os.pread(fd, k, have - k)
                pace.sent += k
                if not same:
                    raise Refuse("the import is another file than the part on disk")
            self.loop(rid, rec, fd, h, remote, pace)
        finally:
            os.close(fd)

    def loop(self, rid, rec, fd, h, remote, pace) -> None:
        rate0 = self.plan()[0]
        ck = rec["done"]

        def save():  # what is on disk, its hash state and the note of both, in one step
            nonlocal ck
            os.fsync(fd)
            state = h.state()
            rec.update(hstate=state.hex() if state else None, ts=self.clock())
            ck = rec["done"]
            self.put(rid, rec)

        try:
            while rec["done"] < rec["size"] and not self.stop.is_set():
                rate, rows = self.plan()
                if not rate or next((r for r in rows if self.rec(r).get("state") not in ("done", "refused")),
                                    None) != rid:
                    break  # the plan changed: the rate, the order or this row taken out
                if rate != rate0:
                    pace, rate0 = Pace(rate, self.clock), rate
                w = pace.due()
                if w > 0:
                    self.stop.wait(min(w, 1.0))
                    continue
                n = min(STEP, rec["size"] - rec["done"])
                piece = sub._read_piece(self.d.reader, remote, rec["done"], n, "new release")
                best, rec["zcarry"] = ops._scan_zeros(piece, rec.get("zcarry") or 0)
                if best >= sub.ZERO_RUN:
                    raise ops.OpsError(f"the new release holds missing segments at {rec['done']}")
                sub._pwrite_all(fd, piece, rec["done"])
                h.update(piece)
                pace.sent += n
                rec["done"] += n
                rec.pop("fails", None)
                if rec["done"] >= self.d.probe_len > rec["done"] - n and self.d.probe:
                    self.head_check(rid, rec, fd)  # a refusal now saves days of reading
                if rec["done"] - ck >= CKPT or rec["done"] >= rec["size"]:
                    save()
                pct = 100 * rec["done"] // rec["size"]
                if pct // 10 > rec["pct"] // 10:
                    log.info("%s: %d percent", rid, pct)
                rec["pct"] = pct
        finally:
            if rec["done"] > ck:
                try:
                    save()
                except BaseException:
                    rec["done"] = ck  # not made safe, and the hash state is the checkpoint's: read again from there
                    raise
        if rec["done"] >= rec["size"]:
            rec["sha256"] = h.hexdigest()

    def head_check(self, rid, rec, fd) -> None:
        own = sub.own_facts(st.get(self.db, rid), self.d)
        new = self.d.probe(os.pread(fd, self.d.probe_len, 0))
        why = refusal(own, new, self.d)
        if why:
            raise Refuse(why)

    def complete(self, rid, rec, raw) -> None:
        stage = self.stage(rid, rec)
        if os.stat(stage).st_size != rec["size"]:
            raise Refuse("the staged file's size is not the release's size")
        self.head_check_file(rid, stage)
        rec.update(state="ready")
        log.info("%s: all bytes read; ready to swap", rid)

    def head_check_file(self, rid, stage) -> None:
        fd = os.open(stage, os.O_RDONLY)
        try:
            self.head_check(rid, {}, fd)
        finally:
            os.close(fd)

    # ---- the swap
    def blocked(self, rid, rec, lib) -> str | None:
        """Why the swap waits now, None when nothing is in the way. Read under the id lock."""
        row = st.get(self.db, rid)
        if row is None or row["state"] != "whole" or row.get("step"):
            return "the row is not whole"
        if os.path.islink(lib):
            return "the row's file is not a plain file"
        if any(r.get("old") == rid or r.get("nid") == rid for r in sub.journal_all(self.db).values()):
            return "a release swap is open for it"
        if rid in sub.undo_all(self.db) or os.path.lexists(lib + ops.RESTORE_TMP_SUFFIX):
            return "an earlier swap, hold or restore of it is open"
        if self.d.open_holders and self.d.open_holders(lib):
            return sub.LOCAL_OPEN
        if not self.idle(row):
            return "it is being played, or Plex did not answer"
        return None

    def swap(self, rid, rec, meta, raw) -> None:
        lib, stage = rec["lib"], self.stage(rid, rec)
        if not ops.exchange_available():
            raise Wait("no atomic exchange on this system")
        u = sub.undo_all(self.db).get(rid) or {}
        if u.get("local") and "new_ino" in u and u.get("old_ino") == rec["ident"]["ino"] and u["new_ino"] == _ino(lib):
            return self.done(rid, rec, meta)  # swapped already: a stop came between the swap and the note of it
        if "nzb_path" not in rec:  # outside the lock: a STAT of every article
            rec["nzb_path"] = self.d.archive(raw, meta.get("sceneName") or rid)
            rec["stat_ok"] = self.d.stat_raw(raw) == "ok"
            self.put(rid, rec)
        root, why = ops._pick_stub_root(lib, None)
        if why:
            raise Wait(why)
        held = os.path.join(root, rid + sub.HOLD)
        with ops._id_lock(self.db, rid) as got:
            if not got:
                raise Wait(ops._BUSY)
            try:
                s = os.lstat(lib)
            except OSError:
                raise Wait("the library file cannot be read") from None
            if _ident(s) != rec["ident"]:
                raise Refuse("the library file changed since the replacement started")
            why = self.blocked(rid, rec, lib)
            if why is None and s.st_nlink != 1:
                why = "the library file has another link"
            if why is None and os.path.lexists(held):
                why = "the hold path is taken"
            if why:
                raise Wait(why)
            row, now = st.get(self.db, rid), self.clock()
            fd = os.open(stage, os.O_RDWR)
            try:  # the new file is made like the old one: owner, mode, times
                if os.geteuid() == 0:
                    os.fchown(fd, s.st_uid, s.st_gid)
                os.fchmod(fd, stat.S_IMODE(s.st_mode))
                os.utime(fd, ns=(s.st_mtime_ns, s.st_mtime_ns))
                os.fsync(fd)
                n = os.fstat(fd)
            finally:
                os.close(fd)
            fields = {"size": n.st_size, "mtime_ns": n.st_mtime_ns, "dev": n.st_dev, "ino": n.st_ino,
                      "sha256": rec["sha256"], "nzb_path": rec["nzb_path"], "remote_path": rec["remote"],
                      "nzb_path2": None, "twin_nzb_path": None, "twin_remote_path": None,
                      "restore_score": None, "restore_note": None, "head_b3": None, "tail_b3": None,
                      "head_len": None, "tail_len": None, "step": 0,
                      "release_name": meta.get("sceneName") or row.get("release_name"),
                      "last_check_ts": now if rec.get("stat_ok") else row.get("last_check_ts"),
                      "last_stat_ok_ts": now if rec.get("stat_ok") else row.get("last_stat_ok_ts")}
            before = {k: row.get(k) for k in fields}
            j = {"id": rid, "lib": lib, "tmp": stage, "to": held, "want": n.st_ino, "gone": s.st_ino,
                 "row": fields, "before": before,
                 "undo": {"old": rid, "lib": row["lib_path"], "new_lib": row["lib_path"], "local": True,
                          "nohash": True, "held": held, "old_ino": s.st_ino, "osize": s.st_size, "swapped": now,
                          "new_ino": n.st_ino, "before": before},
                 "arr": {"share": row["lib_path"], "size": n.st_size, "ts": now, "kind": "slowpull"}
                 if self.d.arr is not None else None}
            sub._put(self.db, JRN, rid, j)
            ops._exchange(stage, lib)
            why = finish(self.db, j)
        if why:
            raise Wait(why)
        self.done(rid, rec, meta)

    def done(self, rid, rec, meta) -> None:
        rec.update(state="done", reason=None, finished=self.clock())
        self.put(rid, rec)
        log.info("%s: replaced; the old file is held %s days", rid, sub.hold_grace_days())
        self.after(rid, meta)

    def meta(self, rid) -> dict:
        try:
            with open(os.path.join(self.base, rid + ".json")) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def after(self, rid, meta) -> None:
        """Radarr and Plex take the new file: the rescan, the Plex partial scan, then the release's quality."""
        try:
            if self.d.notify:
                self.d.notify(st.get(self.db, rid), st.get(self.db, rid)["lib_path"])
            if self.radarrs and meta.get("movie"):
                from . import born
                rel = {k: meta.get(k) for k in ("quality", "releaseGroup", "sceneName")}
                bad = born._set_quality(self.radarrs[int(meta.get("radarr") or 0)], int(meta["movie"]), rel,
                                        time.sleep, time.monotonic)
                if bad:
                    log.warning("%s: Radarr quality not set: %s", rid, bad)
        except Exception as e:  # noqa: BLE001  # the swap is done and safe; the arr settle (ARR_KEY) goes on
            log.warning("%s: arr or Plex not told (%s)", rid, type(e).__name__)


def open_rows(db, base=BASE) -> set:
    """Rows whose planned replacement is still to come: an offload changes the library file, and the pull is refused."""
    p = Puller(db, None, None, None, base)
    return {r for r in p.plan()[1] if p.rec(r).get("state") not in ("done", "refused")}


def undo(db, d, rid, idle=_plex_idle) -> str | None:
    """Put the held old file back. None when done, else why not. Only while the hold is there and is the file that
    was moved into it, and the new file in L is the one swapped in."""
    u = sub.undo_all(db).get(rid)
    if not u or not u.get("local") or u.get("nohash") is not True or "new_ino" not in u:
        return "no slow replacement of this row is held"
    if not sub._is(u["held"], None, u["old_ino"]):
        return "the held file is not the file that was moved there"
    with ops._id_lock(db, rid) as got:
        if not got:
            return ops._BUSY
        row = st.get(db, rid)
        lib, why = ops._resolve_lib(row["lib_path"], d.path_map) if row else (None, "no row")
        if why or row["state"] != "whole" or _ino(lib) != u["new_ino"]:
            return why or "L is not the file that was swapped in"
        if (d.open_holders and d.open_holders(lib)) or not idle(row):
            return "the file is open or being played"
        j = {"id": rid, "lib": lib, "tmp": u["held"], "to": None, "want": u["old_ino"], "gone": u["new_ino"],
             "row": u["before"], "undo": None}
        sub._put(db, JRN, rid, j)
        ops._exchange(u["held"], lib)
        why = finish(db, j)
    if not why and d.notify:
        try:
            d.notify(st.get(db, rid), row["lib_path"])
        except Exception as e:  # noqa: BLE001
            log.warning("%s: arr or Plex not told (%s)", rid, type(e).__name__)
    return why


def forever(cfg, stop) -> None:
    """The service thread (`Runner.run_forever`): no plan, no work, no clients."""
    from . import runner, wiring
    db, p, d = st.open_db(cfg.db), None, None
    while not stop.is_set():
        try:
            if p is None:
                p = Puller(db, None, stop, lambda kind, id, **kw: runner.raise_alert(cfg, time.time(), kind, id, **kw),
                           base=os.environ.get("SLOWPULL_DIR", BASE))
            if p.plan(force=True)[1] or sub._all(db, JRN):  # an open swap is finished whatever the plan says now
                if d is None:  # built on first use: a setting that is missing costs nothing without a plan
                    from . import register
                    d = p.d = wiring.substitute_deps(cfg)
                    p.radarrs = register.clients_from_env(os.environ)[0]
                if p.round():
                    continue
        except Exception as e:  # noqa: BLE001  # the thread comes back
            log.error("slowpull: round failed: %s: %s", type(e).__name__, e)
        stop.wait(IDLE_S)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="offload.slowpull", description=__doc__.split("\n")[0])
    ap.add_argument("--undo", metavar="ROW_ID", required=True, help="put the held old file back")
    args = ap.parse_args(sys.argv[1:] if argv is None else argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    from . import runner, wiring
    cfg = runner.Config.from_env()
    why = undo(st.open_db(cfg.db), wiring.substitute_deps(cfg, short_lived=True), args.undo)
    print(why or "undone")
    return 1 if why else 0


if __name__ == "__main__":
    sys.exit(main())
