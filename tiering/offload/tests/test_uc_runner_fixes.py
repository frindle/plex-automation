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
    assert order[:4] == ["9", "10", "21", "1"]
    assert order.index("22") > order.index("8")  # only the opener jumps the queue


def _lost_world(tmp_path, monkeypatch, nzb2=True, **kw):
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
                        lambda: type("R", (), {"mark_lost": lambda s, *a: lost.append(a)})())
    w.restored, w.lost = restored, lost
    return w


def test_mismatch_with_a_restore_path_restores_instead_of_marking_lost(tmp_path, monkeypatch):
    w = _lost_world(tmp_path, monkeypatch, auto_restore=True)
    w.runner._after(w.runner._open(), "a", "promote", Res(False, "failed", 0, "chunk mismatch"))
    w.runner.join()
    assert w.restored == ["a"] and w.lost == []


def test_mismatch_without_auto_restore_still_marks_lost(tmp_path, monkeypatch):
    w = _lost_world(tmp_path, monkeypatch)
    w.runner._after(w.runner._open(), "a", "promote", Res(False, "failed", 0, "chunk mismatch"))
    w.runner.join()
    assert w.restored == [] and len(w.lost) == 1


class _Redl:
    pass


@pytest.mark.parametrize("auto", [True, False])
def test_stalled_lost_row_with_l_gone_is_restored_or_alerted(tmp_path, monkeypatch, auto):
    w = _lost_world(tmp_path, monkeypatch, auto_restore=auto)
    w.state.rows["a"]["restore_note"] = "lost: re-download requested"
    w.runner._redl = _Redl()
    w.state.kv = {"redownloads": {"a": {"stalled": True}}}
    w.state.kv_get = lambda db, k, d=None: w.state.kv.get(k, d)
    w.run()
    w.runner.join()
    kinds = []
    if os.path.exists(w.cfg.alerts):
        kinds = [json.loads(line)["kind"] for line in open(w.cfg.alerts)]
    if auto:
        assert w.restored == ["a"]
    else:
        assert w.restored == [] and kinds.count("lost_l_missing") == 1
