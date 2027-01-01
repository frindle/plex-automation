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
            "imdbId": f"tt{mid}", "movieFile": {"id": fid, "path": path}}


class W:
    """One row, one arr, a kv dict and an alert list."""

    def __init__(self, arrs=None, ids=("a",), **kw):
        self.state = FakeState([{"id": i, "state": "offloaded", "kind": "movie",
                                 "imdb_id": f"tt{i}" if i.isdigit() else "tt1",
                                 "lib_path": LIB if i == "a" else f"/share/Movies/M{i}/M{i}.mkv"}
                                for i in ids])
        self.verdict = "gone"
        kw.setdefault("confirm", lambda db, row: self.verdict)
        kw.setdefault("confirm_delay_s", 0.0)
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
    ep = {"id": 7, "monitored": True, "hasFile": True, "seasonNumber": 1, "episodeNumber": 1,
          "episodeFile": {"id": 70, "path": LIB}}
    other = {"id": 8, "monitored": True, "hasFile": True,
             "episodeFile": {"id": 80, "path": "/share/TV/Other/S01E01.mkv"}}
    s1 = FakeArr(series=[{"id": 1, "title": "Other", "path": "/share/TV/Other"}],
                 episodes={1: [other]})
    s2 = FakeArr(series=[{"id": 1, "title": "Film Show", "path": "/share/Movies/Film (2020)",
                         "tvdbId": 5}], episodes={1: [ep]})
    try:
        w = W(arrs_for(s1, s2, sonarr=True))
        w.state.rows["a"].update(kind="episode", tvdb_id=5, season=1, episode=1)
        w.process(LOST_A)
        assert s1.deleted == [] and s1.commands == []
        assert s2.deleted == ["/api/v3/episodefile/70"]
        assert s2.commands == [{"name": "EpisodeSearch", "episodeIds": [7]}]
    finally:
        s1.close()
        s2.close()


def test_a_tracked_item_keeps_its_arr_instance_when_the_url_list_changes():
    # the tracked entry lives for days: after a restart with another radarr in front, index 0 is
    # another instance, and its movie of the same id is another title that has a file
    mine = FakeArr(movies=[movie()])
    other = FakeArr(movies=[dict(movie(path="/share/Movies/Other/Other.mkv"), imdbId="tt9", monitored=False)])
    try:
        w = W(arrs_for(mine))
        w.process(LOST_A)
        w.rd.arrs = arrs_for(other, mine)
        w.process([], now=NOW + 4 * DAY)
        assert "redownload_done" not in w.kinds() and "a" in w.kv["redownloads"]
        assert other.puts == [] and other.commands == [] and len(mine.commands) == 2
        w.rd.arrs = arrs_for(other)  # its instance is configured no more: asked again later
        w.process([], now=NOW + 5 * DAY)
        assert "redownload_done" not in w.kinds() and "a" in w.kv["redownloads"]
    finally:
        mine.close()
        other.close()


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


def test_a_pending_row_whose_restore_then_fails_stays_in_the_lost_flow(radarr):
    w = W(arrs_for(radarr))
    assert w.rd.mark_lost(None, "a", "a", "articles gone")
    w.state.rows["a"].update(state="failed", restore_note="chunk mismatch")
    assert not w.rd._valid(w.state.rows["a"])
    since = w.rd.pending(None)["a"]["since"]
    assert w.rd.mark_lost(None, "a", "a", "chunk mismatch") is False  # not new, but its note is written
    assert w.rd._valid(w.state.rows["a"]) and w.rd.pending(None)["a"]["since"] == since


def test_a_row_marked_again_while_a_pass_works_on_another_stays_on_the_list(radarr, monkeypatch):
    w = W(arrs_for(radarr))
    w.state.rows["b"] = dict(w.state.rows["a"], id="b", state="failed", restore_note="chunk mismatch")
    w.rd._save_pending(None, {"a": {"since": 0}, "b": {"since": 0}})  # b: failed, its note not written yet

    def act(db, id, now, may_delete=True, may_restore=True):
        assert id == "a" and "b" not in w.rd.pending(None)
        assert w.rd.mark_lost(None, "b", "b", "chunk mismatch")
        return "dropped"
    monkeypatch.setattr(w.rd, "_act", act)
    w.rd.run_pending(None, w.rd.clock())
    assert set(w.rd.pending(None)) == {"b"} and w.rd._valid(w.state.rows["b"])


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


def test_a_tracked_item_the_arr_has_no_more_is_said_once(radarr):
    w = W(arrs_for(radarr))
    w.process(LOST_A)
    del radarr.movies[:]  # the title was removed from the arr: its item answers 404 from now on
    w.process([], now=NOW + 1 * DAY)
    w.process([], now=NOW + 2 * DAY)
    assert [x for x in w.alerts if x[0] == "redownload_stalled"] == [("redownload_stalled", "a")]
    assert w.kv["redownloads"]["a"]["stalled"] is True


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


# ---- guards before the delete (a lost row must always keep a way back)


def test_no_release_in_the_arr_means_no_delete(radarr):
    radarr.releases = []
    w = W(arrs_for(radarr))
    w.process(LOST_A)
    assert radarr.deleted == [] and radarr.commands == []
    assert w.state.rows["a"]["state"] == "offloaded"
    assert "a" in w.rd.pending(None), "kept: tried again after the back-off"
    assert ("redownload_failed", "a") in w.alerts
    radarr.releases = [{"guid": "g", "rejected": False}]
    w.process([], now=NOW + 700)
    assert radarr.deleted == ["/api/v3/moviefile/10"], "acted on once a release exists"


