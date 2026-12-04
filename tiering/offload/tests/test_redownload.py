"""Automatic re-download of a lost file: the arr calls, the guards and the tracking."""
import pytest

from fakes_intake import FakeArr, FakeState
from tiering.offload import redownload as rd
from tiering.offload.register import ArrClient

DAY = 86400.0
NOW = 1_800_000_000.0
LIB = "/share/Movies/Film (2020)/Film.mkv"


def movie(mid=1, fid=10, path=LIB, monitored=True):
    return {"id": mid, "title": f"Film {mid}", "monitored": monitored, "hasFile": True,
            "movieFile": {"id": fid, "path": path}}


class W:
    """One row, one arr, a kv dict and an alert list."""

    def __init__(self, arrs=None, ids=("a",), **kw):
        self.state = FakeState([{"id": i, "state": "offloaded", "lib_path": LIB if i == "a"
                                 else f"/share/Movies/M{i}/M{i}.mkv"} for i in ids])
        self.kv, self.alerts, self.arr = {}, [], arrs
        self.l_ok_ids = set(ids)
        self.busy_ids = set()
        self.healthy = True
        self.clock_now = NOW
        self.rd = rd.Redownload(
            state=self.state, arrs=arrs, l_ok=lambda row: row["id"] in self.l_ok_ids,
            busy=lambda id: id in self.busy_ids, healthy=lambda: self.healthy,
            alert=lambda kind, id, **d: self.alerts.append((kind, id)),
            kv_get=lambda db, k, d=None: self.kv.get(k, d),
            kv_set=lambda db, k, v: self.kv.__setitem__(k, v),
            clock=lambda: self.clock_now, **kw)

    def kinds(self):
        return [e[1] for e in self.state.events]

    def process(self, lost, trouble=False, now=None):
        self.rd.process(None, lost, {"provider_trouble": trouble, "finished": True},
                        now=NOW if now is None else now)


@pytest.fixture
def radarr():
    a = FakeArr(movies=[movie()])
    yield a
    a.close()


def arrs_for(*fakes, sonarr=False):
    clients = [ArrClient(f.url, f.key) for f in fakes]
    return rd.Arrs([] if sonarr else clients, clients if sonarr else [])


LOST_A = [{"id": "a", "title": "Film", "articles": 3}]


def test_lost_row_deletes_arr_file_monitors_and_searches(radarr):
    radarr.movies[0]["monitored"] = False
    w = W(arrs_for(radarr))
    w.process(LOST_A)
    assert radarr.deleted == ["/api/v3/moviefile/10"]
    assert [p for p, _ in radarr.puts] == ["/api/v3/movie/1"]
    assert radarr.movies[0]["monitored"] is True
    assert radarr.commands == [{"name": "MoviesSearch", "movieIds": [1]}]
    row = w.state.rows["a"]
    assert row["state"] == "failed" and row["restore_note"].startswith("lost: re-download requested")
    assert {"redownload_requested", "redownload_monitored"} <= set(w.kinds())
    assert ("redownload_requested", "a") in w.alerts


def test_monitored_item_is_not_touched(radarr):
    w = W(arrs_for(radarr))
    w.process(LOST_A)
    assert radarr.puts == [] and "redownload_monitored" not in w.kinds()


def test_sonarr_with_several_instances_acts_on_the_right_one():
    ep = {"id": 7, "monitored": True, "hasFile": True,
          "episodeFile": {"id": 70, "path": LIB}}
    other = {"id": 8, "monitored": True, "hasFile": True,
             "episodeFile": {"id": 80, "path": "/share/TV/Other/S01E01.mkv"}}
    s1 = FakeArr(series=[{"id": 1, "title": "Other", "path": "/share/TV/Other"}],
                 episodes={1: [other]})
    s2 = FakeArr(series=[{"id": 1, "title": "Film Show", "path": "/share/Movies/Film (2020)"}],
                 episodes={1: [ep]})
    try:
        w = W(arrs_for(s1, s2, sonarr=True))
        w.process(LOST_A)
        assert s1.deleted == [] and s1.commands == []
        assert s2.deleted == ["/api/v3/episodefile/70"]
        assert s2.commands == [{"name": "EpisodeSearch", "episodeIds": [7]}]
    finally:
        s1.close()
        s2.close()


