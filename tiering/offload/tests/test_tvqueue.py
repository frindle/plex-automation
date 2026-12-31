"""The 2160p episodes of the shows tagged `2160p` in Sonarr (swapqueue.TvQueue): the plan from the tag, the shared limit, movies first,
the refusals, the undo. Sonarr, the search sites, Plex, Deluge and the import are fakes; the last test runs the real import on a fake world."""
import contextlib
import json
import os
import sys
from types import SimpleNamespace as NS

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_born as TB  # noqa: E402
import test_swapqueue as TQ  # noqa: E402

GB, DAY = 1e9, 86400
GOOD = "Show.S01E{n:02}.2160p.WEB-DL.DDP5.1.Atmos.DV.HDR.H.265-{g}"


class Sonarr:
    """Show 3 with episodes `eps`: {id: {n, width, minutes, file}}."""

    def __init__(self, eps):
        self.eps, self.tags, self.busy, self.shows, self.answers = eps, [5], [], None, {}

    def file(self, k):
        e = self.eps[k]
        return {"id": e.get("file", 100 + k), "path": f"/m/{k}", "size": 1.5 * GB, "relativePath": "x.mkv", "releaseGroup": "OLD",
                "sceneName": f"Show.S01E{k:02}.1080p.WEB-DL.DDP5.1.Atmos.H.265-OLD", "quality": {"quality": {"name": "WEBDL-1080p", "resolution": 1080}},
                "mediaInfo": {"runTime": f"{e.get('min', 50)}:00", "resolution": f"{e.get('w', 1920)}x1080", "audioCodec": "EAC3 Atmos", "audioChannels": 5.1}}

    def ep(self, k):
        f = self.file(k)
        return {"id": k, "seriesId": 3, "seasonNumber": 1, "episodeNumber": k, "episodeFileId": f["id"], "episodeFile": f}

    def get(self, path, **q):
        show = {"id": 3, "title": "Show", "tvdbId": 9, "tags": self.tags, "path": "/m"}
        got = {"/api/v3/tag": [{"id": 5, "label": "2160P"}], "/api/v3/series": self.shows or [show], "/api/v3/series/3": show,
               "/api/v3/episode": [self.ep(k) for k in self.eps], "/api/v3/queue/details": [{"episodeId": k} for k in self.busy],
               "/api/v3/parse": {"parsedEpisodeInfo": {"quality": {"quality": {"name": "WEBDL-2160p"}}, "releaseGroup": "A"}}}
        got.update(self.answers)
        return got[path] if path in got else self.ep(int(path.rsplit("/", 1)[1]))


class Sites:
    indexers = ["one", "two"]
    background = contextlib.nullcontext

    def __init__(self, names):
        self.names, self.asked, self.fetched = names, [], []

    def search_indexer(self, site, ages=None, **q):
        assert q == {"tvdb_id": 9, "season": 1, "cat": 5045}
        if ages is None:
            self.asked.append(site)
        return [NS(title=t, size=int(z * GB), link=f"{site}{t}", guid=t, resolution=2160, tvdbid=None, passworded=False) for t, z in self.names]

    def fetch_nzb(self, r):
        self.fetched.append(r.title)
        return b"nzb"