def test_release_lookup_error_means_no_delete(radarr):
    w = W(arrs_for(radarr))
    orig = rd.Arrs.releases

    def boom(self, item, row=None):
        raise rd.ArrError("arr unreachable")
    rd.Arrs.releases = boom
    try:
        w.process(LOST_A)
    finally:
        rd.Arrs.releases = orig
    assert radarr.deleted == [] and w.state.rows["a"]["state"] == "offloaded"
    assert "redownload_error" in w.kinds()


def test_episode_needs_a_release_for_every_episode():
    eps = [{"id": 7, "monitored": True, "hasFile": True, "seasonNumber": 1, "episodeNumber": 1,
            "episodeFile": {"id": 70, "path": LIB}},
           {"id": 8, "monitored": True, "hasFile": True, "seasonNumber": 1, "episodeNumber": 2,
            "episodeFile": {"id": 70, "path": LIB}}]
    s = FakeArr(series=[{"id": 1, "title": "Show", "path": "/share/Movies/Film (2020)"}], episodes={1: eps})
    try:
        arrs = arrs_for(s, sonarr=True)
        item = arrs.find(LIB)
        assert arrs.releases(item) == 1
        s.releases = []
        assert arrs.releases(item) == 0
    finally:
        s.close()


def test_restore_path_is_the_way_back_and_nothing_is_deleted(radarr):
    started = []
    w = W(arrs_for(radarr), restore_start=lambda db, row: started.append(row["id"]) or "started",
          has_restore=lambda row: True)
    w.process(LOST_A)
    assert started == ["a"]
    assert radarr.deleted == [] and radarr.commands == []
    assert w.state.rows["a"]["state"] == "offloaded"
    w.process([], now=NOW + 60)
    assert started == ["a"], "one restore at a time"
    w.rd.restore_result(None, "a", True, "", now=NOW + 120)
    w.state.rows["a"].update(state="failed", restore_note="restored from the restore path")
    w.process([], now=NOW + 180)
    assert "a" not in w.rd.pending(None) and radarr.deleted == []


@pytest.mark.parametrize("size", [7_000_000_000, 0])
def test_a_request_books_its_size_first_and_waits_for_room_without_a_failed_try(radarr, size):
    radarr.releases = [{"guid": "no", "rejected": True, "size": 1}, {"guid": "g", "rejected": False, "size": size},
                       {"guid": "later", "rejected": False, "size": 2}]
    looks, asked, free = [], [], [False]
    w = W(arrs_for(radarr), room=lambda db, n, take: asked.append((n, take)) or free[0])
    w.state.rows["a"]["size"] = 5_000_000_000
    w.rd.confirm = lambda db, row: looks.append(1) or "gone"
    n = size or 5_000_000_000  # a release with no size: our file's
    w.process(LOST_A)
    assert radarr.deleted == [] and asked == [(n, True)] and len(looks) == 1
    w.process([], now=NOW + 3601)
    assert radarr.deleted == [] and asked[1:] == [(n, False)] and len(looks) == 1  # no provider and no arr asked meanwhile
    assert "redownload_failed" not in [k for k, _ in w.alerts] and "a" in w.rd.pending(None)
    free[0] = True
    w.process([], now=NOW + 2 * 3601)
    assert radarr.deleted == ["/api/v3/moviefile/10"] and asked[-1] == (n, True)


class Day:
    """The day's limit as the runner wires it: what is booked, and what was given back."""

    def __init__(self, cap):
        self.cap, self.rows = cap, []

    def room(self, db, n, take):
        fits = sum(self.rows) + n <= self.cap
        if fits and take:
            self.rows.append(n)
        return fits if n <= self.cap else None

    def unroom(self, db, n, since):
        assert since == NOW or since > NOW
        self.rows.remove(n)


def _day(radarr, cap=100, size=40):
    radarr.releases = [{"guid": "g", "rejected": False, "size": size}]
    day = Day(cap)
    return day, W(arrs_for(radarr), room=day.room, unroom=day.unroom)


def test_a_delete_that_fails_gives_the_booking_back(radarr):
    day, w = _day(radarr)
    w.state.rows["a"]["size"] = 40
    real = w.rd._delete_file
    w.rd._delete_file = lambda *a: (_ for _ in ()).throw(rd.ArrError("status 503"))
    for k in range(4):  # a 40 GB film would fill the day at the third try
        w.process(LOST_A if not k else [], now=NOW + k * 90000)
        assert day.rows == [] and w.rd.pending(None)["a"].get("needs") is None
    w.rd._delete_file = lambda *a: 1 / 0  # the run ends there: the next pass asks the arr and rolls back
    with pytest.raises(ZeroDivisionError):
        w.rd._delete_and_request(None, "a", w.rd.arrs.find(LIB), NOW + 5)
    assert day.rows == [40]
    w.rd._resume(None, NOW + 10)
    assert day.rows == [] and radarr.deleted == []
    w.rd._delete_file = real
    w.process([], now=NOW + 9 * 90000)
    assert radarr.deleted and day.rows == [40]