def test_arr_path_map_is_used():
    a = FakeArr(movies=[movie(path="/movies/Film (2020)/Film.mkv")])
    try:
        arrs = rd.Arrs([ArrClient(a.url, a.key)], [], arr_map=[("/movies", "/share/Movies")])
        w = W(arrs)
        w.process(LOST_A)
        assert a.deleted == ["/api/v3/moviefile/10"]
    finally:
        a.close()


def test_guard_provider_trouble_does_nothing(radarr):
    w = W(arrs_for(radarr))
    w.process(LOST_A, trouble=True)
    assert radarr.deleted == [] and radarr.commands == []
    assert w.state.rows["a"]["state"] == "offloaded"
    assert "a" in w.rd.pending(None), "kept for a clean night"


def test_guard_altmount_down_does_nothing(radarr):
    w = W(arrs_for(radarr))
    w.healthy = False
    w.process(LOST_A)
    assert radarr.deleted == []
    w.healthy = True
    w.process([], now=NOW + DAY)
    assert radarr.deleted == ["/api/v3/moviefile/10"], "acted on the next clean night"


def test_guard_max_per_night_stops_at_the_cap():
    a = FakeArr(movies=[movie(i, 10 + i, f"/share/Movies/M{i}/M{i}.mkv") for i in range(1, 4)])
    try:
        w = W(arrs_for(a), ids=("1", "2", "3"), max_per_night=2)
        w.process([{"id": i, "title": i, "articles": 1} for i in ("1", "2")])
        assert len(a.deleted) == 2
        w.process([{"id": "3", "title": "3", "articles": 1}], now=NOW + 3600)
        assert len(a.deleted) == 2, "the cap is per night"
        w.process([], now=NOW + DAY)
        assert len(a.deleted) == 3
    finally:
        a.close()


def test_mass_loss_acts_on_none_and_alerts():
    a = FakeArr(movies=[movie(i, 10 + i, f"/share/Movies/M{i}/M{i}.mkv") for i in range(1, 5)])
    try:
        ids = ("1", "2", "3", "4")
        w = W(arrs_for(a), ids=ids, max_per_night=3)
        w.process([{"id": i, "title": i, "articles": 1} for i in ids])
        assert a.deleted == [] and a.commands == []
        assert ("mass_loss", "-") in w.alerts
        assert w.kinds().count("mass_loss") == 4
        assert all(w.state.rows[i]["state"] == "offloaded" for i in ids)
        w.process([], now=NOW + 60)  # the same day: no second alert
        assert [x for x in w.alerts if x[0] == "mass_loss"] == [("mass_loss", "-")]
    finally:
        a.close()


def test_l_not_our_symlink_deletes_nothing(radarr):
    w = W(arrs_for(radarr))
    w.l_ok_ids = set()  # a real file, or another link, is at L
    w.process(LOST_A)
    assert radarr.deleted == [] and radarr.commands == []
    assert "redownload_skipped" in w.kinds()
    assert w.state.rows["a"]["state"] == "offloaded"
    assert "a" not in w.rd.pending(None)


def test_l_changes_during_the_lookup_deletes_nothing(radarr):
    w = W(arrs_for(radarr))
    real = w.rd.arrs.find

    def find(p):
        out = real(p)
        w.l_ok_ids = set()  # an arr upgrade replaced L while we looked
        return out

    w.rd.arrs.find = find
    w.process(LOST_A)
    assert radarr.deleted == []


def test_running_promote_defers_the_row(radarr):
    w = W(arrs_for(radarr))
    w.busy_ids = {"a"}
    w.process(LOST_A)
    assert radarr.deleted == [] and "a" in w.rd.pending(None)
    w.busy_ids = set()
    w.rd.retry_pending(None, NOW + 60)
    assert radarr.deleted == ["/api/v3/moviefile/10"]


def test_retry_only_on_a_night_that_passed_the_guards(radarr):
    w = W(arrs_for(radarr))
    w.process(LOST_A, trouble=True)
    w.rd.retry_pending(None, NOW + 60)
    assert radarr.deleted == []


def test_disabled_only_alerts(radarr):
    w = W(arrs_for(radarr), enabled=False)
    w.process(LOST_A)
    assert radarr.deleted == [] and ("lost_file", "a") in w.alerts


def test_chunk_mismatch_row_is_marked_and_acted_on_clean_night(radarr):
    w = W(arrs_for(radarr))
    w.state.rows["a"]["state"] = "failed"
    w.state.rows["a"]["restore_note"] = "chunk mismatch"
    assert w.rd.mark_lost(None, "a", "a", "chunk mismatch")
    assert w.state.rows["a"]["restore_note"].startswith("lost: re-download pending")
    w.process([])
    assert radarr.deleted == ["/api/v3/moviefile/10"]
    assert w.state.rows["a"]["restore_note"].startswith("lost: re-download requested")


