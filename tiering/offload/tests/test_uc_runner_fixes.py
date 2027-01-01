"""Runner fixes: promote order for a live episode, restore before a lost mark, a lost row
whose L is gone. Fakes only (World from test_runner), synthetic paths."""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import test_runner as T  # noqa: E402
from offload.runner import Runner  # noqa: E402
from test_runner_restore import press_play  # noqa: E402

World, Res = T.World, T.Res


class Act:
    def __init__(self, rk):
        self.rating_key = str(rk)


def ep(rk, index, season=2, show="s1"):
    return {"ratingKey": str(rk), "type": "episode", "grandparentRatingKey": show,
            "parentIndex": season, "index": index}


def test_live_episode_promotes_what_plays_next_before_what_was_watched():
    by_rk = {str(i): ep(i, i) for i in range(1, 11)}
    acts = [Act(i) for i in range(1, 11)]
    order = [a.rating_key for a in Runner._order_promotes(acts, by_rk, [{"ratingKey": "8"}])]
    assert order[:3] == ["8", "9", "10"]
    assert order[3:] == [str(i) for i in range(1, 8)]


def test_live_episode_near_season_end_promotes_next_season_opener_before_watched():
    by_rk = {str(i): ep(i, i) for i in range(1, 11)}
    by_rk.update({"21": ep(21, 1, season=3), "22": ep(22, 2, season=3)})
    acts = [Act(i) for i in list(range(1, 11)) + [21, 22]]
    order = [a.rating_key for a in Runner._order_promotes(acts, by_rk, [{"ratingKey": "9"}])]
    assert order[:5] == ["9", "10", "21", "22", "1"]  # the next season plays before the watched ones


def _lost_world(tmp_path, monkeypatch, nzb2=True, enabled=True, **kw):
    w = World(tmp_path, monkeypatch, **kw)
    lib = w.movie(1)
    w.row("a", 1, lib, "failed")
    if nzb2:
        p = tmp_path / "n2.nzb"
        p.write_text("x")
        w.state.rows["a"]["nzb_path2"] = str(p)
    restored, lost = [], []
    w.runner.deps.restore = lambda db, row, apply, keep: (restored.append(row["id"]),
                                                            T.Res(True, "failed"))[1]
    monkeypatch.setattr(w.runner, "redownloader",
                        lambda: type("R", (), {"enabled": enabled,
                                               "mark_lost": lambda s, *a: lost.append(a),
                                               "asked": lambda s, db, id: w.asked.append(id),
                                               "pending": lambda s, db: {}})())
    w.restored, w.lost, w.asked = restored, lost, []
    return w


def test_a_played_file_that_ends_lost_is_marked_as_one_somebody_asked_for(tmp_path, monkeypatch):
    """The day's limit for new copies then does not hold its replacement up (redownload.asked)."""
    w = _lost_world(tmp_path, monkeypatch)
    for played in (False, True):
        if played:
            press_play(w, "a", monkeypatch)
        w.runner._after(w.runner._open(), "a", "promote", Res(False, "failed", 0, "chunk mismatch"))
        w.runner.join()
        assert w.asked == ["a"] * played


def test_mismatch_with_the_lost_flow_on_hands_the_row_to_it(tmp_path, monkeypatch):
    """The lost flow confirms the copy and restores from the restore path itself: the row is marked
    lost, nothing is restored (or deleted) on the spot."""
    w = _lost_world(tmp_path, monkeypatch, auto_restore=True)
    w.runner._after(w.runner._open(), "a", "promote", Res(False, "failed", 0, "chunk mismatch"))
    w.runner.join()
    assert w.restored == [] and len(w.lost) == 1


@pytest.mark.parametrize("played", [True, False])
def test_mismatch_with_a_restore_path_restores_when_the_lost_flow_is_off(tmp_path, monkeypatch, played):
    """The whole file is fetched only for somebody who waits for it; a promote nobody asked for marks the row lost."""
    w = _lost_world(tmp_path, monkeypatch, enabled=False, auto_restore=True)
    if played:
        press_play(w, "a", monkeypatch)
    w.runner._after(w.runner._open(), "a", "promote", Res(False, "failed", 0, "chunk mismatch"))
    w.runner.join()
    assert (w.restored, len(w.lost)) == ((["a"], 0) if played else ([], 1))


def test_mismatch_without_auto_restore_still_marks_lost(tmp_path, monkeypatch):
    w = _lost_world(tmp_path, monkeypatch)
    w.runner._after(w.runner._open(), "a", "promote", Res(False, "failed", 0, "chunk mismatch"))
    w.runner.join()
    assert w.restored == [] and len(w.lost) == 1


def test_failed_restore_hands_the_row_to_the_lost_flow(tmp_path, monkeypatch):
    w = _lost_world(tmp_path, monkeypatch, auto_restore=True, enabled=False)
    w.runner.deps.restore = lambda db, row, apply, keep: T.Res(False, "failed", 0, "refused")
    monkeypatch.setattr(w.runner, "redownloader",
                        lambda: type("R", (), {"enabled": True,
                                               "mark_lost": lambda s, *a: w.lost.append(a)})())
    w.runner._restore_one("a", "bad_chunk")
    assert len(w.lost) == 1, "a restore that failed never leaves the row untracked"


class _Redl:
    def __init__(self, lost):
        self.lost = lost

    def mark_lost(self, db, id, kind, why):
        self.lost.append((id, kind))


@pytest.mark.parametrize("auto", [True, False])
def test_stalled_lost_row_with_l_gone_goes_to_the_lost_flow(tmp_path, monkeypatch, auto):
    w = _lost_world(tmp_path, monkeypatch, auto_restore=auto)
    w.state.rows["a"]["restore_note"] = "lost: re-download requested"
    w.runner._redl = _Redl(w.lost)
    w.state.kv = {"redownloads": {"a": {"stalled": True}}}
    w.state.kv_get = lambda db, k, d=None: w.state.kv.get(k, d)
    w.run()
    w.runner.join()
    kinds = []
    if os.path.exists(w.cfg.alerts):
        kinds = [json.loads(line)["kind"] for line in open(w.cfg.alerts)]
    assert ("a", "l_missing") in w.lost and kinds.count("lost_l_missing") == 1


def test_two_sessions_share_the_front_of_the_promote_queue():
    by_rk = {str(i): ep(i, i, show="s1") for i in range(1, 7)}
    by_rk.update({str(i): ep(i, i - 100, show="s2") for i in range(101, 105)})
    acts = [Act(i) for i in list(range(1, 7)) + list(range(101, 105))]
    order = [a.rating_key for a in Runner._order_promotes(
        acts, by_rk, [{"ratingKey": "1"}, {"ratingKey": "101"}])]
    assert order[:4] == ["1", "101", "2", "102"], "one viewer's long season never starves the other's next episode"