def test_rows_waiting_for_room_are_no_mass_loss():
    a = FakeArr(movies=[movie(i, 10 + i, f"/share/Movies/M{i}/M{i}.mkv") for i in range(1, 5)])
    a.releases = [{"guid": "g", "rejected": False, "size": 40}]
    try:
        day = Day(39 + 40)
        day.rows = [79]
        w = W(arrs_for(a), ids=("1", "2", "3", "4"), max_per_night=2, room=day.room, unroom=day.unroom)
        lost = [{"id": i, "title": i, "articles": 1} for i in ("1", "2", "3", "4")]
        w.process(lost[:2])
        w.process(lost[2:3], now=NOW + 60)
        assert a.deleted == [] and [w.rd.pending(None)[i]["needs"] for i in "123"] == [40, 40, 40]
        w.process(lost[3:], now=NOW + 120)
        assert w.alerts == [] and w.rd.pending(None)["4"]["needs"] == 40
        w.rd.asked(None, "2")  # somebody opens one of them
        w.process([], now=NOW + 180)
        assert a.deleted == ["/api/v3/moviefile/12"] and day.rows == [79]
    finally:
        a.close()


def test_a_replacement_over_the_whole_days_limit_alerts_once_and_holds_no_place(radarr, monkeypatch):
    from tiering.offload import state as st
    day, w = _day(radarr, size=120)
    monkeypatch.setattr(st, "kv_get", lambda db, k, d=None: w.kv.get(k, d))
    w.process(LOST_A)
    for k in (1, 2, 25, 26, 50):
        w.process([], now=NOW + k * 3601)
    assert w.alerts == [("lost_no_way_back", "a")] and radarr.deleted == []
    assert rd.waiting(None) == 0 and rd.held(w.rd.pending(None)["a"])
    radarr.releases[0]["size"] = 30  # a smaller one turned up
    w.process([], now=NOW + 80 * 3601)
    assert radarr.deleted and day.rows == [30]


def test_a_backup_is_swapped_in_also_on_a_day_with_no_room(radarr):
    started = []
    day, w = _day(radarr, cap=50)
    day.rows = [50]
    w.process(LOST_A)
    assert w.rd.pending(None)["a"]["needs"] == 40
    w.rd.has_restore, w.rd.restore_start = lambda row: True, lambda db, row: started.append(row["id"]) or "started"
    w.process([], now=NOW + 3601)
    assert started == ["a"] and radarr.deleted == []


def test_a_release_that_is_gone_again_keeps_no_room(radarr, monkeypatch):
    from tiering.offload import state as st
    day, w = _day(radarr)
    monkeypatch.setattr(st, "kv_get", lambda db, k, d=None: w.kv.get(k, d))
    day.rows = [90]
    w.process(LOST_A)
    assert rd.waiting(None) == 40
    day.rows, radarr.releases = [], []
    w.process([], now=NOW + 3601)
    assert rd.waiting(None) == 0 and not rd.held(w.rd.pending(None)["a"])


@pytest.mark.parametrize("ago", [3500, 3700])
def test_a_file_opened_within_the_hour_is_not_held_up_by_the_days_limit(radarr, ago):
    day, w = _day(radarr, cap=50)
    day.rows = [50]
    w.process(LOST_A)
    w.clock_now = NOW + 100
    w.rd.asked(None, "a")
    w.process([], now=NOW + 100 + ago)
    assert bool(radarr.deleted) is (ago == 3500) and day.rows == [50]


@pytest.mark.parametrize("first", ["took nothing", "failed"])
def test_each_search_that_can_download_has_one_booking(radarr, first, monkeypatch):
    """A repeat after three days, or one after a search that did not go through, books again; and it waits for room."""
    from tiering.offload import state as st
    day, w = _day(radarr, cap=50)
    monkeypatch.setattr(st, "kv_get", lambda db, k, d=None: w.kv.get(k, d))
    real, n = w.rd.arrs.search, []
    w.rd.arrs.search = lambda ent: n.append(1) or (real(ent) if first != "failed" or len(n) > 1
                                                   else (_ for _ in ()).throw(rd.ArrError("status 503")))
    w.process(LOST_A)
    assert radarr.deleted and len(n) == 1 and day.rows == ([40] if first != "failed" else [])
    day.rows = [50]  # another day, full of something else
    later = NOW + (4 * 86400 if first != "failed" else 60)

    def again(now):
        w.rd.track(None, now) if first != "failed" else w.rd._resume(None, now)
    again(later)
    assert len(n) == 1 and day.rows == [50] and rd.waiting(None) == 40
    assert not w.kv["redownloads"]["a"].get("search_fails")
    day.rows = []
    again(later + 3600)
    assert len(n) == 2 and day.rows == [40] and rd.waiting(None) == 0
    again(later + 7200)
    assert len(n) == 2 and day.rows == [40]


@pytest.mark.parametrize("earlier", [0, 2])
def test_more_lost_files_than_a_nights_limit_start_nothing_also_with_a_backup(earlier):
    """Counted is what is open now: a night that finds one more on top of those not mended yet is over the limit too."""
    a = FakeArr(movies=[movie(i, 10 + i, f"/share/Movies/M{i}/M{i}.mkv") for i in range(1, 4)])
    started = []
    try:
        w = W(arrs_for(a), ids=("1", "2", "3"), max_per_night=2, has_restore=lambda row: True,
              restore_start=lambda db, row: started.append(row["id"]) or "busy")
        lost = [{"id": i, "title": i, "articles": 1} for i in ("1", "2", "3")]
        w.process(lost[:earlier])
        assert len(started) == earlier
        w.process(lost[earlier:])
        w.process([], now=NOW + 60)
        assert len(started) == earlier and a.deleted == []
        assert [k for k, _ in w.alerts] == ["mass_loss"]
    finally:
        a.close()