def test_not_in_the_arr_alerts_and_waits(radarr):
    radarr.movies.clear()
    w = W(arrs_for(radarr))
    w.process(LOST_A)
    assert radarr.deleted == [] and ("redownload_failed", "a") in w.alerts
    assert "a" in w.rd.pending(None)


def test_stalled_searches_again_after_three_days_then_alerts_once(radarr):
    w = W(arrs_for(radarr))
    w.process(LOST_A)
    assert len(radarr.commands) == 1
    w.process([], now=NOW + 1 * DAY)
    assert len(radarr.commands) == 1, "not yet"
    w.process([], now=NOW + 3.1 * DAY)
    assert len(radarr.commands) == 2
    w.process([], now=NOW + 6.2 * DAY)
    assert len(radarr.commands) == 3
    w.process([], now=NOW + 9.3 * DAY)
    assert len(radarr.commands) == 3
    assert [x for x in w.alerts if x[0] == "redownload_stalled"] == [("redownload_stalled", "a")]
    w.process([], now=NOW + 12.4 * DAY)
    assert [x for x in w.alerts if x[0] == "redownload_stalled"] == [("redownload_stalled", "a")]


def test_redownload_done_when_the_arr_has_a_file(radarr):
    w = W(arrs_for(radarr))
    w.process(LOST_A)
    radarr.movies[0]["hasFile"] = True
    w.process([], now=NOW + DAY)
    assert "redownload_done" in w.kinds() and ("redownload_done", "a") in w.alerts
    assert w.state.rows["a"]["restore_note"] == rd.NOTE_DONE
    assert w.kv["redownloads"] == {}
    w.process([], now=NOW + 5 * DAY)
    assert len(radarr.commands) == 1, "done means no more searching"


def test_state_changed_under_us_drops_the_row(radarr):
    w = W(arrs_for(radarr))
    w.state.rows["a"]["state"] = "whole"  # promoted fine meanwhile
    w.process(LOST_A)
    assert radarr.deleted == []


def test_arr_client_verbs_send_the_key_and_return_json(radarr):
    c = ArrClient(radarr.url, radarr.key)
    assert c.post("/api/v3/command", {"name": "X"}) == {"id": 1}
    assert radarr.commands == [{"name": "X"}]
    assert c.delete("/api/v3/moviefile/10") is None
    assert all(req[-1] == radarr.key for req in radarr.requests if len(req) == 3)
    assert radarr.key not in repr(c)


def _guarded_pending(radarr, ids=("a",)):
    """A night that passed the guards with `a` pending (it was busy when the check found it)."""
    w = W(arrs_for(radarr), ids=ids)
    w.busy_ids = {"a"}
    w.process(LOST_A)
    assert "a" in w.rd.pending(None) and radarr.deleted == []
    w.busy_ids = set()
    return w


def test_a_row_marked_during_a_pass_stays_and_an_acted_one_does_not_come_back(radarr):
    w = _guarded_pending(radarr, ids=("a", "b"))
    real = w.rd.arrs.search

    def search_and_mark(item):
        real(item)
        w.rd.mark_lost(None, "b", "a", "marked while a was being acted on")

    w.rd.arrs.search = search_and_mark
    w.rd.retry_pending(None, NOW + 60)
    assert set(w.rd.pending(None)) == {"b"}


