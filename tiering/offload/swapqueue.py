"""The approved movie swaps, worked through by the service itself (`Runner.run_forever`).

`/state/swap-queue/plan.json` (read again every round): {"gb_per_day": N, "movies": [{"radarr", "movie", "row",
"size" (ours), "kept" (bytes kept after the swap), "tag": "remux" or null, "releases": [[name, bytes], ...]}]}.
Only a listed movie is touched. Each movie gets a record in kv (`swap_queue`, also in status.json): `ready`,
`waits` (asked again soon, no try), `no`, `done`, `check` (imported, not as expected).
A CHECK reads no movie data (the guards of the one-shot jobs this replaces, up to `born.main --dry-run`); a
SWAP is the same check again, then the booking of the day's bytes (`swap_bytes`) and the import.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time

from . import state as st

log = logging.getLogger(__name__)

BASE = "/state/swap-queue"
KEY = "swap_queue"
LEDGER = "swap_bytes"
SEARCHED = "swap_searches"  # timestamps of the checks that searched
HALT = "swap_queue_halt"
GB = 1e9
GOOD_S = 7 * 86400  # a result stays good this long
WAITS_S = 3600  # before the search was spent: torrent, viewer, Plex, Deluge, a paused site
AFTER_S = 20 * 3600  # a failure after the search was spent (dead link, 429, missing field)
SEARCHES = 60  # checks that search, per rolling 24 h; a swap's re-check may go on to twice that
OUTAGE_AFTER = 3  # outage results in a row (different movies) pause the checks
TRY_GAP_S = 20 * 3600
TRIES = 3
HALT_AFTER = 3  # failed imports in a row (different movies)
IDLE_S = 60.0
LISTINGS = 3
DISK1 = "/mnt/disk1/"
LATER_S = 3600  # a swap that was deferred, a quality that was not set
QUALITY_TRIES = 3


def norm(s) -> str:
    return "".join(ch for ch in (s or "").lower() if ch.isalnum())


class Live:
    """The service's real questions; built when a plan first has movies. Tests put a fake in its place."""

    def __init__(self, cfg, db):
        from . import notify, paths, register, runner
        self.cfg, self.db, self.pairs = cfg, db, paths.parse_path_map(os.environ.get("TIERING_ARR_PATH_MAP") or "")
        self.radarrs = register.clients_from_env(os.environ, timeout=300)[0]
        self.gate = runner._http_gate(cfg)  # "free" = no torrent has its data at this path, no answer = "wait"
        self.nz = os.environ.get("TIERING_NEWZNAB_STATE") or os.path.join(os.path.dirname(cfg.db), "newznab_state.json")
        self.tmp = tempfile.mkdtemp(prefix="swapq-")
        self._notify = lambda i: notify.notify_from_env(env=os.environ, radarrs=[self.radarrs[i]], sonarrs=[])

    def movie(self, i, mid):
        """(movie, its tag labels in lower case); an empty movie = Radarr gave no answer"""
        c = self.radarrs[i]
        labels = {t["id"]: (t.get("label") or "").lower() for t in c.get("/api/v3/tag") or []}
        m = c.get(f"/api/v3/movie/{mid}")
        return m, {labels.get(t) for t in (m or {}).get("tags") or []}

    def row_of(self, f):
        from . import register
        return self.db.execute("select * from files where lib_path=?", (register.map_path(f["path"], self.pairs),)).fetchone()

    def test_row(self, row):
        from . import runner
        # the test's own mark only: a test's kept copy stays on record for weeks after it
        return runner._test_hold(row["id"]) or not row["lib_path"].lower().endswith(".mkv")

    def shared(self, row) -> str:
        from . import ops, paths
        for p in paths.disk_paths(row["lib_path"], self.cfg.path_map):
            if not os.path.lexists(p):
                continue
            if not os.path.islink(p) and ops.scan_open_holders(p, ignore_comm=()):
                return "the file is open right now"  # the swap would refuse it: a try lost for nothing
            g = self.gate(p)
            return "" if g == "free" else f"a torrent seeds from this very file, or Deluge did not answer ({g})"
        return "the file was not found on a disk"

    def multi(self, row) -> str:
        """A file on disk1 with more than one name (a torrent or a download shares it) is left out."""
        from . import paths
        for p in paths.disk_paths(row["lib_path"], self.cfg.path_map):
            try:
                n = os.lstat(p).st_nlink
            except OSError:
                continue
            if n != 1 and p.startswith(DISK1) and not os.path.islink(p):
                return f"on disk1 with {n} names (a torrent or a download shares it): left out"
        return ""

    def idle(self, row) -> bool:
        from . import slowpull
        return slowpull._plex_idle(dict(row))  # True only when Plex answered and nobody plays the file

    def paused(self) -> bool:  # a search site is on its limit pause; a state file that cannot be read counts as paused
        try:
            with open(self.nz) as f:
                return any(float(t) > time.time() for t in (json.load(f).get("dropped") or {}).values())
        except FileNotFoundError:
            return False  # never written: no site was ever dropped
        except (OSError, ValueError, TypeError, AttributeError):
            return True

    def listed(self, i, m):
        from . import born_batch
        return born_batch._listed(self.radarrs[i], m)

    def dry(self, i, m, r, raw):
        """(args, rc of the dry run); rc "unchecked" = the articles could not be checked (an outage, not a verdict);
        args None = the listing is refused before that."""
        from . import born
        if born.reject(raw):
            return None, 1
        nzb = os.path.join(self.tmp, f"{m['id']}.nzb")
        side = nzb[:-4] + ".json"
        with open(nzb, "wb") as f:
            f.write(raw)
        with open(side, "w") as f:
            json.dump({"quality": r["quality"], "releaseGroup": r.get("releaseGroup"), "sceneName": r["title"]}, f)
        args = ["--nzb", nzb, "--movie-id", str(m["id"]), "--radarr", str(i), "--release-json", side]
        seen = []

        class H(logging.Handler):
            def emit(self, rec):
                seen.append(rec.getMessage())
        h = H()
        old = born.log.level
        born.log.addHandler(h)  # born.py:94 gives the reason only in its log (at INFO)
        born.log.setLevel(logging.INFO)
        try:
            rc = born.main(args + ["--dry-run"], deps=self.deps(i, row=None), radarrs=self.radarrs)
        finally:
            born.log.removeHandler(h)
            born.log.setLevel(old)
        return args, ("unchecked" if rc == 1 and any("articles unchecked" in x for x in seen) else rc)

    def drop(self, args):  # the saved NZB and its sidecar
        for p in (args[1], args[-1]) if args else ():
            try:
                os.remove(p)
            except OSError:
                pass

    def deps(self, i, row):
        from . import wiring
        d = wiring.substitute_deps(self.cfg)
        d.notify = self._notify(i)
        d.plex_idle = (lambda: self.idle(row)) if row is not None else None
        d.swap_day_bytes = None  # booked by the queue, with what is really downloaded
        return d

    def fetch(self, r):
        from . import born_batch
        return born_batch._fetch(r["downloadUrl"], r.get("guid"))

    def run(self, i, args, row):
        """born.main's rc; "later" for a deferral that is no failure (file open, Plex, the runner stopping), "unread"
        when the release could not be read (AltMount, a provider): a try, no halt."""
        from . import born, ops, substitute as sub
        seen = []

        class H(logging.Handler):
            def emit(self, rec):
                seen.append(rec.getMessage())
        h, old = H(), born.log.level
        born.log.addHandler(h)
        born.log.setLevel(logging.INFO)
        try:
            rc = born.main(args, deps=self.deps(i, row), radarrs=self.radarrs)
        finally:
            born.log.removeHandler(h)
            born.log.setLevel(old)
        if rc != 1:
            return rc
        said = lambda ws: any(w in x for x in seen for w in ws)  # noqa: E731
        if said(("cannot be imported or read", "a stretch cannot be read")):  # also "the new release cannot be ..."
            return "unread"  # a try, but not a broken import
        return "later" if said((sub.LOCAL_OPEN, sub.READS_SPENT, sub.STOPPED, ops._BUSY)) else rc

    def torrents(self):
        """Deluge's status of every torrent, asked by the service itself."""
        from . import torrent
        return torrent.Deluge(torrent.load_cfg())._call("core.get_torrents_status", {}, ["label", "save_path", "seeding_time", "files"])

    def relabel(self, h) -> bool:
        import urllib.parse
        import urllib.request
        api = os.environ.get("TIERING_API", "").rstrip("/")
        if not api:
            return False
        q = urllib.parse.urlencode({"hash": h, "label": "superseded"})
        with urllib.request.urlopen(urllib.request.Request(f"{api}/torrent-relabel?{q}", data=b"", method="POST"), timeout=30) as r:
            return r.status == 200

    def proof_deps(self):
        from . import qualify, slowpull, wiring
        if getattr(self, "_pd", None):
            return self._pd
        d = self._pd = wiring.substitute_deps(self.cfg)
        c = wiring.clients(dict(os.environ))
        providers = qualify.present((("secondary", c.stat_secondary), ("primary", c.stat_primary)))
        d.stat_verdict = lambda path: stat_verdict(qualify.stat_detail(path, providers, {}))
        d.idle_of = lambda row: slowpull._plex_idle(dict(row))  # an undo waits while somebody plays it
        return d

    def quality_args(self, i, mid, new_row, q):
        """--quality-only for an import that is done: the new row's own NZB, the release fields kept in the record."""
        side = os.path.join(self.tmp, f"{mid}-quality.json")
        with open(side, "w") as f:
            json.dump(q["json"], f)
        return ["--nzb", new_row["nzb_path"], "--movie-id", str(mid), "--radarr", str(i), "--release-json", side, "--quality-only"]

    def refused(self, rid, since):  # the import said this release can never be rebuilt
        return any("cannot be rebuilt" in e[0] or "not .mkv" in e[0] for e in self.db.execute(
            "select detail from events where id=? and kind='substitute_failed' and ts>=?", (rid, since - 1)))