def test_restore_rows_within_the_limit_are_no_mass_loss():
    a = FakeArr(movies=[movie(i, 10 + i, f"/share/Movies/M{i}/M{i}.mkv") for i in range(1, 4)])
    try:
        w = W(arrs_for(a), ids=("1", "2", "3"), max_per_night=3,
              restore_start=lambda db, row: "started", has_restore=lambda row: True)
        w.process([{"id": i, "title": i, "articles": 1} for i in ("1", "2", "3")])
        assert "mass_loss" not in [k for k, _ in w.alerts] and a.deleted == []
    finally:
        a.close()


def test_failed_restore_falls_back_to_the_replacement_release(radarr):
    calls, started = [], []
    w = W(arrs_for(radarr), restore_start=lambda db, row: started.append(row["id"]) or "started",
          has_restore=lambda row: True)
    w.rd.confirm = lambda db, row: calls.append(1) or w.verdict
    w.process(LOST_A, trouble=True)  # no night to delete on: the restore is the only way back now
    assert started == ["a"] and len(calls) == 1 and radarr.deleted == []
    w.rd.restore_result(None, "a", False, "restore refused", now=NOW + 10)
    for i in range(1, 60):  # its hour of back-off, still no night: asked once, nothing deleted or restored
        w.rd.retry_pending(None, NOW + 10 + 60 * i)
    assert started == ["a"] and len(calls) == 2 and radarr.deleted == []
    w.rd.retry_pending(None, NOW + 10 + 3601)
    assert started == ["a", "a"] and len(calls) == 3, "after its back-off the restore is tried again"
    for i in range(2):
        w.rd.restore_result(None, "a", False, "restore refused", now=NOW + 3700 + i)
    w.process([], now=NOW + DAY)
    assert started == ["a", "a"]
    assert radarr.deleted == ["/api/v3/moviefile/10"], "a restore that failed for good is not a way back"


def test_only_non_rejected_other_releases_count(radarr):
    radarr.releases = [{"guid": "x", "title": "r1", "rejected": True},
                       {"guid": "dead", "title": "dead", "rejected": False}]
    w = W(arrs_for(radarr))
    w.state.rows["a"].update(guid="dead", release_name="dead")
    w.process(LOST_A)
    assert radarr.deleted == [] and radarr.commands == [], "rejected releases and the dead one are no way back"
    assert ("lost_no_way_back", "a") in w.alerts
    radarr.releases.append({"guid": "ok", "title": "other", "rejected": False})
    w.process([], now=NOW + DAY)
    assert radarr.deleted == ["/api/v3/moviefile/10"]


def test_one_unconfirmed_verdict_never_deletes(radarr):
    w = W(arrs_for(radarr), confirm_delay_s=3600.0)
    w.process(LOST_A)
    assert radarr.deleted == [] and "lost_unconfirmed" in w.kinds()
    w.process([], now=NOW + 60)
    assert radarr.deleted == [], "the second verdict must come an hour later"
    w.verdict = "unsure"
    w.process([], now=NOW + 7200)
    assert radarr.deleted == []
    w.verdict = "gone"
    w.process([], now=NOW + 7900)
    assert radarr.deleted == ["/api/v3/moviefile/10"]


def test_a_copy_that_read_right_in_between_starts_the_two_looks_again(radarr):
    import contextlib
    held = [False]

    @contextlib.contextmanager
    def id_lock(db, id):
        yield held[0]

    w = W(arrs_for(radarr), confirm_delay_s=3600.0, id_lock=id_lock)
    w.process(LOST_A)  # the first look: gone
    w.verdict = "readable"
    w.process([], now=NOW + 3700)  # it reads right, but a promote holds the row: it stays on the list
    assert "a" in w.rd.pending(None) and radarr.deleted == []
    w.verdict, held[0] = "gone", True
    w.process([], now=NOW + 4400)
    assert radarr.deleted == [], "one gone after a readable is a first look again"
    w.process([], now=NOW + 4400 + 3700)
    assert radarr.deleted == ["/api/v3/moviefile/10"]


def test_a_copy_that_reads_right_again_goes_back_to_offloaded(radarr):
    w = W(arrs_for(radarr))
    w.state.rows["a"].update(state="failed", restore_note="lost: re-download pending")
    w.verdict = "readable"
    w.rd.mark_lost(None, "a", "a", "x")
    w.process([])
    assert w.state.rows["a"]["state"] == "offloaded" and radarr.deleted == []
    assert "a" not in w.rd.pending(None) and "lost_recovered" in w.kinds()


def test_no_confirm_wired_means_nothing_is_deleted(radarr):
    w = W(arrs_for(radarr), confirm=None)
    w.rd.confirm = None
    w.process(LOST_A)
    assert radarr.deleted == []


def test_someone_watching_means_no_delete(radarr):
    watching = {"v": True}
    w = W(arrs_for(radarr), watching=lambda id: watching["v"])
    w.process(LOST_A)
    assert radarr.deleted == []
    watching["v"] = False
    w.process([], now=NOW + 60)
    assert radarr.deleted == ["/api/v3/moviefile/10"]


def test_pending_row_marked_after_the_nightly_pass_rechecks_the_guards(radarr):
    w = W(arrs_for(radarr))
    w.process([])  # a clean night: redownload_guard_day = today
    w.healthy = False
    w.rd.mark_lost(None, "a", "a", "remote unreadable")
    w.rd.retry_pending(None, NOW + 3600)
    assert radarr.deleted == [] and "a" in w.rd.pending(None)
    w.healthy = True
    w.rd.retry_pending(None, NOW + 7200)
    assert radarr.deleted == ["/api/v3/moviefile/10"]


