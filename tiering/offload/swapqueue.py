"""The approved movie swaps, worked through by the service itself (`Runner.run_forever`).

`/state/swap-queue/plan.json` (read again every round): {"gb_per_day": N, "movies": [{"radarr", "movie", "row",
"size" (ours), "kept" (bytes kept after the swap), "tag": "remux" or null, "releases": [[name, bytes], ...]}]}.
Only a listed movie is touched. Each movie gets a record in kv (`swap_queue`, also in status.json): `ready`,
`waits` (asked again soon, no try), `no`, `done`, `check` (imported, not as expected).
`TvQueue` does the same for the episodes of the shows with the tag `2160p` in Sonarr (tv-status.json): it makes its own plan.
And for the .avi episodes (no GPU rebuild) of the shows named in plan.json: "avi_shows": ["<Sonarr index>-<series id>", ...];
of a show in "avi_episodes": {"<Sonarr index>-<series id>": ["S01E02", ...]} only the episodes listed there. Only 1080p HEVC releases are taken for them.
A CHECK reads no movie data (the guards of the one-shot jobs this replaces, up to `born.main --dry-run`); a
SWAP is the same check again, then the booking of the day's bytes (`swap_bytes`) and the import.
"""
from __future__ import annotations

import functools
import json
import logging
import os
import re
import tempfile
import time

from . import nntp_stat
from . import state as st

log = logging.getLogger(__name__)

BASE = "/state/swap-queue"
KEY = "swap_queue"
LEDGER = "swap_bytes"
SMALL_MORE = 150 * 10 ** 6  # beside the small start: header, tail and the proofs of its copies (about 28 MB each)
V99_PROOF = 300_000_000  # what version 99 booked here for every proof: not a new copy, not counted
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
SEASONS = "swap_queue_tv_seasons"  # {"tvdb-season": [when its listings were asked for, the episodes that waited then]}
LOOK_S = 3600  # how often Sonarr is asked for the tagged shows and their episodes
SEASON_S = 5 * 86400  # a season's listings are asked for again: a saved answer is readable for 6 days


def norm(s) -> str:
    return "".join(ch for ch in (s or "").lower() if ch.isalnum())