class T:
    def __init__(self, tmp, monkeypatch, eps, names):
        from offload import classgate, state as st, swapqueue as sq
        monkeypatch.setattr(sq, "gate_ok", lambda: True)
        monkeypatch.setattr(classgate, "not_proven", lambda cls, sound: None)
        self.sq, self.st, self.tmp, self.t, self.alerts, self.stop = sq, st, str(tmp), [1_000_000.0], [], TQ.Stop()
        self.db, self.sonarr = st.open_db(str(tmp / "t.db")), Sonarr(eps)
        L = self.live = TQ.Live()
        L.radarrs, L.ix, L.found, L.old, L.rel = [self.sonarr], Sites(names), {}, [], "Show.2160p"
        for n in ("movie", "listed", "fetch"):  # the real ones, on the fakes above
            setattr(L, n, getattr(sq.TvLive, n).__get__(L))
        row_of = L.row_of
        L.row_of = lambda f: {**row_of(f), "release_name": L.rel if int(f["path"][3:]) in L.swapped else "Show.1080p", "play_ms": None}
        L.old_quality = lambda *a: L.old.append(a)
        self.q = self.queue()

    def queue(self):
        return self.sq.TvQueue(NS(min_play_s=1800), self.db, self.stop, lambda kind, id, **kw: self.alerts.append((kind, id)), base=self.tmp,
                               live=self.live, clock=lambda: self.t[0])

    def rounds(self, n=12, dt=60, **kw):
        for _ in range(n):
            self.q.round(**kw)
            self.t[0] += dt
        with open(os.path.join(self.tmp, "tv-status.json")) as f:
            return {r["name"][-3:]: (r["state"], r["why"]) for r in json.load(f).values()}


def both(*ns, z=11):
    return [(GOOD.format(n=n, g=g), z) for n in ns for g in ("A", "B")]


def test_the_plan_comes_from_the_tag_and_says_why_an_episode_stays(tmp_path, monkeypatch):
    w = T(tmp_path, monkeypatch, {1: {}, 2: {}, 3: {}, 4: {"min": 22}, 5: {"file": 50}, 6: {"file": 50}, 7: {"w": 3840}, 8: {}},
          [*both(1, 4, 5, 6, 7, 8), (GOOD.format(n=2, g="A"), 11), ("Show.S01E03.2160p.WEB-DL.DV.HDR.DDP5.1.Atmos.H264-A", 11)])
    w.sonarr.busy = [8]
    got = w.rounds()
    assert w.live.runs == [["--movie-id", "1", GOOD.format(n=1, g="A")]] and w.live.swapped == {1}
    assert got["E01"][0] == "done" and got["E07"] == ("done", "2160p") and got["E08"] == ("waits", "Sonarr is downloading it")
    assert got["E02"][0] == got["E03"][0] == got["E04"][0] == got["E05"][0] == got["E06"][0] == "no"
    assert "one suitable" in got["E02"][1] and "HEVC not named (1)" in got["E03"][1] and "30 minutes" in got["E04"][1] and "several" in got["E05"][1]
    assert [x[1] for x in w.st.kv_get(w.db, "swap_bytes", [])] == [int(11 * GB * 0.2) + (32 << 20)]  # what is downloaded, in the shared ledger


def test_a_ready_movie_comes_first_and_the_limit_is_shared(tmp_path, monkeypatch):
    w = T(tmp_path, monkeypatch, {1: {}, 2: {}}, both(1, 2))
    assert {x[0] for x in w.rounds(movies_ready=True).values()} == {"ready"} and not w.live.runs
    w.st.kv_set(w.db, "swap_bytes", [[w.t[0], 99 * GB]])  # movies may go to 200 GB, the shows' limit is the service's own
    w.rounds(3)
    assert not w.live.runs
    w.st.kv_set(w.db, "swap_bytes", [])
    w.rounds(6)
    assert [r[1] for r in w.live.runs] == ["1", "2"]


def test_the_tag_is_asked_again_before_the_swap(tmp_path, monkeypatch):
    w = T(tmp_path, monkeypatch, {1: {}}, both(1))
    w.rounds(2, movies_ready=True)
    w.sonarr.tags = []
    assert w.rounds(1)["E01"] == ("no", "the tag is not as planned") and not w.live.runs
    assert w.rounds(1, dt=3600) and w.rounds(1) == {}  # an hour later the show is off the list