def stat_verdict(detail: dict) -> str:
    """qualify.stat_detail -> "ok" (every provider has every article), "gone" (an article is on no provider: the
    ones every provider lacks), "partial" (some lack some) or "unchecked" (a provider was not asked)."""
    if not detail or any(v.get("status") == "unchecked" or v.get("nzb_bad") for v in detail.values()):
        return "unchecked"
    if all(v.get("status") == "ok" for v in detail.values()):
        return "ok"
    sets = [set(v.get("missing_ids") or ()) for v in detail.values()]
    return "gone" if all(v.get("status") == "missing" for v in detail.values()) and set.intersection(*sets) else "partial"


def gate_ok() -> bool:
    """The promote job stamps the gate only when a format has all its tests PASS on the live code."""
    from . import classgate
    try:
        with open(classgate.ALLOWED) as f:
            return json.load(f).get("gate") == classgate.gate_tag()
    except (OSError, ValueError, AttributeError):
        return False


class Queue:
    def __init__(self, cfg, db, stop, alert, base=BASE, live=None, clock=time.time):
        self.cfg, self.db, self.stop, self.alert, self.base, self.live, self.clock = cfg, db, stop, alert, base, live, clock
        self.recs = st.kv_get(db, KEY, None) or {}
        self.halt = st.kv_get(db, HALT, None) or {}  # {"mt": plan mtime, "streak": [keys], "halted": bool}
        self.outage: list = []
        self.outage_until = 0.0
        self.bad_plan = None  # the mtime of a plan already alerted about

    # -- plan and records
    def plan(self):
        """The listed movies by key, the day's byte limit, the plan's mtime; ({}, 0, None) for no plan or a
        malformed one (one alert)."""
        p, mt = os.path.join(self.base, "plan.json"), None
        try:
            mt = os.stat(p).st_mtime
            with open(p) as f:
                raw = json.load(f)
            cap = float(raw["gb_per_day"]) * GB
            movies = {f"{m['radarr']}-{m['movie']}": m for m in raw["movies"]}
            for m in movies.values():
                m["row"], m["size"], m["kept"], m["releases"], m["tag"]  # noqa: B018  # KeyError = malformed
            return movies, cap, mt
        except FileNotFoundError:
            return {}, 0, None
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            if self.bad_plan != mt:
                self.bad_plan = mt
                self.alert("swap_queue_plan", "plan", why="the plan file cannot be read")
            return {}, 0, None

    def put(self, key, **kw):
        r = self.recs.setdefault(key, {"state": "waits", "why": "", "release": None, "gb": 0, "checked": 0, "tries": 0, "next": 0})
        r.update(kw)
        st.kv_set(self.db, KEY, self.recs)
        try:
            tmp = os.path.join(self.base, "status.json.tmp")
            with open(tmp, "w") as f:
                json.dump(self.recs, f)
            os.replace(tmp, os.path.join(self.base, "status.json"))
        except OSError as e:
            log.warning("swapqueue: status not written (%s)", type(e).__name__)

    def spent(self):
        return sum(x[1] for x in st.kv_get(self.db, LEDGER, []) or [] if x[0] > self.clock() - 86400)

    def book(self, n, cap) -> bool:  # as substitute._swap_room, but with what is really downloaded
        fits = []

        def add(cur):
            rows = [x for x in cur or [] if x[0] > self.clock() - 86400]
            if sum(x[1] for x in rows) + n <= cap:
                fits.append(1)
                rows.append([self.clock(), n])
            return rows
        st.kv_update(self.db, LEDGER, add)
        return bool(fits)

    def unbook(self, t0, n) -> None:
        """Give back a booking whose download did not happen (the newest one of that size since t0)."""
        def drop(cur):
            rows = list(cur or [])
            for k in range(len(rows) - 1, -1, -1):
                if rows[k][1] == n and rows[k][0] >= t0:
                    del rows[k]
                    break
            return rows
        st.kv_update(self.db, LEDGER, drop)

    def search(self, force) -> bool:
        """Spend one of the day's searches; False when they are used up (a swap's re-check is never blocked)."""
        fits = []

        def add(cur):
            rows = [t for t in cur or [] if t > self.clock() - 86400]
            if force or len(rows) < SEARCHES:
                fits.append(1)
                rows.append(self.clock())
            return rows
        st.kv_update(self.db, SEARCHED, add)
        return bool(fits)

    # -- the check
    def check(self, key, e, force=False):
        """(state, why, pick, seconds the result is good). pick = what a swap needs:
        (release listing, args, bytes to book, movie, radarr index, row)."""
        L, i = self.live, e["radarr"]
        searched = False
        try:
            if L.paused():
                return "waits", "a search site is on its limit pause", None, WAITS_S
            m, tags = L.movie(i, e["movie"])
            if not m:
                return "outage", "Radarr gave an empty answer", None, WAITS_S
            rec = self.recs.get(key) or {}
            if rec.get("tried") and (m.get("movieFile")):  # a swap that was started: did it finish unrecorded?
                n = L.row_of(m["movieFile"])
                if n and n["state"] == "offloaded" and n["id"] != e["row"]:
                    return "check", "swapped, but the result was not recorded", None, GOOD_S
            if rec.get("tries", 0) >= TRIES:
                return "check", f"{TRIES} tries failed", None, GOOD_S
            if (e["tag"] == "remux") != ("remux" in tags):  # asked again: changing the tag stops the swap
                return "no", "the tag is not as planned", None, GOOD_S
            if not m.get("hasFile") or (m.get("movieFile") or {}).get("size") != e["size"]:
                return "no", "not the file on the plan any more", None, GOOD_S
            row = L.row_of(m["movieFile"])
            if not row or row["state"] not in ("whole", "offloaded"):
                return "no", f"row state {row and row['state']}", None, GOOD_S
            if row["id"] != e["row"]:
                return "no", "another row", None, GOOD_S
            if L.test_row(row):
                return "no", "test row or no .mkv", None, GOOD_S
            why = L.multi(row)
            if why:
                return "no", why, None, GOOD_S  # in status.json
            why = L.shared(row)
            if why:
                return "waits", why, None, WAITS_S
            if not L.idle(row):
                return "waits", "somebody watches it, or Plex did not answer", None, WAITS_S
            if not self.search(force):
                return "waits", "the day's searches are used up", None, WAITS_S
            searched = True  # from here a failure costs 20 h
            listed = L.listed(i, m)
            if not listed:  # every movie on the plan had listings: Radarr's search sites may be away
                return "outage", "the search gave nothing at all", None, AFTER_S
            got = [r for rel, size in e["releases"] for r in [x for x in listed if norm(x.get("title")) == norm(rel)
                   and abs((x.get("size") or 0) - size) < 0.5 * GB][:2]]
            got = list({r["downloadUrl"]: r for r in got}.values())
            if not got:
                return "no", "the release is not listed", None, GOOD_S
            dead, failed = set(rec.get("refused") or []), rec.get("failed") or []
            got.sort(key=lambda r: failed.index(norm(r["title"])) if norm(r["title"]) in failed else -1)  # one that failed last
            err = unchecked = False
            for r in got:  # at most two of each named release
                if norm(r["title"]) in dead:
                    continue
                args = None
                try:
                    if (L.row_of(m["movieFile"]) or {"id": 0})["id"] != e["row"]:
                        return "no", "the row changed", None, GOOD_S
                    args, rc = L.dry(i, m, r, L.fetch(r))
                    if args is None:
                        continue  # the listing is refused
                    if rc == "unchecked":
                        unchecked = True
                    elif rc == 2:
                        return "waits", "settings or lookup", None, AFTER_S
                    elif rc == 0:
                        return "ready", "", (r, args, int(max(e["kept"], r["size"] * 0.2)), m, i, row), GOOD_S
                except Exception as x:  # noqa: BLE001  # the type only: a message can hold a URL
                    err = True
                    log.info("swapqueue: %s: listing failed (%s)", key, type(x).__name__)
                L.drop(args)
            if unchecked:  # never "no": the providers may be away
                return "outage", "the articles could not be checked", None, WAITS_S
            if err:
                return "outage", "a listing could not be used", None, AFTER_S
            return "no", "no usable release", None, GOOD_S
        except Exception as x:  # noqa: BLE001
            return "outage", f"no answer ({type(x).__name__})", None, AFTER_S if searched else WAITS_S

    def record_check(self, key, e, force=False):
        state, why, pick, ttl = self.check(key, e, force)
        if state == "outage":  # three in a row, different movies: the checks rest for an hour
            self.outage = [*(k for k in self.outage if k != key), key]
            if len(self.outage) >= OUTAGE_AFTER:
                self.outage_until, self.outage = self.clock() + WAITS_S, []
            state = "waits"
        elif state in ("ready", "no", "check"):
            self.outage = []
        r = pick[0] if pick else None
        self.put(key, state=state, why=why, release=r and r["title"], gb=pick[2] / GB if pick else 0,
                 checked=self.clock(), next=self.clock() + ttl)
        return state, pick

    def due(self, key):
        r = self.recs.get(key)
        return not r or (r["state"] not in ("done", "check") and (self.clock() >= r.get("next", 0) or r.get("tries", 0) >= TRIES))

    # -- the swap
    def tryable(self, key):
        r = self.recs.get(key) or {}
        return r.get("state") == "ready" and r.get("tries", 0) < TRIES and self.clock() - r.get("tried", 0) >= TRY_GAP_S

    def save_halt(self):
        st.kv_set(self.db, HALT, self.halt)

    def sync_halt(self, mt):
        if self.halt.get("mt") != mt:  # a changed plan starts again, and the streak with it
            self.halt = {"mt": mt, "streak": [], "halted": False}
            self.save_halt()

    def stop_swaps(self, why):
        self.halt["halted"] = True
        self.save_halt()
        self.alert("swap_queue_halt", "queue", why=why)

    def swap(self, movies, cap, mt):
        """Swap the next ready movie if its bytes fit. "swapped" (an import went through), "checked" (the thread
        idles: only a re-check, or an import that did not), or None."""
        self.sync_halt(mt)
        if self.halt["halted"]:
            return None
        key = next((k for k in movies if self.tryable(k)), None)
        if key is None or not gate_ok():
            return None
        e = movies[key]
        if self.spent() + int(self.recs[key]["gb"] * GB + 0.5) > cap:
            return None  # not a smaller one out of order
        if sum(t > self.clock() - 86400 for t in st.kv_get(self.db, SEARCHED, []) or []) >= 2 * SEARCHES:
            return None  # the ready ones stay ready
        state, pick = self.record_check(key, e, force=True)  # right before the swap
        if state != "ready" or self.stop.is_set():
            return "checked"
        try:
            ok = self.import_(key, e, cap, pick, mt)
        finally:
            self.live.drop(pick[1])
        if ok is None:
            return "checked"  # refused, deferred, the limit, a stop or a changed plan: not a failure, not a success
        h = self.halt
        if ok:
            h["streak"] = []
        else:  # only a broken import counts
            h["streak"] = [*(k for k in h["streak"] if k != key), key]
            if len(h["streak"]) >= HALT_AFTER:
                self.stop_swaps(f"{HALT_AFTER} failed imports in a row, swapping is stopped")
        self.save_halt()
        return "swapped" if ok else "checked"

    def import_(self, key, e, cap, pick, mt):
        """True: imported. False: a broken import. None: not a failure (not started, deferred, refused)."""
        L = self.live
        for _ in range(LISTINGS):
            r, args, need, m, i, row = pick
            now = self.plan()
            if self.stop.is_set() or now[2] != mt or now[0].get(key) != e:  # before EVERY booking
                return None
            t0 = self.clock()
            if not self.book(need, cap):
                return None
            tries = self.recs[key].get("tries", 0) + 1
            q = {"json": {"quality": r["quality"], "releaseGroup": r.get("releaseGroup"), "sceneName": r["title"]},
                 "old": row["id"], "n": 0, "next": 0}
            self.put(key, tries=tries, tried=t0, q=q)  # noted first: a kill counts as a try, and the quality is still to set
            try:
                rc = L.run(i, args, row)
            except Exception as x:  # noqa: BLE001  # the type only
                rc = type(x).__name__
            if rc == "later":  # later again: no try, and nothing downloaded to count
                self.unbook(t0, need)
                self.put(key, tries=tries - 1, tried=0, q=None, why="deferred: the file is open, or Plex or AltMount did not answer")
                return None
            if rc == "unread":  # a try (the 20 h gap), the bytes back, no halt
                self.unbook(t0, need)
                n = self.recs[key].get("unread", 0) + 1
                failed = [x for x in self.recs[key].get("failed", []) if x != norm(r["title"])]
                self.put(key, q=None, why="the release could not be read (AltMount or a provider did not answer)",
                         unread=n % 2, failed=[*failed, norm(r["title"])] if n >= 2 else failed)  # twice: the other listings next
                return None
            if rc == 1 and L.refused(row["id"], t0):  # never again, and not a try
                self.unbook(t0, need)
                self.put(key, tries=tries - 1, q=None, refused=[*self.recs[key].get("refused", []), norm(r["title"])])
                state, why, pick, ttl = self.check(key, e, force=True)
                if state != "ready":  # this movie is marked; the queue goes on
                    self.put(key, state=state if state != "outage" else "waits", why=why, next=self.clock() + ttl)
                    return None
                continue
            if rc in (0, 3):
                break
            failed = [x for x in self.recs[key].get("failed", []) if x != norm(r["title"])]
            self.put(key, why=f"import rc {rc}", q=None, failed=[*failed, norm(r["title"])])  # the next try takes the next listing
            return False
        else:
            return False
        if rc == 0 or not L.run(i, args + ["--quality-only"], row):
            self.put(key, q=None)
        else:  # imported, Radarr's quality not set: tried again later (quality_step), an alert after three tries
            self.put(key, q={**q, "n": 1, "next": self.clock() + LATER_S})
        try:
            n = L.row_of(L.movie(i, e["movie"])[0].get("movieFile") or m["movieFile"])
        except Exception as x:  # noqa: BLE001
            self.put(key, state="check", why=f"imported, but Radarr gave no answer ({type(x).__name__})")
            return True
        good = bool(n) and n["state"] == "offloaded" and n["id"] != row["id"]
        self.put(key, state="done" if good else "check", why="" if good else "imported, but the result is not as expected")
        return good

    def proof_status(self, movies):
        """Where a swap's torrent stands, in status.json beside the movie."""
        from . import substitute as sub, swapproof
        for key, e in movies.items():
            for nid, u in sub.undo_all(self.db).items():
                if u.get("old") == e["row"]:
                    r = swapproof.get(self.db, nid)
                    t = "relabelled" if r.get("torrent") else r.get("torrent_why")
                    if t != self.recs.get(key, {}).get("torrent"):
                        self.put(key, torrent=t)

    def quality_step(self):
        """An import that is done but whose quality Radarr does not have (rc 3, or a restart inside the step):
        again every hour, an alert after QUALITY_TRIES. True when it ran one."""
        L = self.live
        for key, r in self.recs.items():
            q = r.get("q")
            if not q or q["next"] > self.clock():
                continue
            i, mid = (int(x) for x in key.split("-"))
            try:
                m = L.movie(i, mid)[0]
                n = L.row_of(m["movieFile"]) if m and m.get("movieFile") else None
                if not n or n["state"] != "offloaded" or n["id"] == q["old"]:
                    self.put(key, q=None)  # the import did not happen: nothing to set
                    continue
                rc = L.run(i, L.quality_args(i, mid, n, q), None)
            except Exception as x:  # noqa: BLE001
                rc = type(x).__name__
            if rc == 0:
                self.put(key, q=None)
                return True
            q = {**q, "n": q["n"] + 1, "next": self.clock() + LATER_S}
            if q["n"] >= QUALITY_TRIES and not q.get("alerted"):
                q["alerted"] = True
                self.alert("swap_queue_quality", key, why="Radarr's quality is still not set after three tries")
            self.put(key, q=q)
            return True
        return False

    # -- one round
    def round(self) -> bool:
        """True when it did work worth going on with at once (an import); False: the thread idles."""
        movies, cap, mt = self.plan()
        from . import ops, substitute as sub, swapproof
        if self.stop.is_set() or not (movies or sub.undo_all(self.db)):  # a hold still waits for its proof without a plan
            return False
        if self.live is None:
            self.live = Live(self.cfg, self.db)
        if ops.mover_running():
            return False  # the movers' hours come first
        if movies:
            self.sync_halt(mt)
        proof = sub.undo_all(self.db) and swapproof.sweep(
            self.db, self.live.proof_deps(), lambda n: self.book(n, cap or float("inf")), self.alert, self.clock(),
            stop=self.stop, torrents=self.live.torrents, relabel=self.live.relabel, pairs=getattr(self.cfg, "gate_path_map", ()))
        if movies:
            self.proof_status(movies)
        if proof == "failed" and movies:  # the new file did not play: undone, and nothing more is swapped
            self.stop_swaps("a swap failed its proof and was undone, swapping is stopped")
        if proof or not movies or self.quality_step():
            return False
        if self.clock() < self.outage_until:
            return False  # no swap either: its re-check would turn a ready one into a waiting one
        did = self.swap(movies, cap, mt)
        if did or self.stop.is_set():
            return did == "swapped"
        todo = sorted((k for k in movies if self.due(k)), key=lambda k: self.recs.get(k, {}).get("checked", 0))
        if todo:
            state, pick = self.record_check(todo[0], movies[todo[0]])
            if pick:
                self.live.drop(pick[1])
        return False


def forever(cfg, stop) -> None:
    """The service thread (`Runner.run_forever`): no plan, no work, no clients."""
    from . import runner
    q = None
    while not stop.is_set():
        try:
            if q is None:
                q = Queue(cfg, st.open_db(cfg.db), stop, lambda kind, id, **kw: runner.raise_alert(cfg, time.time(), kind, id, **kw))
            if q.round():
                continue
        except Exception as e:  # noqa: BLE001  # the thread comes back; the type only, a message can hold a URL
            log.error("swapqueue: round failed: %s", type(e).__name__)
        stop.wait(IDLE_S)
