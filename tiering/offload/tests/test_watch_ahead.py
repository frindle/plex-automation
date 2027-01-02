"""What stays on disk after a play, the order of what is fetched ahead, the speed of it and the room it leaves."""
import os
import threading
from collections import deque
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402

from offload import hotset, pacing, runner  # noqa: E402
from offload.hotset import DAY, plan_actions  # noqa: E402
from test_hotset import NOW, movie, play, season, want  # noqa: E402


def test_a_play_keeps_the_file_half_a_year_not_two_months():
    items = [movie(1), movie(2)]
    d = want(items, plays=[play(1, NOW - 170 * DAY), play(2, NOW - 190 * DAY)], cfg=hotset.Cfg())
    assert "1" in d and "2" not in d


def _promotes(items, plays=None, sessions=()):
    d = want(items, plays=plays or [], sessions=sessions)
    return [(a.rating_key, a.reason) for a in plan_actions(d, set(d), set(), NOW)]


def test_the_next_five_go_first_in_order_across_the_end_of_a_season_and_over_a_missing_season():
    # season 2 is missing, season 0 has a special; the viewer is at S1E9 of 10
    items = season(7, 1, 10, 100) + season(7, 3, 6, 300) + season(7, 0, 2, 900)
    order = [rk for rk, _ in _promotes(items, plays=[play(108, NOW - DAY)])]
    assert order[:5] == ["109", "300", "301", "302", "303"]  # S1E10, then S3E1..4
    rest = order[5:]
    assert "900" not in order  # the special is never pulled in
    assert "304" not in order  # beyond the next five, the missing season 2 is not stood in for
    assert rest and all(r.startswith("1") for r in rest)  # the rest of the season comes after the five


def test_the_next_season_is_not_pulled_while_the_viewer_is_far_from_its_end():
    items = season(7, 1, 10, 100) + season(7, 2, 10, 200)
    got = [rk for rk, _ in _promotes(items, plays=[play(101, NOW - DAY)])]
    assert got[:5] == ["102", "103", "104", "105", "106"] and not any(r.startswith("2") for r in got)


def test_a_special_played_pulls_nothing_next():
    items = season(7, 1, 3, 100) + season(7, 0, 2, 900)
    assert hotset.next_episodes(items, "900") == []


def test_the_order_of_a_live_season_is_next_five_first():
    items = season(7, 1, 10, 100) + season(7, 3, 6, 300)
    by_rk = {i["ratingKey"]: i for i in items}
    acts = [hotset.Action("promote", rk, "season", 3) for rk in by_rk]
    out = runner.Runner._order_promotes(acts, by_rk, [{"ratingKey": "108"}])
    assert [a.rating_key for a in out][:6] == ["108", "109", "300", "301", "302", "303"]


# ---- the line

class Clock:
    def __init__(self):
        self.t = 1000.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


MIB = 1 << 20


def test_what_nobody_watches_is_held_to_100_mbit_and_a_watched_file_to_500():
    c = Clock()
    line = pacing.Line(clock=c.now, sleep=c.sleep)
    assert (pacing.AHEAD_MBIT, pacing.WATCHED_MBIT) == (100, 500)
    t0 = c.t
    for _ in range(101):
        line.ask(8 * MIB)  # 100 chunks after the first one
    assert (c.t - t0) == pytest.approx(100 * 8 * MIB / 12.5e6)
    t1 = c.t
    for _ in range(101):
        line.ask(8 * MIB, watched=True)
    assert (c.t - t1) == pytest.approx(100 * 8 * MIB / 62.5e6)


def test_the_unwatched_line_gives_way_while_a_viewer_keeps_asking():
    c = Clock()
    asks = []
    line = pacing.Line(clock=c.now, sleep=lambda s: (c.sleep(s), viewer()))

    def viewer():  # the viewer reads on during each wait, until 5 reads are done
        if len(asks) < 5:
            asks.append(c.t)
            line.ask(MIB, watched=True)
    line.ask(MIB, watched=True)
    start = c.t
    line.ask(MIB)
    assert len(asks) == 5 and c.t - start >= pacing.GIVE_WAY_S
    assert c.t >= asks[-1] + pacing.GIVE_WAY_S - 1e-6  # it went on only GIVE_WAY_S after the last viewer read


def test_no_limit_when_a_speed_is_zero():
    c = Clock()
    line = pacing.Line(0, 0, clock=c.now, sleep=c.sleep)
    for _ in range(10):
        line.ask(64 * MIB)
    for _ in range(10):
        line.ask(64 * MIB, watched=True)
    assert c.t == 1000.0


def test_every_read_of_a_promote_asks_for_its_bytes_through_both_readers(monkeypatch):
    asked = []
    monkeypatch.setattr(runner.pacing, "ask", lambda n, watched=False: asked.append((n, watched() if callable(watched) else watched, callable(watched))))
    inner = SimpleNamespace(read_range=lambda r, o, n: b"x" * n, read_articles=lambda r, o, n: b"y" * n, close=lambda: "closed")
    on = [True]
    rd = runner._Paced(inner, lambda: on[0])
    assert rd.read_range("r", 0, 5) == b"xxxxx" and rd.read_articles("r", 0, 7) == b"y" * 7 and rd.close() == "closed"
    on[0] = False
    rd.read_range("r", 0, 3)
    assert asked == [(5, True, True), (7, True, True), (3, False, True)]  # a callable: asked again at each wait
    asked.clear()
    runner._Paced(inner, None).read_range("r", 0, 9)  # a by-hand command: no limit
    assert asked == []