def test_failed_arr_delete_leaves_the_row_offloaded(radarr):
    radarr.delete_fails_if = lambda: True
    w = W(arrs_for(radarr))
    w.process(LOST_A)
    assert "redownload_error" in w.kinds()
    assert w.state.rows["a"]["state"] == "offloaded"
    assert "a" not in w.kv.get("redownloads", {}), "no request exists for a delete that did not happen"


def test_crash_after_the_delete_still_ends_in_a_search(radarr):
    w = W(arrs_for(radarr))
    real = w.state.log_event

    def crash(db, id, kind, detail=None):
        if kind == "redownload_requested":
            raise RuntimeError("disk full")
        return real(db, id, kind, detail)
    w.state.log_event = crash
    with pytest.raises(RuntimeError):
        w.process(LOST_A)
    assert radarr.deleted == ["/api/v3/moviefile/10"]
    assert "a" in w.kv["redownloads"], "the intent was written before the delete"
    w.state.log_event = real
    w.rd.retry_pending(None, NOW + 60)  # the next pass asks the arr: the file record is gone
    assert radarr.commands == [{"name": "MoviesSearch", "movieIds": [1]}]
    assert w.state.rows["a"]["restore_note"] == rd.NOTE_REQUESTED
    assert "a" not in w.rd.pending(None)


def test_crash_before_the_delete_rolls_back_and_puts_l_back(radarr):
    w = W(arrs_for(radarr))
    back = []
    w.rd.reattach = lambda link: back.append(link)
    w.kv["redownloads"] = {"a": {"kind": "radarr", "client": 0, "ids": [1], "file_id": 10, "title": "t",
                                 "deleted": False, "searches": 0, "last_search": None,
                                 "l_link": ["/p", "/t"]}}
    w.rd.retry_pending(None, NOW + 60)
    assert back == [["/p", "/t"]] and "a" not in w.kv["redownloads"]
    assert radarr.deleted == [] and w.state.rows["a"]["state"] == "offloaded"


def test_unconfirmed_request_is_not_taken_for_done_by_track(radarr):
    w = W(arrs_for(radarr))
    w.kv["redownloads"] = {"a": {"kind": "radarr", "client": 0, "ids": [1], "title": "t",
                                 "deleted": False, "searches": 0, "last_search": None}}
    w.rd.track(None, NOW)
    assert w.kv["redownloads"]["a"]["deleted"] is False and "redownload_done" not in w.kinds()


def test_id_lock_held_elsewhere_means_no_delete(radarr):
    import contextlib

    held = {"v": False}

    @contextlib.contextmanager
    def lock(db, id):
        yield not held["v"]
    w = W(arrs_for(radarr), id_lock=lock)
    held["v"] = True  # a promote holds the row
    w.process(LOST_A)
    assert radarr.deleted == [] and w.state.rows["a"]["state"] == "offloaded"
    held["v"] = False
    w.process([], now=NOW + 60)
    assert radarr.deleted == [], "not confirmed again for 10 min: each confirm is a full STAT"
    w.process([], now=NOW + 601)
    assert radarr.deleted == ["/api/v3/moviefile/10"]


def test_l_missing_with_a_replacement_file_in_the_arr_deletes_nothing(radarr):
    """After a re-download the arr's new file has another name. The old row's L is missing, but the arr's
    file for the title is the replacement: it is never deleted and searched for again."""
    radarr.movies[0]["movieFile"] = {"id": 11, "path": "/share/Movies/Film (2020)/Film.2160p.mkv"}
    w = W(arrs_for(radarr), l_missing=lambda row: True)
    w.l_ok_ids = set()
    w.process(LOST_A)
    assert radarr.deleted == [] and radarr.commands == []
    assert "a" not in w.rd.pending(None)


def test_l_missing_without_any_arr_file_still_searches(radarr):
    radarr.movies[0].pop("movieFile")
    radarr.movies[0]["hasFile"] = False
    w = W(arrs_for(radarr), l_missing=lambda row: True)
    w.l_ok_ids = set()
    w.process(LOST_A)
    assert radarr.deleted == [] and radarr.commands == [{"name": "MoviesSearch", "movieIds": [1]}]


def test_intent_is_on_disk_when_the_run_dies_right_after_the_arr_delete(radarr):
    w = W(arrs_for(radarr))
    real = w.rd.arrs.delete_file

    def die_after(item):
        real(item)  # the arr took the delete
        raise RuntimeError("killed")
    w.rd.arrs.delete_file = die_after
    with pytest.raises(RuntimeError):
        w.process(LOST_A)
    assert radarr.deleted == ["/api/v3/moviefile/10"]
    assert w.kv["redownloads"]["a"]["deleted"] is False, "the intent was written before the delete"
    assert radarr.commands == []
    w.rd.arrs.delete_file = real
    w.rd.retry_pending(None, NOW + 60)  # file_gone: the delete happened, now the search
    assert radarr.commands == [{"name": "MoviesSearch", "movieIds": [1]}]
    assert w.kv["redownloads"]["a"]["deleted"] is True