def test_two_threads_reaching_run_pending_act_on_a_row_once(radarr):
    import threading
    import time
    w = _guarded_pending(radarr)
    real = w.rd.arrs.delete_file
    n = []

    def slow_delete(item):
        n.append(1)
        time.sleep(0.2)
        real(item)

    w.rd.arrs.delete_file = slow_delete
    ts = [threading.Thread(target=w.rd.retry_pending, args=(None, NOW + 60)) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(n) == 1 and radarr.deleted == ["/api/v3/moviefile/10"]


def test_reset_clears_the_mass_loss_list_and_the_mark():
    a = FakeArr(movies=[movie(i, 10 + i, f"/share/Movies/M{i}/M{i}.mkv") for i in range(1, 5)])
    try:
        ids = ("1", "2", "3", "4")
        w = W(arrs_for(a), ids=ids, max_per_night=3)
        w.process([{"id": i, "title": i, "articles": 1} for i in ids])
        assert len(w.rd.pending(None)) == 4 and w.kv["redownload_night"].get("mass")
        assert w.rd.reset(None) == 4
        assert w.rd.pending(None) == {} and w.kv["redownload_night"] == {}
    finally:
        a.close()


def test_recycle_bin_500_is_retried_with_l_detached(radarr):
    """Live 0301/0302: Radarr answered 500 to the file delete (recycle bin on a read-only filesystem
    while L is the tierfs symlink). The orchestrator detaches L and retries; it does not loop on 500."""
    state = {"l": True, "restored": 0}
    radarr.delete_fails_if = lambda: state["l"]

    def detach(row):
        state["l"] = False

        def restore():
            state["l"] = True
            state["restored"] += 1
        return restore

    w = W(arrs_for(radarr), detach_l=detach)
    w.process(LOST_A)
    assert radarr.deleted == ["/api/v3/moviefile/10"]
    assert radarr.commands == [{"name": "MoviesSearch", "movieIds": [1]}]
    assert w.state.rows["a"]["restore_note"].startswith("lost: re-download requested")
    assert "redownload_detach_retry" in w.kinds() and "redownload_error" not in w.kinds()
    assert state["restored"] == 0


def test_recycle_bin_500_without_detach_stays_an_error(radarr):
    radarr.delete_fails_if = lambda: True
    w = W(arrs_for(radarr))
    w.process(LOST_A)
    assert radarr.deleted == [] and "redownload_error" in w.kinds()


def test_failed_retry_puts_l_back(radarr):
    state = {"restored": 0}
    radarr.delete_fails_if = lambda: True
    w = W(arrs_for(radarr), detach_l=lambda row: lambda: state.__setitem__("restored", 1))
    w.process(LOST_A)
    assert state["restored"] == 1 and "redownload_error" in w.kinds()


def test_arr_error_backs_off_exponentially_to_a_cap_and_alerts_once(radarr):
    """Live 12-01: a recycle-bin 500 on the file delete was retried every runner pass (150 errors in 27 h)."""
    radarr.delete_fails_if = lambda: True
    w = W(arrs_for(radarr))
    w.process(LOST_A)
    assert w.kinds().count("redownload_error") == 1
    for minute in (1, 5, 9):  # inside the first 10-minute back-off: no call at all
        w.rd.retry_pending(None, NOW + minute * 60)
    assert w.kinds().count("redownload_error") == 1
    assert [r for r in radarr.requests if r[0] == "DELETE-500"] == [("DELETE-500", "/api/v3/moviefile/10", None)]
    t = NOW + rd.BACKOFF_BASE + 1
    w.kv["redownload_guard_day"] = w.rd._day(t)
    w.rd.retry_pending(None, t)
    assert w.kinds().count("redownload_error") == 2
    assert w.kv["redownload_backoff"]["a"]["n"] == 2
    assert w.kv["redownload_backoff"]["a"]["next"] == t + 2 * rd.BACKOFF_BASE
    for _ in range(12):  # the delay stops doubling at the cap
        t = w.kv["redownload_backoff"]["a"]["next"] + 1
        w.kv["redownload_guard_day"] = w.rd._day(t)
        w.rd.retry_pending(None, t)
    b = w.kv["redownload_backoff"]["a"]
    assert b["next"] - t == rd.BACKOFF_CAP
    assert [a for a in w.alerts if a[0] == "redownload_failed"] == [("redownload_failed", "a")]


def test_file_record_already_gone_goes_on_to_the_search(radarr):
    """The delete answers 500 but the arr no longer has the file record: that is the goal, so monitor and search."""
    radarr.delete_fails_if = lambda: True
    radarr.movies[0]["movieFile"]["id"] = 10
    radarr.deleted.append("/api/v3/moviefile/10")  # the record is gone (the fake's GET then answers 404)
    w = W(arrs_for(radarr))
    w.process(LOST_A)
    assert radarr.commands == [{"name": "MoviesSearch", "movieIds": [1]}]
    assert "redownload_file_already_gone" in w.kinds() and "redownload_error" not in w.kinds()
    assert w.state.rows["a"]["restore_note"].startswith("lost: re-download requested")


def test_a_500_on_a_file_the_arr_still_has_stays_an_error(radarr):
    radarr.delete_fails_if = lambda: True
    w = W(arrs_for(radarr))
    w.process(LOST_A)
    assert radarr.commands == [] and "redownload_error" in w.kinds()


def test_locate_picks_the_movie_by_its_own_imdb_id_not_the_whole_library():
    """Radarr v3 ignores an imdbId filter on /movie and answers with every movie (the fake does too)."""
    a = FakeArr(movies=[{**movie(1, 10, "/share/A/a.mkv"), "imdbId": "tt1"},
                        {**movie(2, 20, "/share/B/b.mkv"), "imdbId": "tt2", "hasFile": False,
                         "movieFile": None},
                        {**movie(3, 30, "/share/C/c.mkv"), "imdbId": "tt3"}])
    a.queue = [{"movieId": 3}]  # only movie 3 is downloading
    try:
        arrs = arrs_for(a)
        out = arrs.locate({"kind": "movie", "imdb_id": "tt2"})
        hit = arrs.locate({"kind": "movie", "imdb_id": "TT3"})
    finally:
        a.close()
    assert {k: out[k] for k in ("paths", "has_file", "queued", "no_file")} == {
        "paths": [], "has_file": False, "queued": False, "no_file": True}
    assert hit["paths"] == ["/share/C/c.mkv"] and hit["has_file"] is True and hit["queued"] is True


def test_arr_item_of_another_title_at_the_path_is_not_deleted():
    """Insurance on the destructive call: the path matches but the movie's imdb id is not the row's."""
    a = FakeArr(movies=[{**movie(), "imdbId": "tt9"}])
    try:
        w = W(arrs_for(a))
        w.state.rows["a"]["imdb_id"] = "tt1"
        w.process(LOST_A)
        assert a.deleted == [] and a.commands == []
        assert "redownload_skipped" in w.kinds() and ("redownload_failed", "a") in w.alerts
        assert w.state.rows["a"]["state"] == "offloaded"
    finally:
        a.close()


def test_matching_imdb_id_deletes_as_before():
    a = FakeArr(movies=[{**movie(), "imdbId": "TT1"}])
    try:
        w = W(arrs_for(a))
        w.state.rows["a"]["imdb_id"] = "tt1"
        w.process(LOST_A)
        assert a.deleted == ["/api/v3/moviefile/10"]
    finally:
        a.close()


def test_episode_of_another_season_is_not_deleted():
    item = {"kind": "sonarr", "tvdb": 5, "episodes": [(1, 2)]}
    assert rd.Arrs.identity_mismatch(item, {"tvdb_id": 5, "season": 1, "episode": 2}) == ""
    assert rd.Arrs.identity_mismatch(item, {"tvdb_id": 6, "season": 1, "episode": 2}) == "tvdb id differs"
    assert rd.Arrs.identity_mismatch(item, {"tvdb_id": 5, "season": 1, "episode": 3}) == "season or episode differs"


def test_identity_mismatch_is_logged_once_per_back_off_window():
    a = FakeArr(movies=[{**movie(), "imdbId": "tt9"}])
    try:
        w = W(arrs_for(a))
        w.state.rows["a"]["imdb_id"] = "tt1"
        w.process(LOST_A)
        looked = len(a.requests)
        for minute in (1, 3, 8):  # three more passes inside the first 10 minutes
            w.rd.retry_pending(None, NOW + minute * 60)
        assert w.kinds().count("redownload_skipped") == 1
        assert len(a.requests) == looked  # and not one more arr call
        assert w.kinds().count("redownload_error") == 0
        assert w.kv["redownload_backoff"]["a"]["n"] == 1
    finally:
        a.close()


def test_file_record_already_gone_detaches_l_without_restoring_it(radarr):
    """The failed first delete detaches L and the failed retry puts it back; on the gone path L is detached
    once more and is not put back, so the import does not meet a dead symlink."""
    radarr.delete_fails_if = lambda: True
    radarr.deleted.append("/api/v3/moviefile/10")
    order = []

    def detach(row):
        order.append("detach")
        return lambda: order.append("restore")

    w = W(arrs_for(radarr), detach_l=detach)
    w.process(LOST_A)
    assert radarr.commands == [{"name": "MoviesSearch", "movieIds": [1]}]
    assert order == ["detach", "restore", "detach"]
    assert "redownload_file_already_gone" in w.kinds()


def test_reset_also_clears_the_back_off():
    w = W(None)
    w.kv["redownload_backoff"] = {"a": {"n": 3, "next": NOW + 99}}
    w.rd.reset(None)
    assert w.kv["redownload_backoff"] == {}
