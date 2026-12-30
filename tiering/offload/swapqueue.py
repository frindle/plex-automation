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
GB = 1e9
GOOD_S = 3 * 86400  # a result stays good this long
WAITS_S = 3600
TRY_GAP_S = 20 * 3600
TRIES = 3
HALT_AFTER = 3  # failed imports in a row (different movies)
IDLE_S = 60.0
SHARED_PREFIX = "/mnt/disk1/"  # a file with a second name is refused only here (the glacier mover could carry it off)
LISTINGS = 6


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
        """(movie, its tag labels in lower case)"""
        c = self.radarrs[i]
        labels = {t["id"]: (t.get("label") or "").lower() for t in c.get("/api/v3/tag") or []}
        m = c.get(f"/api/v3/movie/{mid}")
        return m, {labels.get(t) for t in m.get("tags") or []}

    def row_of(self, f):
        from . import register
        return self.db.execute("select * from files where lib_path=?", (register.map_path(f["path"], self.pairs),)).fetchone()

    def test_row(self, row):
        from . import runner
        return runner._test_hold(row["id"]) or runner._test_holdcopy(row["id"]) or not row["lib_path"].lower().endswith(".mkv")

    def shared(self, row) -> str:
        from . import ops, paths
        for p in paths.disk_paths(row["lib_path"], self.cfg.path_map):
            try:
                s = os.lstat(p)
            except OSError:
                continue
            if not os.path.islink(p):
                if s.st_nlink != 1 and p.startswith(SHARED_PREFIX):
                    return f"the file has {s.st_nlink} names (a torrent or a download shares it)"
                if ops.scan_open_holders(p, ignore_comm=()):
                    return "the file is open right now"  # the swap would refuse it: a try lost for nothing
            g = self.gate(p)
            return "" if g == "free" else f"a torrent seeds from this very file, or Deluge did not answer ({g})"
        return "the file was not found on a disk"

    def idle(self, row) -> bool:
        from . import slowpull
        return slowpull._plex_idle(dict(row))  # True only when Plex answered and nobody plays the file

    def paused(self) -> bool:  # a search site is on its limit pause
        try:
            with open(self.nz) as f:
                return any(float(t) > time.time() for t in (json.load(f).get("dropped") or {}).values())
        except (OSError, ValueError, AttributeError):
            return False

    def listed(self, i, m):
        from . import born_batch
        return born_batch._listed(self.radarrs[i], m)

    def dry(self, i, m, r, raw):
        """(args, rc of the dry run) or (None, why the listing is refused)"""
        from . import born
        bad = born.reject(raw)
        if bad:
            return None, bad
        nzb = os.path.join(self.tmp, f"{m['id']}.nzb")
        side = nzb[:-4] + ".json"
        with open(nzb, "wb") as f:
            f.write(raw)
        with open(side, "w") as f:
            json.dump({"quality": r["quality"], "releaseGroup": r.get("releaseGroup"), "sceneName": r["title"]}, f)
        args = ["--nzb", nzb, "--movie-id", str(m["id"]), "--radarr", str(i), "--release-json", side]
        return args, born.main(args + ["--dry-run"], deps=self.deps(i, row=None), radarrs=self.radarrs)

    def deps(self, i, row):
        from . import wiring
        d = wiring.substitute_deps(self.cfg)
        d.notify = self._notify(i)
        d.plex_idle = (lambda: self.idle(row)) if row is not None else None
        d.swap_day_bytes = None  # booked by the queue, with what is really downloaded
        return d

    def fetch(self, r):
        from . import born_batch
        return born_batch._fetch(r["downloadUrl"])

    def run(self, i, args, row):
        from . import born
        return born.main(args, deps=self.deps(i, row), radarrs=self.radarrs)

    def refused(self, rid, since):  # the import said this release can never be rebuilt
        return any("cannot be rebuilt" in e[0] or "not .mkv" in e[0] for e in self.db.execute(
            "select detail from events where id=? and kind='substitute_failed' and ts>=?", (rid, since - 1)))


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
        self.streak: set = set()
        self.halted_at = None  # the plan's mtime when swapping was stopped
        self.bad_plan = None  # the mtime of a plan already alerted about

    # -- plan and records
    def plan(self):
        """The listed movies by key, the day's byte limit; ({}, 0) for no plan or a malformed one (one alert)."""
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
        r = self.recs.setdefault(key, {"state": "waits", "why": "", "release": None, "gb": 0, "checked": 0, "tries": 0})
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

    # -- the check
    def check(self, key, e):
        """(state, why, pick). pick = what a swap needs: (release listing, args, bytes to book, movie, radarr index, row)."""
        L, i = self.live, e["radarr"]
        try:
            if L.paused():
                return "waits", "a search site is on its limit pause", None
            m, tags = L.movie(i, e["movie"])
            if (e["tag"] == "remux") != ("remux" in tags):  # asked again: changing the tag stops the swap
                return "no", "the tag is not as planned", None
            if not m.get("hasFile") or (m.get("movieFile") or {}).get("size") != e["size"]:
                return "no", "not the file on the plan any more", None
            row = L.row_of(m["movieFile"])
            if not row or row["state"] not in ("whole", "offloaded"):
                return "no", f"row state {row and row['state']}", None
            if row["id"] != e["row"]:
                return "no", "another row", None
            if L.test_row(row):
                return "no", "test row or no .mkv", None
            why = L.shared(row)
            if why:
                return "waits", why, None
            if not L.idle(row):
                return "waits", "somebody watches it, or Plex did not answer", None
            listed = L.listed(i, m)
            got = [r for rel, size in e["releases"] for r in [x for x in listed if norm(x.get("title")) == norm(rel)
                   and abs((x.get("size") or 0) - size) < 0.5 * GB][:2]]
            got = list({r["downloadUrl"]: r for r in got}.values())
            dead = set(self.recs.get(key, {}).get("refused") or [])
            if not got:
                return "no", "the release is not listed", None
            for r in got[:LISTINGS]:
                if norm(r["title"]) in dead:
                    continue
                if (L.row_of(m["movieFile"]) or {"id": 0})["id"] != e["row"]:
                    return "no", "the row changed", None
                args, rc = L.dry(i, m, r, L.fetch(r))
                if args is None:
                    continue  # the listing is refused
                if rc == 2:
                    return "waits", "settings or lookup", None
                if rc == 0:
                    need = int(max(e["kept"], r["size"] * 0.2))
                    return "ready", "", (r, args, need, m, i, row)
            return "no", "no usable release", None
        except Exception as x:  # noqa: BLE001  # never the message: it can hold a URL
            return "waits", f"no answer ({type(x).__name__})", None

    def record_check(self, key, e):
        state, why, pick = self.check(key, e)
        r = pick[0] if pick else None
        self.put(key, state=state, why=why, release=r and r["title"], gb=pick[2] / GB if pick else 0, checked=self.clock())
        return state, pick

    def due(self, key):
        r = self.recs.get(key)
        if not r:
            return True
        if r["state"] in ("done", "check"):
            return False
        return self.clock() - r["checked"] >= (WAITS_S if r["state"] == "waits" else GOOD_S)

    # -- the swap
    def tryable(self, key):
        r = self.recs.get(key) or {}
        return r.get("state") == "ready" and r.get("tries", 0) < TRIES and self.clock() - r.get("tried", 0) >= TRY_GAP_S

    def swap(self, movies, cap, mt):
        """Swap the next ready movie if its bytes fit. True when it did something."""
        if self.halted_at is not None and self.halted_at == mt:
            return False
        self.halted_at = None
        key = next((k for k in movies if self.tryable(k)), None)
        if key is None or not gate_ok():
            return False
        e = movies[key]
        need = int(self.recs[key]["gb"] * GB + 0.5)
        if self.spent() + need > cap:
            return False  # not a smaller one out of order
        state, pick = self.record_check(key, e)  # right before the swap
        if state != "ready" or self.stop.is_set():
            return True
        if self.plan()[0].get(key) != e:
            return True  # taken off the plan meanwhile
        ok = self.import_(key, e, cap, pick)
        if ok:
            self.streak.clear()
        else:
            self.streak.add(key)
            if len(self.streak) >= HALT_AFTER:
                self.halted_at = mt
                self.alert("swap_queue_halt", "queue", why=f"{HALT_AFTER} failed imports in a row, swapping is stopped")
        return True

    def import_(self, key, e, cap, pick):
        L = self.live
        for _ in range(LISTINGS):
            r, args, need, m, i, row = pick
            if self.stop.is_set() or not self.book(need, cap):
                return True  # the limit is used up (or the service stops): not a failure
            t1 = self.clock()
            tries = self.recs[key].get("tries", 0) + 1
            self.put(key, tries=tries, tried=t1)  # noted first: a kill counts as a try
            try:
                rc = L.run(i, args, row)
            except Exception as x:  # noqa: BLE001  # the type only
                rc = type(x).__name__
            if rc == 1 and L.refused(row["id"], t1):  # never again, and not a try
                self.put(key, tries=tries - 1, refused=[*self.recs[key].get("refused", []), norm(r["title"])])
                state, why, pick = self.check(key, e)
                if state != "ready":
                    self.put(key, state=state, why=why)
                    return False
                continue
            if rc in (0, 3):
                break
            self.put(key, why=f"import rc {rc}")
            return False
        else:
            return False
        if rc == 3 and L.run(i, args + ["--quality-only"], row):
            log.info("swapqueue: %s imported, quality not set yet", key)
        n = L.row_of(L.movie(i, e["movie"])[0].get("movieFile") or m["movieFile"])
        good = bool(n) and n["state"] == "offloaded" and n["id"] != row["id"]
        self.put(key, state="done" if good else "check", why="" if good else "imported, but the result is not as expected")
        return good

    # -- one round
    def round(self) -> bool:
        movies, cap, mt = self.plan()
        if not movies or self.stop.is_set():
            return False
        if self.live is None:
            self.live = Live(self.cfg, self.db)
        if self.swap(movies, cap, mt):
            return True
        if self.stop.is_set():
            return False
        todo = sorted((k for k in movies if self.due(k)), key=lambda k: self.recs.get(k, {}).get("checked", 0))
        if not todo:
            return False
        self.record_check(todo[0], movies[todo[0]])
        return True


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