class Live:
    """The service's real questions; built when a plan first has movies. Tests put a fake in its place."""
    ARGS = ("--movie-id", "--radarr")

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
        return runner._test_hold(row["id"]) or not row["lib_path"].lower().endswith((".mkv", ".mp4", ".avi"))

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
        args = ["--nzb", nzb, self.ARGS[0], str(m["id"]), self.ARGS[1], str(i), "--release-json", side]
        seen = []

        class H(logging.Handler):
            def emit(self, rec):
                seen.append(rec.getMessage())
        h = H()
        old = born.log.level
        born.log.addHandler(h)  # born.py:94 gives the reason only in its log (at INFO)
        born.log.setLevel(logging.INFO)
        try:
            with nntp_stat.later():  # a check serves a swap later: offloads meet the providers first
                rc = born.main(args + ["--dry-run"], deps=self.deps(i, row=None), radarrs=self.radarrs)
        finally:
            born.log.removeHandler(h)
            born.log.setLevel(old)
        return args, ("unchecked" if rc == 1 and any("articles unchecked" in x for x in seen) else rc)

    def quiet(self, row) -> bool:
        """Nobody watched it lately: what somebody watched stays on disk."""
        from . import shortstart
        return not shortstart.unquiet(self.db, row["rating_key"], time.time())

    def spare(self, i, row, args, others):
        """Where the NZB of another usable release was saved, for a movie nobody watched lately: then the one in `args`
        needs only the short start. Else None."""
        from . import born, shortstart
        if not others or shortstart.unquiet(self.db, row["rating_key"], time.time()):
            return None
        p = args[1][:-4] + ".other.nzb"
        with open(args[1], "rb") as f:
            raw = f.read()
        for r in others:
            try:
                other = self.fetch(r)
                if born.other_why(raw, other, self.deps(i, None)):
                    continue
            except Exception as x:  # noqa: BLE001  # no spare then; the release in hand stays usable
                log.info("swapqueue: a second listing failed (%s)", type(x).__name__)
                continue
            with open(p, "wb") as f:
                f.write(other)
            with open(p[:-4] + ".json", "w") as f:
                json.dump({"sceneName": r["title"]}, f)
            return p
        return None

    def drop(self, args):  # the saved NZBs and their sidecars
        for p in (args[1], args[-1], args[1][:-4] + ".other.nzb", args[1][:-4] + ".other.json") if args else ():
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
        return "later" if said((sub.LOCAL_OPEN, sub.READS_SPENT, sub.STOPPED, ops._BUSY, born.NOT_SHORT)) else rc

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
        return ["--nzb", new_row["nzb_path"], self.ARGS[0], str(mid), self.ARGS[1], str(i), "--release-json", side, "--quality-only"]

    def refused(self, rid, since):  # the import said no to this very release: it can never be rebuilt, is no 2160p copy for the episode, or not our film
        from .substitute import OTHER_FILM, UNFIT
        return any("cannot be rebuilt" in e[0] or "not .mkv" in e[0] or UNFIT in e[0] or OTHER_FILM in e[0] for e in self.db.execute(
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


class TvLive(Live):
    """The same questions about an episode, asked of Sonarr. The listings are the ones `TvQueue.look` found."""
    ARGS = ("--episode-id", "--sonarr")

    def __init__(self, cfg, db):
        from . import notify, register
        super().__init__(cfg, db)
        self.radarrs = register.clients_from_env(os.environ, timeout=300)[1]
        self._notify = lambda i: notify.notify_from_env(env=os.environ, radarrs=[], sonarrs=[self.radarrs[i]])
        self.found = {}

    @functools.cached_property
    def ix(self):  # the search sites: built when a tagged show first needs a listing
        from . import wiring
        return wiring.clients(dict(os.environ)).indexers

    def movie(self, i, eid):
        from . import born
        m, _ = born.episode(self.radarrs[i], eid)
        return m, {born.TAG} if m["tagged"] else set()

    def listed(self, i, m):
        return self.found.get((i, m["id"])) or []

    def fetch(self, r):  # by the service's own client, with its limits; Sonarr reads the quality off the name
        with self.ix.background():
            raw = self.ix.fetch_nzb(r["rel"])
        said = (self.radarrs[r["sonarr"]].get("/api/v3/parse", title=r["title"]) or {}).get("parsedEpisodeInfo") or {}
        r.update(quality=said.get("quality"), releaseGroup=said.get("releaseGroup"))
        return raw

    def dry(self, i, m, r, raw):
        from . import born
        if not any(".par2" in n.lower() for n in born._names(raw)):
            return None, 1  # nothing to repair it with
        return super().dry(i, m, r, raw)

    def old_quality(self, i, eid, series, old):
        from . import born
        return born._set_quality(self.radarrs[i], eid, old, time.sleep, time.monotonic, series=series)


class Queue:
    KEY, HALT, SEARCHED, STATUS, TAG, NAME, ARR = KEY, HALT, SEARCHED, "status.json", "remux", "queue", "Radarr"

    def __init__(self, cfg, db, stop, alert, base=BASE, live=None, clock=time.time):
        self.cfg, self.db, self.stop, self.alert, self.base, self.live, self.clock = cfg, db, stop, alert, base, live, clock
        self.recs = st.kv_get(db, self.KEY, None) or {}
        self.halt = st.kv_get(db, self.HALT, None) or {}  # {"mt": plan mtime, "streak": [keys], "halted": bool}
        self.outage: list = []
        self.outage_until = 0.0
        self.bad_plan = None  # the mtime of a plan already alerted about
        self.others = []  # queues that stop with this one when a proof fails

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
        self.save()

    def save(self):
        st.kv_set(self.db, self.KEY, self.recs)
        try:
            os.makedirs(self.base, exist_ok=True)
            tmp = os.path.join(self.base, self.STATUS + ".tmp")
            with open(tmp, "w") as f:
                json.dump(self.recs, f)
            os.replace(tmp, os.path.join(self.base, self.STATUS))
        except OSError as e:
            log.warning("swapqueue: status not written (%s)", type(e).__name__)

    def spent(self):
        return sum(x[1] for x in st.kv_get(self.db, LEDGER, []) or [] if x[0] > self.clock() - 86400 and x[1] != V99_PROOF)

    def book(self, n, cap, ledger=LEDGER) -> bool:  # as substitute._swap_room, but with what is really downloaded
        fits = []

        def add(cur):
            rows = [x for x in cur or [] if x[0] > self.clock() - 86400 and (ledger != LEDGER or x[1] != V99_PROOF)]
            if sum(x[1] for x in rows) + n <= cap:
                fits.append(1)
                rows.append([self.clock(), n])
            return rows
        st.kv_update(self.db, ledger, add)
        return bool(fits)

    def unbook(self, t0, n) -> None:
        from .substitute import copy_unbook
        copy_unbook(self.db, n, t0)

    def search(self, force) -> bool:
        """Spend one of the day's searches; False when they are used up (a swap's re-check is never blocked)."""
        fits = []

        def add(cur):
            rows = [t for t in cur or [] if t > self.clock() - 86400]
            if force or len(rows) < SEARCHES:
                fits.append(1)
                rows.append(self.clock())
            return rows
        st.kv_update(self.db, self.SEARCHED, add)
        return bool(fits)

    # -- the check
    def check(self, key, e, force=False):
        """(state, why, pick, seconds the result is good). pick = what a swap needs:
        (release listing, args, bytes to book, movie, radarr index, row, born's arguments for a smaller start)."""
        L, i = self.live, e["radarr"]
        searched = False
        try:
            if L.paused():
                return "waits", "a search site is on its limit pause", None, WAITS_S
            m, tags = L.movie(i, e["movie"])
            if not m:
                return "outage", f"{self.ARR} gave an empty answer", None, WAITS_S
            rec = self.recs.get(key) or {}
            if rec.get("tried") and (m.get("movieFile")):  # a swap that was started: did it finish unrecorded?
                n = L.row_of(m["movieFile"])
                if n and n["state"] == "offloaded" and n["id"] != e["row"]:
                    return "check", "swapped, but the result was not recorded", None, GOOD_S
            if rec.get("tries", 0) >= TRIES:
                return "check", f"{TRIES} tries failed", None, GOOD_S
            if (e["tag"] == self.TAG) != (self.TAG in tags):  # asked again: changing the tag stops the swap
                return "no", "the tag is not as planned", None, GOOD_S
            if not m.get("hasFile") or (m.get("movieFile") or {}).get("size") != e["size"]:
                return "no", "not the file on the plan any more", None, GOOD_S
            row = L.row_of(m["movieFile"])
            if not row or row["state"] not in ("whole", "offloaded"):
                return "no", f"row state {row and row['state']}", None, GOOD_S
            if row["id"] != e["row"]:
                return "no", "another row", None, GOOD_S
            if L.test_row(row):
                return "no", "test row or not .mkv/.mp4/.avi", None, GOOD_S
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
                        need, more = self.need(e, r, row, args, [x for x in got if x is not r and norm(x["title"]) not in dead], i,
                                               norm(r["title"]) in rec.get("big", []))
                        return "ready", "", (r, args, need, m, i, row, more), GOOD_S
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

    def need(self, e, r, row, args, others, i, big=False):
        """(bytes of `r` that are downloaded, born's arguments for a start smaller than usual). `big`: it did not have the
        copies to come in with only its smallest part."""
        from . import ops
        if getattr(self.cfg, "fully_remote", False) and not big and row["kind"] == "movie" and self.live.quiet(row):
            return ops.small_start(r["size"], row["play_ms"]) + SMALL_MORE, ["--small"]
        short = getattr(self.cfg, "short_start_s", 0)
        if short and row["kind"] == "movie" and (spare := self.live.spare(i, row, args, others)):
            return int(r["size"] * ops.head_share(row["play_ms"], short)) + ops.TAIL_BASE + 2 * ops.MIB, ["--backup-nzb", spare]
        return int(max(e["kept"], r["size"] * 0.2)), []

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
        st.kv_set(self.db, self.HALT, self.halt)

    def sync_halt(self, mt):
        if self.halt.get("mt") != mt:  # a changed plan starts again, and the streak with it
            self.halt = {"mt": mt, "streak": [], "halted": False}
            self.save_halt()

    def stop_swaps(self, why):
        self.halt["halted"] = True
        self.save_halt()
        self.alert("swap_queue_halt", self.NAME, why=why)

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
        from .redownload import waiting
        at, ends = st.kv_get(self.db, "ends_wait") or (0, 0)  # Runner._spawn_short
        cap -= waiting(self.db) + (ends if self.clock() - at < 86400 else 0)  # both go before a better copy
        if self.spent() + int(self.recs[key]["gb"] * GB + 0.5) > cap:
            return None  # not a smaller one out of order
        if sum(t > self.clock() - 86400 for t in st.kv_get(self.db, self.SEARCHED, []) or []) >= 2 * SEARCHES:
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
        from . import born
        L = self.live
        for _ in range(LISTINGS):
            r, args, need, m, i, row, more = pick
            now = self.plan()
            if self.stop.is_set() or now[2] != mt or now[0].get(key) != e:  # before EVERY booking
                return None
            t0 = self.clock()
            if not self.book(need, cap):
                return None
            tries = self.recs[key].get("tries", 0) + 1
            q = {"json": {"quality": r["quality"], "releaseGroup": r.get("releaseGroup"), "sceneName": r["title"]},
                 "old": row["id"], "n": 0, "next": 0}
            self.put(key, tries=tries, tried=t0, q=q, release=r["title"])  # noted first: a kill counts as a try, and the quality is still to set
            try:
                rc = L.run(i, args + more, row)
            except Exception as x:  # noqa: BLE001  # the type only
                rc = type(x).__name__
            if rc == "later":  # later again: no try, and nothing downloaded to count
                self.unbook(t0, need)
                self.put(key, tries=tries - 1, tried=0, q=None, why="deferred: the file is open, or Plex or AltMount did not answer")
                return None
            if rc == born.NOT_SMALL_RC:  # fewer than three whole copies: its next turn downloads and books today's head
                self.unbook(t0, need)
                self.put(key, tries=tries - 1, tried=0, q=None, big=[*self.recs[key].get("big", []), norm(r["title"])],
                         why="not three whole copies yet: it comes in with the normal start")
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
            self.put(key, state="check", why=f"imported, but {self.ARR} gave no answer ({type(x).__name__})")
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
                self.alert("swap_queue_quality", key, why=f"{self.ARR}'s quality is still not set after three tries")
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
            self.db, self.live.proof_deps(), lambda n: self.book(n, swapproof.DAY_CAP, swapproof.LEDGER), self.alert, self.clock(),
            stop=self.stop, torrents=self.live.torrents, relabel=self.live.relabel, pairs=getattr(self.cfg, "gate_path_map", ()))
        if movies:
            self.proof_status(movies)
        if proof in ("failed", "episode failed"):  # the new file did not play: undone, and nothing more is swapped; after an episode no more episodes
            for x in [self] * (bool(movies) and proof == "failed") + self.others:
                x.stop_swaps("a swap failed its proof and was undone, swapping is stopped")
        if proof or not movies:
            return False
        return self.work(movies, cap, mt)

    def work(self, movies, cap, mt) -> bool:
        """One step: a quality still to set, else the next swap, else the next check. As `round`."""
        if self.quality_step():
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


def uhd(f, row) -> bool:
    """The episode's file is 2160p already. Not by the quality Sonarr has on record: an undo leaves that one behind."""
    from .newznab import parse_resolution  # as `listings` reads a name: 4K and UHD count
    width = str((f.get("mediaInfo") or {}).get("resolution") or "").split("x")[0]
    return parse_resolution(row["release_name"] or "") == 2160 or width.isdigit() and int(width) > 2600


class TvQueue(Queue):
    """The episodes of the shows with the tag `2160p` in Sonarr (setting it is the owner's OK for the download, taking it off stops further
    swaps). `look` makes the plan; check, booking, tries and halt are the movies'. A halt ends when the set of tagged shows changes."""
    KEY, HALT, SEARCHED, STATUS = "swap_queue_tv", "swap_queue_tv_halt", "swap_queue_tv_searches", "tv-status.json"
    TAG, NAME, ARR = "2160p", "tv", "Sonarr"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.halt = {"mt": None, "streak": [], "halted": False, **self.halt}
        self.eps, self.shows, self.next_look = {}, self.halt["mt"], 0.0
        self.cap = float(os.environ.get("TIERING_SWAP_GB_PER_DAY") or 100) * GB  # the service's own limit, as in wiring

    def plan(self):
        return self.eps, self.cap, self.shows

    def avi_shows(self) -> dict | None:
        """{show: the .avi episodes of it the owner approved for replacement, None for all}; None: the file cannot be read."""
        try:
            with open(os.path.join(self.base, "plan.json")) as f:
                p = json.load(f)
            only = {k: {x.upper() for x in v} for k, v in p.get("avi_episodes", {}).items()}
            return {k: only.get(k) for k in p.get("avi_shows") or []}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError, AttributeError) as x:
            log.warning("swapqueue: avi_shows or avi_episodes in plan.json cannot be read (%s): no episode is planned", type(x).__name__)
            return None  # `Queue.plan` alerts about a malformed file

    def search(self, force) -> bool:
        return True  # `look` asked already, a season at a time

    def check(self, key, e, force=False):
        dead = (self.recs.get(key) or {}).get("refused") or []
        left = sum(norm(t) not in dead for t, _ in e["releases"])
        if e["tag"] and left < 2:
            return "no", "one suitable release left only, nothing to go back to", None, GOOD_S
        if not left:  # an .avi: the way back is our own file (`pickrules.avi_picks`)
            return "waits", "no 1080p HEVC release left, our file stays", None, GOOD_S
        if not e["tag"]:  # asked again, as the tag is: taking the show or the episode out stops the swap
            named = self.avi_shows() or {}
            if e["show"] not in named or named[e["show"]] is not None and e["ep"] not in named[e["show"]]:
                return "waits", "its show or the episode is not named in plan.json now", None, WAITS_S
        return super().check(key, e, force)

    def import_(self, key, e, cap, pick, mt):
        f = pick[3]["movieFile"]
        ok = super().import_(key, e, cap, pick, mt)
        if ok:
            self.put(key, was=e["row"], before={k: f.get(k) for k in ("quality", "releaseGroup", "sceneName")})
        return ok

    def round(self, movies_ready=False) -> bool:
        """After the movies' own round, which looks after the proofs. While a movie is ready, episodes are only checked."""
        from . import ops
        if self.stop.is_set() or ops.mover_running():
            return False
        if self.live is None:
            self.live = TvLive(self.cfg, self.db)
        if self.clock() >= self.next_look and gate_ok() and not self.live.paused():
            self.next_look = self.clock() + LOOK_S
            self.look()
        return self.work(self.eps, 0 if movies_ready else self.cap, self.shows)

    def want(self, key, name, state, why, *said):
        """The planner's word on an episode; its record is touched only when that changed. said[0] = our file's row: a new file, new tries."""
        r = self.recs.get(key) or {}
        if r.get("said") != [state, why, *said]:
            new = {"row": said[0], "tries": 0} if said and said[0] != r.get("row") else {}
            self.put(key, name=name, state=state, why=why, said=[state, why, *said], next=0, **new)

    def listings(self, s, season, eps, tagged=True):
        """The season's 2160p listings (for .avi files: all others) of every search site: asked for when an episode is new (once a day at most) or the saved answers get old."""
        from . import newznab
        L, k, asked = self.live, f"{s['tvdbId']}-{season}{'' if tagged else '-avi'}", st.kv_get(self.db, SEASONS, None) or {}
        at, had = asked.get(k) or (0, [])
        ask = self.clock() - at > (SEASON_S if set(eps) <= set(had) else 86400)
        out, all_said = [], True
        for site in L.ix.indexers:
            try:
                with L.ix.background():
                    out += L.ix.search_indexer(site, tvdb_id=s["tvdbId"], season=season, cat=5045 if tagged else "5010,5030,5040", ages=None if ask else [])
            except newznab.NewznabError as x:
                all_said = False
                log.info("swapqueue: season search failed (%s)", type(x).__name__)
        if ask and all_said:
            st.kv_set(self.db, SEASONS, {**asked, k: [self.clock(), sorted(eps)]})
        return [r for r in out if (r.resolution == 2160) == tagged and r.tvdbid in (None, s["tvdbId"]) and not r.passworded]

    def look(self):
        """Once an hour: which episodes of the tagged shows still need their 2160p release (and which .avi of the named shows another), and which listings would do for each."""
        import collections
        from . import born_batch, classgate, newznab, pickrules, qualify, register
        L, eps, found, seen, shows = self.live, {}, {}, set(), []
        gate = functools.lru_cache(None)(lambda cls, sound: classgate.not_proven(cls, [list(sound)]))
        undone, named = False, self.avi_shows()
        if named is None:
            return  # as an empty answer below: another set of shows would end a halt
        for i, c in enumerate(L.radarrs):
            tags = c.get("/api/v3/tag")
            tag = {t["id"] for t in tags or [] if (t.get("label") or "").lower() == self.TAG}
            wanted = tag or any(k.startswith(f"{i}-") for k in named)
            series = wanted and c.get("/api/v3/series")
            if tags is None or wanted and not series:
                return  # no answer: the plan, the records and a halt stay as they are
            shows += [(i, c, s, bool(tag & set(s.get("tags") or []))) for s in series or []
                      if tag & set(s.get("tags") or []) or f"{i}-{s['id']}" in named]
        for i, c, s, tagged in shows:
            all_ = [e for e in c.get("/api/v3/episode", seriesId=s["id"], includeEpisodeFile="true") or [] if (e.get("episodeFile") or {}).get("path")]
            shared = collections.Counter(e["episodeFile"]["id"] for e in all_)
            seen |= {f"{i}-{e['id']}" for e in all_}
            busy = {q.get("episodeId") for q in c.get("/api/v3/queue/details", seriesId=s["id"]) or []}
            need, groups = collections.defaultdict(dict), collections.defaultdict(collections.Counter)
            if not tagged:
                for e in all_:  # the group this season's swapped episodes came from
                    r = self.recs.get(f"{i}-{e['id']}") or {}
                    if r.get("state") == "done" and r.get("release"):
                        groups[e["seasonNumber"]][qualify._group(r["release"])] += 1
                all_ = [e for e in all_ if e["episodeFile"]["path"].lower().endswith(".avi")]
            only = None if tagged else named[f"{i}-{s['id']}"]
            for e in sorted(all_, key=lambda e: (e["seasonNumber"], e["episodeNumber"])):
                key, name, f = f"{i}-{e['id']}", f"{s['title']} S{e['seasonNumber']:02}E{e['episodeNumber']:02}", e["episodeFile"]
                row, rec = L.row_of(f), self.recs.get(key) or {}
                ms = row and row["play_ms"] or register.play_ms(f) or 0
                if row and rec.get("before") and row["id"] == rec.get("was"):  # swapped and undone: our old row is back
                    # Sonarr gets the old quality back, and that release is never taken again. One a look: it can wait 10 minutes for Sonarr
                    if not undone and not L.old_quality(i, e["id"], s["id"], rec["before"]):
                        self.put(key, state="waits", before=None, refused=[*rec.get("refused", []), norm(rec["release"])])
                    undone = True
                elif only is not None and name.rsplit(" ", 1)[1] not in only:
                    self.want(key, name, "no", "not approved yet")
                elif row and uhd(f, row):
                    groups[e["seasonNumber"]][qualify._group(row["release_name"] or "")] += 1
                    self.want(key, name, "done", "2160p")
                elif shared[f["id"]] > 1:
                    self.want(key, name, "no", "its file holds several episodes")
                elif not row:
                    self.want(key, name, "waits", "the service does not know the file yet")
                elif ms < self.cfg.min_play_s * 1000:
                    self.want(key, name, "no", f"under {self.cfg.min_play_s / 60:.0f} minutes of play: such a file stays whole")
                elif e["id"] in busy:
                    self.want(key, name, "waits", "Sonarr is downloading it")
                else:
                    need[e["seasonNumber"]][e["episodeNumber"]] = key, name, e["id"], f, row, ms / 3.6e6
            alts = [a["title"] for a in s.get("alternateTitles") or [] if a.get("title")]
            for season, todo in need.items():
                hits = collections.defaultdict(list)
                for r in self.listings(s, season, todo, tagged):
                    ep = re.search(r"(?i)(?<![a-z0-9])s\d+[ ._-]?e(\d+)", r.title)  # a listing without it is a pack
                    ep = ep and int(ep[1])
                    if ep in todo and newznab.title_matches(r.title, s["title"], s.get("year"), season, ep, alt_titles=alts) and \
                            norm(r.title) not in ((self.recs.get(todo[ep][0]) or {}).get("refused") or []):
                        hits[ep].append(r)
                ask = {}
                for n, (_, _, _, f, _, hours) in todo.items():
                    rec = born_batch._own_rec(s, f)
                    rec["ours"]["audioLanguages"] = "english"  # English sound is asked for, whatever ours has
                    ask[n] = rec, hours, list({norm(r.title): (r.title, r.size or 0) for r in hits[n]}.values())
                best = next(iter(groups[season].most_common(1)), (None,))[0]
                picks = pickrules.uhd_picks(ask, s["title"], gate, best) if tagged else pickrules.avi_picks(ask, gate, best)
                for n, (rel, why) in picks.items():
                    key, name, eid, f, row, _ = todo[n]
                    rel = rel[:4]
                    self.want(key, name, "waits" if rel or not tagged else "no", why, row["id"], f["size"], *(t for t, _ in rel))
                    if rel:
                        eps[key] = {"radarr": i, "movie": eid, "row": row["id"], "size": f["size"], "kept": pickrules.kept(rel[0][1]),
                                    "tag": self.TAG if tagged else None, "show": f"{i}-{s['id']}", "ep": name.rsplit(" ", 1)[1], "releases": [list(x) for x in rel]}
                        found[i, eid] = [{"title": r.title, "size": r.size, "downloadUrl": r.link, "guid": r.guid, "rel": r, "sonarr": i} for r in hits[n]]
        gone = [k for k, r in self.recs.items() if k not in seen and r["state"] != "done"  # the tag, or the file
                and not (r.get("q") or r.get("before") or r.get("refused"))]
        if gone:
            self.recs = {k: r for k, r in self.recs.items() if k not in gone}
            self.save()
        self.shows = sorted(f"{i}-{s['id']}" for i, _, s, _ in shows)
        if self.halt["mt"] is None:
            self.halt["mt"] = self.shows  # stopped before the first look: that stands
        self.eps, L.found = eps, found


def forever(cfg, stop) -> None:
    """The service thread (`Runner.run_forever`): no plan and no tagged show, no work."""
    from . import runner
    q = tv = None
    while not stop.is_set():
        try:
            if q is None:
                args = cfg, st.open_db(cfg.db), stop, lambda kind, id, **kw: runner.raise_alert(cfg, time.time(), kind, id, **kw)
                q, tv = Queue(*args), TvQueue(*args)
                q.others = [tv]
            if q.round() or tv.round(movies_ready=not q.halt.get("halted") and any(q.tryable(k) for k in q.plan()[0])):
                continue
        except Exception as e:  # noqa: BLE001  # the thread comes back; the type only, a message can hold a URL
            log.error("swapqueue: round failed: %s", type(e).__name__)
        stop.wait(IDLE_S)