def test_a_failing_search_after_the_delete_is_retried_with_a_back_off_and_alerts_once(radarr):
    w = W(arrs_for(radarr))
    real = w.rd.arrs.search
    calls = []

    def flaky(item):
        calls.append(1)
        raise rd.ArrError("arr restarting")
    w.rd.arrs.search = flaky
    w.process(LOST_A)
    assert radarr.deleted == ["/api/v3/moviefile/10"] and len(calls) == 1
    assert w.alerts.count(("redownload_requested", "a")) == 1
    for i in range(1, 6):  # every pass of the runner
        w.rd.retry_pending(None, NOW + 40 * i)
    assert w.alerts.count(("redownload_requested", "a")) == 1
    assert w.kinds().count("redownload_requested") == 1
    assert len(calls) <= 3, "the search is retried with a back-off, not on every pass"
    w.rd.arrs.search = real
    w.rd.retry_pending(None, NOW + 100000)
    assert radarr.commands == [{"name": "MoviesSearch", "movieIds": [1]}]
    assert w.alerts.count(("redownload_requested", "a")) == 1


# ---- round 2: lock scope, a title the arr does not have, STAT cadence, L missing

def test_confirm_does_not_hold_the_lock_the_main_pass_takes_to_mark_a_row():
    import threading
    a = FakeArr(movies=[movie()])
    try:
        w = W(arrs_for(a), ids=("a", "b"), restore_start=None)
        w.state.rows["b"].update(lib_path="/share/Movies/B/B.mkv")
        w.state.rows["b"]["imdb_id"] = "tt1"
        started, release = threading.Event(), threading.Event()

        def slow(db, row):
            started.set()
            release.wait(10)
            return "unsure"
        w.rd.confirm = slow
        w.rd.mark_lost(None, "a", "a", "x")
        t = threading.Thread(target=lambda: w.rd.retry_pending(None, NOW + 1), daemon=True)
        t.start()
        assert started.wait(5)
        done = []
        m = threading.Thread(target=lambda: done.append(w.rd.mark_lost(None, "b", "a", "y")), daemon=True)
        m.start()
        m.join(2)
        waited = list(done)
        release.set()
        t.join(5)
        m.join(5)
        assert waited == [True], "mark_lost waited for the confirm"
        assert "b" in w.rd.pending(None)
    finally:
        a.close()


def test_a_confirmed_row_the_arr_has_no_item_for_is_let_go_with_one_alert():
    a = FakeArr()
    try:
        w = W(arrs_for(a))
        calls = []
        w.rd.confirm = lambda db, row: calls.append(1) or "gone"
        w.rd.mark_lost(None, "a", "a", "x")
        for i in range(60):
            w.rd.retry_pending(None, NOW + 60 * i)
        # one guard night is enough for retry_pending to delete on
        w.process([], now=NOW)
        for i in range(1, 80):
            w.rd.retry_pending(None, NOW + 3600 * 2 * i)
        assert "a" not in w.rd.pending(None), "the row stays pending forever"
        assert w.state.rows["a"]["restore_note"] == rd.NOTE_NO_ITEM
        assert len(calls) <= rd.NO_ITEM_TRIES + 2, len(calls)
        assert [k for k, _ in w.alerts].count("lost_no_way_back") == 1
        assert w.rd.mark_lost(None, "a", "a", "again") is False, "a row let go is not marked again"
        assert a.deleted == [] and a.commands == []
    finally:
        a.close()


def test_the_full_stat_is_not_repeated_every_pass_inside_the_confirm_delay():
    a = FakeArr(movies=[movie()])
    try:
        calls = []
        w = W(arrs_for(a), confirm_delay_s=3600.0)
        w.rd.confirm = lambda db, row: calls.append(1) or "gone"
        w.process(LOST_A)
        for i in range(1, 60):  # one pass a minute through the delay
            w.rd.retry_pending(None, NOW + 60 * i)
        assert len(calls) == 1, calls
        assert a.deleted == []
        w.rd.retry_pending(None, NOW + 3601)
        assert len(calls) == 2 and a.deleted == ["/api/v3/moviefile/10"]
    finally:
        a.close()


def test_mass_loss_confirms_each_row_once_a_day_not_every_pass():
    a = FakeArr(movies=[movie(i, 10 + i, f"/share/Movies/M{i}/M{i}.mkv") for i in range(1, 5)])
    try:
        ids = ("1", "2", "3", "4")
        calls = []
        w = W(arrs_for(a), ids=ids, max_per_night=3)
        w.rd.confirm = lambda db, row: calls.append(row["id"]) or "gone"
        w.process([{"id": i, "title": i, "articles": 1} for i in ids])
        for i in range(1, 11):
            w.rd.retry_pending(None, NOW + 60 * i)
        assert len(calls) <= 4, calls
        assert a.deleted == []
    finally:
        a.close()


def test_l_missing_asks_the_arr_before_restoring_and_an_upgrade_is_not_overwritten(radarr):
    """The arr imported an upgrade under another name: the old release is not restored beside it."""
    radarr.movies[0]["movieFile"] = {"id": 11, "path": "/share/Movies/Film (2020)/Film.Upgrade.2160p.mkv"}
    started = []
    w = W(arrs_for(radarr), l_missing=lambda row: True, has_restore=lambda row: True,
          restore_start=lambda db, row: started.append(row["id"]) or "started")
    w.l_ok_ids = set()
    w.process(LOST_A)
    assert started == [] and radarr.deleted == [] and radarr.commands == []
    assert "a" not in w.rd.pending(None)
    assert w.state.rows["a"]["restore_note"] == rd.NOTE_REPLACED