def test_a_season_is_asked_for_once_and_again_for_a_new_episode(tmp_path, monkeypatch):
    w = T(tmp_path, monkeypatch, {1: {}, 2: {}}, both(2))
    w.rounds(30, dt=3600)
    assert w.live.ix.asked == ["one", "two"]
    w.q = w.queue()  # a restart asks nothing again
    w.rounds(1)
    assert w.live.ix.asked == ["one", "two"]
    w.sonarr.eps[3] = {}
    w.live.ix.names = both(2, 3)
    assert w.rounds(5, dt=1800)["E03"][0] == "done" and len(w.live.ix.asked) == 4
    w.rounds(6 * 24 + 1, dt=3600)
    assert len(w.live.ix.asked) == 6  # episode 1 still waits: again before the saved answers are gone


def test_a_site_that_does_not_answer_is_asked_again(tmp_path, monkeypatch):
    from offload import newznab
    w = T(tmp_path, monkeypatch, {1: {}}, both(1))
    real, down = w.live.ix.search_indexer, [1]

    def search(site, **q):
        if site == "two" and down:
            raise newznab.NewznabError("x")
        return real(site, **q)
    w.live.ix.search_indexer = search
    w.rounds(1, dt=3600)
    down.clear()
    w.rounds(1)
    assert w.live.ix.asked == ["one", "one", "two"]


@pytest.mark.parametrize("groups,runs", [("AB", 1), ("ABC", 2)])
def test_a_release_the_file_check_refuses_is_struck_and_no_failed_try(tmp_path, monkeypatch, groups, runs):
    w = T(tmp_path, monkeypatch, {1: {}}, [(GOOD.format(n=1, g=g), 11) for g in groups])
    w.live.run_rcs, w.live.refused_now = [1], True
    got = w.rounds(70)  # with two of them the last one has nothing to go back to: the episode stays
    assert len(w.live.runs) == runs and w.q.halt["streak"] == [] and w.q.recs["0-1"]["tries"] == runs - 1
    assert got["E01"][0] == ("done" if runs == 2 else "no") and (runs == 2 or "one suitable" in got["E01"][1])


def test_an_undone_episode_gets_its_old_quality_back_and_never_that_release(tmp_path, monkeypatch):
    w = T(tmp_path, monkeypatch, {1: {}}, [(GOOD.format(n=1, g=g), 11) for g in "ABC"])
    w.rounds(3)
    first = w.live.runs[0][2]
    w.live.swapped.clear()  # the proof failed: our file is back
    w.rounds(4, dt=3600)
    (i, eid, series, old), = w.live.old
    assert (i, eid, series, old["quality"]["quality"]["name"], old["releaseGroup"]) == (0, 1, 3, "WEBDL-1080p", "OLD")
    w.rounds(30, dt=3600)
    assert [r[2] == first for r in w.live.runs] == [True, False] and len(w.live.old) == 1


def test_a_good_swap_is_done_when_its_name_says_4k_and_sonarr_has_no_width_yet(tmp_path, monkeypatch):
    w = T(tmp_path, monkeypatch, {1: {}}, [(GOOD.format(n=1, g=g).replace("2160p", "4K"), 11) for g in "ABC"])
    w.live.rel = GOOD.format(n=1, g="A").replace("2160p", "4K")
    assert w.rounds(30, dt=3600)["E01"] == ("done", "2160p") and len(w.live.runs) == 1 and w.live.old == []


def test_an_episode_is_undone_only_when_the_old_row_is_back(tmp_path, monkeypatch):
    w = T(tmp_path, monkeypatch, {1: {}}, both(1))
    w.live.rel = "Show.S01E01"  # neither the name nor Sonarr says 2160p
    w.rounds(6, dt=3600)
    assert w.live.runs and w.live.old == [] and not w.q.recs["0-1"].get("refused")


def test_one_undone_episode_a_look(tmp_path, monkeypatch):
    w = T(tmp_path, monkeypatch, {1: {}, 2: {}}, both(1, 2))
    w.rounds(6)
    assert w.live.swapped == {1, 2}
    w.live.swapped.clear()
    w.sonarr.eps.update({1: {"w": 3840}, 2: {"w": 3840}})  # Sonarr still has the undone file's width
    w.t[0] += 3600
    w.rounds(2)
    assert [x[1] for x in w.live.old] == [1] and w.q.recs["0-2"]["before"] and len(w.live.runs) == 2
    w.t[0] += 3600
    w.rounds(1)
    assert [x[1] for x in w.live.old] == [1, 2]