def test_a_disk_is_never_filled_by_a_fetch_nobody_waits_for(monkeypatch):
    GB = 10**9
    me = SimpleNamespace(cfg=SimpleNamespace(ahead_keep_free_gb=200.0), _find_disk=lambda cur: ["/mnt/disk1/a/b.mkv"])
    row = {"size": 60 * GB, "head_len": 5 * GB, "tail_len": 5 * GB}  # 50 GB to fetch
    for free, want_ in ((300 * GB, False), (240 * GB, True)):
        monkeypatch.setattr(runner.shutil, "disk_usage", lambda p, f=free: SimpleNamespace(free=f, total=8000 * GB))
        assert runner.Runner._ahead_no_room(me, row) is want_
    monkeypatch.setattr(runner.shutil, "disk_usage", lambda p: SimpleNamespace(free=60 * GB, total=500 * GB))  # 5% of 500 = 25 GB kept
    assert runner.Runner._ahead_no_room(me, row) is True
    assert runner.Runner._ahead_no_room(me, {**row, "size": 40 * GB}) is False


# ---- review fixes

def test_compose_and_example_default_to_half_a_year():
    root = os.path.join(os.path.dirname(__file__), "..", "..", "..")
    assert "TIERING_IDLE_DAYS:-182}" in open(os.path.join(root, "docker-compose.tiering.yml")).read()
    assert "TIERING_IDLE_DAYS=182" in open(os.path.join(root, ".env.example")).read()


def test_a_chunk_waiting_behind_a_viewer_goes_at_once_when_its_file_is_played():
    c, played = Clock(), []
    line = pacing.Line(clock=c.now, sleep=lambda s: (c.sleep(s), played.append(1)))
    line.ask(MIB, watched=True)  # a viewer of another file holds the line
    t0 = c.t
    line.ask(MIB, watched=lambda: len(played) >= 1)  # ...and this file is played during the wait
    assert c.t - t0 < pacing.GIVE_WAY_S


def _me(**kw):
    base = dict(mu=threading.Lock(), promote_todo=deque(), promote_running=set(), cfg=SimpleNamespace(qualify_full_read=False, promote_concurrency=2),
                test_marked={}, ahead_holding=set(), ahead_idle=set(), promote_key={}, _urgent=lambda i: False)
    base.update(kw)
    return SimpleNamespace(**base)


def test_only_the_promote_that_runs_or_is_watched_holds_a_disk():
    me = _me(promote_running={"run", "refused"}, ahead_holding={"run"}, ahead_idle={"refused", "wait"},
             promote_key={"run": "d1", "refused": "d2", "wait": "d3", "viewer": "d4", "q1": "d5", "q2": "d6"},
             _urgent=lambda i: i == "viewer")
    assert runner.Runner._promote_disks(me, ["run", "refused", "wait", "viewer"]) == {"d1", "?"}


def test_a_queued_promote_holds_its_disk_only_while_a_worker_is_free_to_take_it():
    me = _me(promote_running={"run"}, ahead_holding={"run"}, promote_key={"run": "d1", "q1": "d2", "q2": "d3", "q3": "d4"})
    assert runner.Runner._promote_disks(me, ["q1", "q2", "q3"]) == {"d1", "d2"}  # one free worker: the first queued row only


def test_a_row_that_is_not_a_next_episode_does_not_sit_on_a_worker_waiting_for_the_slot():
    class Db:
        pass
    me = _me(state=SimpleNamespace(get=lambda db, id: {"state": "offloaded", "stub_path": "x"}), _unservable=lambda r: False,
             _hash_pending=lambda i: False, hash_waiting=set(), flagged=set(), _ahead_no_room=lambda r: False, ahead_first=set(),
             ahead_first_n=0, ahead_slot=threading.Lock(), want_off={}, watched={}, page_fix=set(), reader_stub={}, promote_dev={},
             paced={}, reader_seen={}, promote_started={}, deps=SimpleNamespace(promote=lambda *a, **k: pytest.fail("ran")))
    me.ahead_slot.acquire()  # a film holds the slot
    runner.Runner._promote_one(me, Db(), "ep", {"state": "offloaded"})
    assert "ep" in me.ahead_idle and "ep" not in me.ahead_holding and me.ahead_slot.locked()


def test_the_on_deck_episode_goes_before_its_followers_and_a_film_stays_behind():
    items = season(7, 1, 12, 100) + [movie(900)]
    d = want(items, deck=[{"ratingKey": "105"}, {"ratingKey": "900"}])
    order = [(a.rating_key, a.priority) for a in plan_actions(d, set(d), set(), NOW)]
    assert order[:6] == [("105", 1), ("106", 1), ("107", 1), ("108", 1), ("109", 1), ("110", 1)]
    assert ("900", 2) in order


def test_a_running_download_hands_the_slot_to_a_next_episode_between_chunks():
    me = SimpleNamespace(mu=threading.Lock(), ahead_holding={"x"}, ahead_first=set(), ahead_first_n=1,
                         ahead_slot=threading.Lock(), stop=threading.Event(), _urgent=lambda i: False,
                         promote_started={}, clock=lambda: 1.0)
    me.ahead_slot.acquire()
    t = threading.Thread(target=runner.Runner._give_way, args=(me, "x"))
    t.start()
    assert me.ahead_slot.acquire(timeout=5)  # the next episode takes the slot
    me.ahead_first_n = 0
    me.ahead_slot.release()
    t.join(10)
    assert not t.is_alive() and "x" in me.ahead_holding  # and the download resumed when it was done


def test_a_check_waits_for_a_viewer_and_counts_in_no_limit():
    c = Clock()
    line = pacing.Line(clock=c.now, sleep=c.sleep)
    line.ask(100 * MIB)  # booked ahead: 8 s of the unwatched line
    line.give_way()
    assert c.t == 1000.0
    line.ask(MIB, watched=True)
    line.give_way()
    assert c.t == pytest.approx(1000.0 + pacing.GIVE_WAY_S)
