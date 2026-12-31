"""Five follow-ups to the look-ahead: STAT asked twice before a strike, plan version and drop, resume with a
fresh nzb_miss, no atime from the 16 KiB read, the missing-articles brake, and the prescan flag."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", ".."))

from test_lookahead import KW, Spy, _client, _marked, _par2_world, _qualify, _rig  # noqa: E402
from test_runner import NIGHT, Q, World  # noqa: E402

from tiering.offload import paths as tpaths  # noqa: E402
from tiering.offload import qualify as q  # noqa: E402
from tiering.offload import runner  # noqa: E402


class Flaky(Spy):
    """The first full STAT of the archived NZB reports one article missing, the later ones are true."""

    def __init__(self, inner):
        super().__init__(inner)
        self.lied = False

    def __call__(self, path):
        res = super().__call__(path)
        if not os.path.basename(path).startswith(".stat-") and not self.lied:
            self.lied = True
            return {"total": res["total"], "missing": 1, "missing_ids": ["x"]}
        return res


def test_one_miss_beside_the_read_is_asked_again_before_the_strike(tmp_path, monkeypatch):
    w = _par2_world(tmp_path, monkeypatch, [])
    try:
        _marked(w, tmp_path)
        r = _qualify(w, _client(w, tmp_path), KW, Flaky)
        assert r.ok, r.reasons
    finally:
        w.close()


def test_a_kept_plan_is_dropped_when_the_file_did_not_prove_and_a_new_version_makes_it_again(tmp_path, monkeypatch):
    fetches = []
    w = _par2_world(tmp_path, monkeypatch, fetches)
    try:
        _marked(w, tmp_path)
        n = len(fetches)
        monkeypatch.setattr(q, "PLAN_VERSION", q.PLAN_VERSION + 1)
        c = _client
        assert _qualify(w, c(w, tmp_path), KW).ok and len(fetches) == n + 1, "another version: made again"
        data = bytearray(w.content)
        data[-1] ^= 1  # the tail differs, the head and size do not: the kept plan is found
        w.lib.write_bytes(bytes(data))
        n = len(fetches)
        assert _qualify(w, c(w, tmp_path), KW).reasons == ["par2_unproven"] and len(fetches) == n
        assert _qualify(w, c(w, tmp_path), KW).reasons == ["par2_unproven"] and len(fetches) == n + 1, "dropped after the bad verdict"
    finally:
        w.close()


def test_the_look_ahead_reads_the_head_without_touching_the_access_time(tmp_path, monkeypatch):
    w = _par2_world(tmp_path, monkeypatch, [])
    seen = []
    real = tpaths.fopen_noatime
    monkeypatch.setattr(tpaths, "fopen_noatime", lambda p, *a, **k: seen.append(p) or real(p, *a, **k))
    try:
        _marked(w, tmp_path)
        assert str(w.lib) in seen
    finally:
        w.close()


class Sink:
    done = False

    def begin(self, st):
        pass

    def feed(self, pos, b):
        pass

    def end(self, sha, st):
        self.done = True


def test_a_read_that_did_not_prove_the_file_is_not_the_offloads_scan(tmp_path, monkeypatch):
    w = _par2_world(tmp_path, monkeypatch, [])
    c = _client
    try:
        good, bad = Sink(), Sink()
        assert _qualify(w, c(w, tmp_path), KW, prescan=lambda: good).ok and good.done
        data = bytearray(w.content)
        data[-1] ^= 1
        w.lib.write_bytes(bytes(data))
        assert not _qualify(w, c(w, tmp_path), KW, prescan=lambda: bad).ok
        assert bad.done is False
    finally:
        w.close()


def test_a_resumed_offload_is_not_filtered_by_a_fresh_nzb_miss(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=NIGHT)
    cut = w.movie(0)
    open(cut, "a").close()  # a kill before the link: the file is still there
    w.row("m0", 0, cut, "offloading")
    w.state.kv["nzb_miss"] = {"m0": NIGHT - 100}  # kept in kv, read at the first pass
    w.run()
    assert w.ops("demote") == ["m0"]


def _missing(why="missing_segments_primary"):
    res = Q(False, ["nzb_bad"])
    res.steps = {"nzb": {"ok": False, "partial": False, "struck_why": [why]}}
    return res


def test_six_refusals_for_missing_articles_in_a_row_stop_the_sweep_and_record_none(tmp_path, monkeypatch):
    w, ids, calls, answer = _rig(tmp_path, monkeypatch, n=9)
    answer["default"] = _missing()
    w.run()
    w.runner._ahead_batch()
    assert len(calls) == runner.AHEAD_BRAKE and "nzb_miss" not in w.state.kv and not w.state.evlog
    assert w.runner.ahead_hold >= w.clock() + 3600


def test_fewer_in_a_row_are_recorded_once_something_else_follows(tmp_path, monkeypatch):
    w, ids, calls, answer = _rig(tmp_path, monkeypatch, n=6)
    answer["default"] = _missing()
    answer["m5"] = Q(True)
    w.run()
    w.runner._ahead_batch()
    assert len(calls) == 6 and len(w.state.kv["nzb_miss"]) == 5 and w.runner.ahead_hold == 0.0