def test_failed_tries_count_on_when_only_the_listings_change(tmp_path, monkeypatch):
    w = T(tmp_path, monkeypatch, {1: {}}, both(1))
    w.live.run_rcs = [1]
    w.rounds(3)
    w.live.ix.names = [*both(1), (GOOD.format(n=1, g="C"), 12)]
    w.rounds(3, dt=3600)
    assert len(w.q.recs["0-1"]["said"]) == 7 and w.q.recs["0-1"]["tries"] == 1
    row_of = w.live.row_of
    w.live.row_of = lambda f: {**row_of(f), "id": "other"}  # Sonarr brought another file
    w.rounds(1, dt=3600)
    assert w.q.recs["0-1"]["tries"] == 0


@pytest.mark.parametrize("answer", [{"/api/v3/tag": None}, {"/api/v3/series": []}, {"/api/v3/series": None}])
def test_an_empty_answer_changes_nothing(tmp_path, monkeypatch, answer):
    w = T(tmp_path, monkeypatch, {1: {}, 2: {}}, both(1, 2))
    w.rounds(2, movies_ready=True)
    w.q.put("0-1", refused=["x"])
    was = json.dumps(w.q.recs), w.q.shows, w.q.eps
    w.sonarr.answers = answer
    w.q.look()
    assert (json.dumps(w.q.recs), w.q.shows, w.q.eps) == was
    w.sonarr.answers, w.sonarr.tags = {}, []  # the tag is taken off: what is known of a bad release stays
    w.q.look()
    assert set(w.q.recs) == {"0-1"} and not w.q.eps and w.q.shows == []


def test_a_failed_proof_stops_both_queues_until_the_tagged_shows_change(tmp_path, monkeypatch):
    from offload import substitute, swapproof
    w = T(tmp_path, monkeypatch, {1: {}}, both(1))
    movies = w.sq.Queue(None, w.db, w.stop, lambda *a, **kw: None, base=w.tmp, live=w.live, clock=lambda: w.t[0])
    movies.others = [w.q]
    monkeypatch.setattr(substitute, "undo_all", lambda db: {"n": {}})
    monkeypatch.setattr(swapproof, "sweep", lambda *a, **kw: "failed")
    movies.round()  # no movie plan, and before the first look
    w.rounds(5)
    w.q = w.queue()
    w.rounds(5)
    assert not w.live.runs and w.alerts == [("swap_queue_halt", "tv")]
    show = w.sonarr.get("/api/v3/series")[0]
    w.sonarr.shows = [show, {**show, "id": 4, "title": "Other", "tvdbId": 9}]
    w.t[0] += 3600
    w.rounds(5)
    assert w.live.runs


def test_the_service_thread_does_the_movies_then_the_episodes(monkeypatch):
    from offload import swapqueue as sq
    said = []

    class Q:
        def __init__(self, *a):
            self.others, self.halt, self.name = [], {}, type(self).__name__

        def plan(self):
            return {"0-1": 1}, 0, 0

        def tryable(self, k):
            return True

        def round(self, **kw):
            said.append((self.name, kw))
            return False
    tv = type("Tv", (Q,), {})
    monkeypatch.setattr(sq, "Queue", Q)
    monkeypatch.setattr(sq, "TvQueue", tv)
    monkeypatch.setattr(sq.st, "open_db", lambda p: None)
    n = iter([False, True])
    sq.forever(NS(db="x"), NS(is_set=lambda: next(n), wait=lambda s: None))
    assert said == [("Q", {}), ("Tv", {"movies_ready": True})]


