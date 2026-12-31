"""In the daily break (outside the demote window) new offloads start while nobody is watching Plex."""
import os
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", ".."))

from test_runner import Res, World  # noqa: E402

from offload import plex_watch, runner  # noqa: E402

WINDOW = runner.parse_window("22:00-17:00")
BREAK = datetime(2026, 3, 10, 18, 0).timestamp()  # 17:00-22:00 is the break
LATE = datetime(2026, 3, 9, 23, 0).timestamp()  # inside the window, the night before the break
NEXT = datetime(2026, 3, 10, 22, 0, 30).timestamp()  # the next night has begun


def _world(tmp_path, monkeypatch, t=BREAK, n=2, hook=None, **kw):
    if hook:
        def demote(self, db, row, apply):
            hook(self, row)
            self.calls.append(("demote", row["id"]))
            self.state.set_state(db, row["id"], "offloaded")
            return Res(True, "offloaded")
        monkeypatch.setattr(World, "_demote", demote)
    w = World(tmp_path, monkeypatch, clock_t=t, window=WINDOW, break_open=True, **kw)
    for i in range(n):
        w.row(f"m{i}", i, w.movie(i))
    return w


def _sessions(monkeypatch, answer):
    calls = []

    def fake():
        calls.append(1)
        if isinstance(answer[0], Exception):
            raise answer[0]
        return answer[0]
    monkeypatch.setattr(plex_watch, "sessions", fake)
    return calls


def test_nobody_watching_in_the_break_starts_a_demote(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch, n=1)
    w.run()
    assert w.ops("demote") == ["m0"]


def test_a_session_paused_too_or_no_answer_blocks_the_break(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch, n=1)
    r = w.runner
    answer = [[]]
    _sessions(monkeypatch, answer)
    assert r._demote_block(w.clock()) != "outside the demote window"
    for bad in ([{"ratingKey": "1", "file": None}], plex_watch.PlexError("down")):
        answer[0] = bad
        w.clock.t += runner.BREAK_WATCH_TTL + 1
        assert r._demote_block(w.clock()) == "outside the demote window"
    w.sessions = [{"ratingKey": "999"}]  # a whole pass with a viewer: nothing starts
    w.clock.t += runner.BREAK_WATCH_TTL + 1
    answer[0] = [{"ratingKey": "999", "file": None}]
    w.run()
    assert w.ops("demote") == []


def test_a_stream_starting_between_two_files_stops_the_next_one(tmp_path, monkeypatch):
    answer = [[]]

    def hook(world, row):
        answer[0] = [{"ratingKey": "9", "file": None}]  # somebody starts a stream while the first is in hand
        world.clock.t += runner.BREAK_WATCH_TTL + 1
    w = _world(tmp_path, monkeypatch, n=3, hook=hook)
    _sessions(monkeypatch, answer)  # after the world: it patches Plex's calls itself
    w.run()
    assert len(w.ops("demote")) == 1


def test_inside_the_window_plex_is_not_asked_and_the_answer_is_kept_for_a_minute(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch, t=LATE, n=1)
    r = w.runner
    asked = []
    real = r._break_watched
    monkeypatch.setattr(r, "_break_watched", lambda: asked.append(1) or real())
    w.run()
    assert w.ops("demote") == ["m0"] and asked == []
    calls = _sessions(monkeypatch, [[]])
    w.clock.t = BREAK
    r._break_watched()
    r._break_watched()
    assert len(calls) == 1
    w.clock.t += runner.BREAK_WATCH_TTL + 1
    r._break_watched()
    assert len(calls) == 2


def test_the_night_carries_over_the_break_and_rolls_at_the_next_start(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch, t=LATE, n=0)
    r = w.runner
    n = r._tonight(LATE)
    n["bytes"], n["tried"] = 5, ["x"]
    assert r._tonight(BREAK) is n and n["bytes"] == 5 and n["tried"] == ["x"]
    assert r._tonight(NEXT) is not n and r._tonight(NEXT)["bytes"] == 0


def test_no_replacement_starts_in_the_break_and_the_window_finds_the_file_again(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch, n=1)
    started = []
    monkeypatch.setattr(w.runner, "_replace_on", lambda: True)
    monkeypatch.setattr(w.runner, "_replace_one", lambda id, why: started.append(id))
    w.qualify_ok = False
    w.state.rows["m0"]["kind"] = "episode"
    w.run()
    w.runner.join()
    assert w.ops("qualify") == ["m0"], "the demote ran in the break"
    assert started == [] and "nzb_miss" not in w.state.kv and w.ops("demote") == []
    w.clock.t = NEXT
    w.run()
    w.runner.join()
    assert started == ["m0"] and w.state.kv["nzb_miss"].keys() == {"m0"}