def test_l_missing_for_a_title_the_arr_deleted_is_not_restored():
    a = FakeArr()
    try:
        started = []
        w = W(arrs_for(a), l_missing=lambda row: True, has_restore=lambda row: True,
              restore_start=lambda db, row: started.append(row["id"]) or "started")
        w.l_ok_ids = set()
        w.process(LOST_A)
        assert started == [] and "a" not in w.rd.pending(None)
        assert w.state.rows["a"]["restore_note"] == rd.NOTE_NO_ITEM
    finally:
        a.close()


def test_l_missing_with_a_title_in_the_arr_and_no_file_is_still_restored(radarr):
    radarr.movies[0].pop("movieFile")
    radarr.movies[0]["hasFile"] = False
    started = []
    w = W(arrs_for(radarr), l_missing=lambda row: True, has_restore=lambda row: True,
          restore_start=lambda db, row: started.append(row["id"]) or "started")
    w.l_ok_ids = set()
    w.process(LOST_A)
    assert started == ["a"]


# ---- review round 3: rows that left the flow, the cadence during a restore, a missing L and the arr


def _taken_back(w, id):
    """A pending lost row whose path register released: the arr imported a real file at L."""
    w.state.rows[id].update(state="failed", restore_note=rd.NOTE_PENDING)
    assert w.rd.mark_lost(None, id, "a", "x")
    w.state.rows[id].update(lib_path=None, restore_note=rd.NOTE_DONE)
    w.l_ok_ids.discard(id)


def test_a_row_register_took_back_leaves_the_pending_list_and_is_never_confirmed(radarr):
    w = W(arrs_for(radarr))
    calls = []
    w.rd.confirm = lambda db, row: calls.append(1) or "readable"
    _taken_back(w, "a")
    w.process([])  # a night that passed the guards: deleting would be allowed
    for i in range(1, 3 * 144):  # three days of passes, 10 min apart
        w.rd.retry_pending(None, NOW + 600 * i)
    assert "a" not in w.rd.pending(None)
    assert calls == [], "a full STAT every 10 min for a row that is no longer lost"
    assert w.state.rows["a"]["restore_note"] == rd.NOTE_DONE and radarr.deleted == []


def test_rows_register_took_back_do_not_count_toward_mass_loss():
    a = FakeArr(movies=[movie(i, 10 + i, f"/share/Movies/M{i}/M{i}.mkv") for i in range(1, 4)])
    try:
        w = W(arrs_for(a), ids=("1", "2", "3"), max_per_night=1)
        _taken_back(w, "1")
        _taken_back(w, "2")
        w.process([{"id": "3", "title": "3", "articles": 1}])
        assert "mass_loss" not in [k for k, _ in w.alerts]
        assert a.deleted == ["/api/v3/moviefile/13"], "the one row still lost is acted on"
        assert w.rd.pending(None) == {}
    finally:
        a.close()


def test_another_file_at_l_ends_the_flow_for_a_copy_that_reads_right(radarr):
    calls = []
    w = W(arrs_for(radarr), l_foreign=lambda row: True)
    w.state.rows["a"].update(state="failed", restore_note=rd.NOTE_PENDING)
    w.l_ok_ids = set()
    w.rd.confirm = lambda db, row: calls.append(1) or "readable"
    w.rd.mark_lost(None, "a", "a", "x")
    for i in range(144):
        w.rd.retry_pending(None, NOW + 600 * i)
    assert "a" not in w.rd.pending(None) and calls == []
    assert w.state.rows["a"]["restore_note"] == rd.NOTE_L_OTHER
    assert w.state.rows["a"]["state"] == "failed" and radarr.deleted == []
    assert w.rd.mark_lost(None, "a", "a", "again") is False, "a row let go is not marked again"


def test_l_that_is_not_this_rows_link_is_never_restored_over(radarr):
    """L is there but is not this row's link (nor missing): the restore would refuse it try after try,
    so it is never started; the row leaves the list with one event."""
    started = []
    w = W(arrs_for(radarr), has_restore=lambda row: True,
          restore_start=lambda db, row: started.append(row["id"]) or "started")
    w.l_ok_ids = set()
    w.process(LOST_A)
    for i in range(1, 30):
        w.process([], now=NOW + 3600 * i)
    assert started == [] and radarr.deleted == [] and radarr.commands == []
    assert "a" not in w.rd.pending(None)
    assert [e[2]["reason"] for e in w.state.events if e[1] == "redownload_skipped"] == \
        ["L is not the tierfs symlink for this row"]


def test_another_file_at_l_is_never_restored_over_and_the_restore_tries_are_kept(radarr):
    started = []
    w = W(arrs_for(radarr), has_restore=lambda row: True, l_foreign=lambda row: True,
          restore_start=lambda db, row: started.append(row["id"]) or "started")
    w.l_ok_ids = set()
    w.process(LOST_A)
    assert started == [] and "a" not in w.rd.pending(None)
    assert w.kv.get("lost_restore", {}) == {}
    assert [e[2]["reason"] for e in w.state.events if e[1] == "redownload_skipped"] == ["another file is at L"]