@pytest.mark.parametrize("codec", ["hevc", "h264"])
def test_the_real_import_on_a_fake_world(tmp_path, monkeypatch, codec):
    """tag -> plan -> dry run -> import -> Sonarr's quality -> done, with the real TvLive and born.main; a file that is not HEVC
    under a name that says so is struck, ours stays."""
    from offload import classgate, ops, register, runner, slowpull, state as st, switch_live, swapqueue as sq, wiring
    TS = TB.TS
    w = TB.born_world(tmp_path, monkeypatch, base=TB.R2.local_world)
    h = TB.RP.hand(tmp_path, monkeypatch, w)
    lib = tmp_path / "lib"
    env = {**h.env, "TIERING_ARR_PATH_MAP": f"/movies={lib}", "TIERING_PATH_MAP": f"/share={lib}"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with w.db:
        w.db.execute("UPDATE files SET kind='episode', play_ms=3000000, release_name='Show.S01E07.1080p'")
    size = os.path.getsize(w.lib)

    class S(TB.QRadarr):
        def get(self, path, **q):
            f = {"id": 11, "path": "/movies/Movie.mkv", "size": size, "quality": {"quality": {"resolution": 1080}}, "mediaInfo": {}}
            e = {"id": 7, "seriesId": 3, "seasonNumber": 1, "episodeNumber": 7, "episodeFileId": 11, "episodeFile": f}
            show = {"id": 3, "title": "Show", "tvdbId": 9, "tags": [5], "path": "/movies"}
            got = {"/api/v3/tag": [{"id": 5, "label": "2160p"}], "/api/v3/series": [show], "/api/v3/series/3": show, "/api/v3/episode": [e],
                   "/api/v3/episode/7": e, "/api/v3/queue/details": [], "/api/v3/episodefile/11": f,
                   "/api/v3/parse": {"parsedEpisodeInfo": {"quality": TB.REL["quality"], "releaseGroup": "A"}}}
            return got[path] if path in got else super().get(path)
    sonarr, sites = S(), Sites(both(7))
    sites.fetch_nzb = lambda r: TB.GOOD
    w.deps.probe = lambda b: {**TB.UHD, "vcodec": codec} if b and TS.DATA.startswith(b[:9]) else TB.OURS
    for m, n, v in ((classgate, "file_why", lambda stub: None), (classgate, "not_proven", lambda *a: None), (sq, "gate_ok", lambda: True),
                    (switch_live, "default_map", lambda *a: {"ok": True, "new_s": 300.0, "why": "ok"}), (slowpull, "_plex_idle", lambda row: True),
                    (register, "clients_from_env", lambda *a, **kw: ([], [sonarr])), (wiring, "clients", lambda *a: NS(indexers=sites)),
                    (wiring, "substitute_deps", lambda *a, **kw: w.deps), (runner, "_http_gate", lambda cfg: lambda p: "free"),
                    (ops, "scan_open_holders", lambda p, **kw: [])):
        monkeypatch.setattr(m, n, v)
    monkeypatch.setattr("time.sleep", lambda s: None)
    q = sq.TvQueue(runner.Config.from_env(), st.open_db(env["TIERING_DB"]), TQ.Stop(), lambda *a, **kw: None, base=str(tmp_path / "q"))
    q.round()
    q.round()
    if codec != "hevc":
        assert open(w.lib, "rb").read() == b"the local original" and q.halt["streak"] == []
        assert q.recs["0-7"]["state"] == "no" and q.recs["0-7"]["refused"] == [sq.norm(GOOD.format(n=7, g="A"))]
        return
    new = TS.new_row(w)
    assert q.recs["0-7"]["state"] == "done" and new["state"] == "offloaded" and new["release_name"] == GOOD.format(n=7, g="A")
    assert sonarr.puts[-1][0] == "/api/v3/episodefile/11" and sonarr.puts[-1][1]["quality"] == TB.REL["quality"]
    assert q.recs["0-7"]["before"]["quality"] == {"quality": {"resolution": 1080}}
