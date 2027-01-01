"""What stays on disk after a play, the order of what is fetched ahead, the speed of it and the room it leaves."""
import os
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
    monkeypatch.setattr(runner.pacing, "ask", lambda n, watched=False: asked.append((n, watched)))
    inner = SimpleNamespace(read_range=lambda r, o, n: b"x" * n, read_articles=lambda r, o, n: b"y" * n, close=lambda: "closed")
    on = [True]
    rd = runner._Paced(inner, lambda: on[0])
    assert rd.read_range("r", 0, 5) == b"xxxxx" and rd.read_articles("r", 0, 7) == b"y" * 7 and rd.close() == "closed"
    on[0] = False
    rd.read_range("r", 0, 3)
    assert asked == [(5, True), (7, True), (3, False)]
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