def test_no_full_stat_while_a_restore_runs_and_a_failed_one_hands_the_row_to_the_arr(radarr):
    calls, started = [], []
    w = W(arrs_for(radarr), has_restore=lambda row: True,
          restore_start=lambda db, row: started.append(row["id"]) or "started")
    w.rd.confirm = lambda db, row: calls.append(w.verdict) or w.verdict
    w.process(LOST_A)
    assert calls == ["gone"] and started == ["a"]
    w.verdict = "readable"  # a readable verdict mid-restore would flip the row under the restore
    for i in range(1, 6 * 60):  # one pass a minute while the restore runs (under its 6 h)
        w.rd.retry_pending(None, NOW + 60 * i)
    assert len(calls) == 1, len(calls)
    assert w.state.rows["a"]["state"] == "offloaded" and "a" in w.rd.pending(None)
    assert radarr.deleted == [] and radarr.commands == []
    t = NOW + 6 * 3600
    w.rd.restore_result(None, "a", False, "restore refused", now=t)
    w.verdict = "gone"
    w.rd.retry_pending(None, t + 60)
    # the failed restore does not leave the confirmed loss missing for its hour of back-off: the row
    # is confirmed once more and goes to the arr, and the restore is not started again
    assert len(calls) == 2 and started == ["a"]
    assert radarr.deleted == ["/api/v3/moviefile/10"]
    assert radarr.commands == [{"name": "MoviesSearch", "movieIds": [1]}]
    assert "a" not in w.rd.pending(None)
    for i in range(2, 90):
        w.rd.retry_pending(None, t + 60 * i)
    assert len(calls) == 2 and started == ["a"], "a requested row is neither confirmed nor restored again"


def test_a_restore_that_ended_well_drops_the_row_without_a_confirm(radarr):
    calls = []
    w = W(arrs_for(radarr), has_restore=lambda row: True, restore_start=lambda db, row: "started")
    w.rd.confirm = lambda db, row: calls.append(1) or "gone"
    w.process(LOST_A)
    w.rd.restore_result(None, "a", True, "", now=NOW + 60)
    w.rd.retry_pending(None, NOW + 120)
    assert calls == [1] and "a" not in w.rd.pending(None)


def test_an_unclear_answer_is_asked_again_with_a_doubling_back_off(radarr):
    calls = []
    w = W(arrs_for(radarr))
    w.verdict = "unsure"
    w.rd.confirm = lambda db, row: calls.append(1) or w.verdict
    w.process(LOST_A)
    for i in range(1, 24 * 60):  # one pass a minute for a day
        w.rd.retry_pending(None, NOW + 60 * i)
    # 10, 20, 40 min ... a day: 9 asks, not 144
    assert len(calls) <= 10, len(calls)
    assert radarr.deleted == []


def test_a_copy_that_reads_right_with_l_missing_is_not_relinked_for_a_title_the_arr_deleted():
    a = FakeArr()
    try:
        relinked = []
        w = W(arrs_for(a), l_missing=lambda row: True, relink_l=lambda row: relinked.append(1) or True)
        w.l_ok_ids = set()
        w.verdict = "readable"
        w.process(LOST_A)
        assert relinked == [], "a title deleted in the arr came back"
        assert w.state.rows["a"]["restore_note"] == rd.NOTE_NO_ITEM and "a" not in w.rd.pending(None)
        assert a.deleted == [] and a.commands == []
    finally:
        a.close()


def test_a_copy_that_reads_right_with_l_missing_is_not_relinked_beside_an_upgrade(radarr):
    radarr.movies[0]["movieFile"] = {"id": 11, "path": "/share/Movies/Film (2020)/Film.Upgrade.2160p.mkv"}
    relinked = []
    w = W(arrs_for(radarr), l_missing=lambda row: True, relink_l=lambda row: relinked.append(1) or True)
    w.l_ok_ids = set()
    w.verdict = "readable"
    w.process(LOST_A)
    assert relinked == [], "the old release would sit beside the upgrade"
    assert w.state.rows["a"]["restore_note"] == rd.NOTE_REPLACED and "a" not in w.rd.pending(None)
    assert radarr.deleted == [] and radarr.commands == []


def test_a_copy_that_reads_right_with_l_missing_is_relinked_under_the_id_lock(radarr):
    """The arr still holds the file at L: L goes back, under the row's id lock (not while a restore
    or promote holds it)."""
    import contextlib

    held, relinked = {"v": True}, []

    @contextlib.contextmanager
    def lock(db, id):
        yield not held["v"]
    w = W(arrs_for(radarr), l_missing=lambda row: True, id_lock=lock,
          relink_l=lambda row: relinked.append(row["id"]) or True)
    w.state.rows["a"].update(state="failed", restore_note=rd.NOTE_PENDING)
    w.l_ok_ids = set()
    w.verdict = "readable"
    w.rd.mark_lost(None, "a", "a", "x")
    w.process([])
    assert relinked == [] and w.state.rows["a"]["state"] == "failed", "the lock holder is left alone"
    held["v"] = False
    w.process([], now=NOW + 601)
    assert relinked == ["a"] and w.state.rows["a"]["state"] == "offloaded"
    assert "a" not in w.rd.pending(None) and ("lost_recovered", "a") in w.alerts


def test_a_copy_that_reads_right_but_l_cannot_be_told_alerts_once_and_backs_off(radarr):
    calls = []
    w = W(arrs_for(radarr))
    w.l_ok_ids = set()
    w.rd.confirm = lambda db, row: calls.append(1) or "readable"
    w.process(LOST_A)
    for i in range(1, 24 * 60):
        w.rd.retry_pending(None, NOW + 60 * i)
    assert len(calls) <= 10, len(calls)
    assert [k for k, _ in w.alerts].count("lost_recover_blocked") == 1
    assert w.state.rows["a"]["state"] == "offloaded" and radarr.deleted == []
