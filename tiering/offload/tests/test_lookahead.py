"""The look-ahead: qualify's nzb step for the files in line, before their turn and in the daily break.

It reads nothing of a file, imports nothing, changes no row. A refusal is recorded as the demote
records it (once); a good or unsure answer only warms the saved search answers and the NZB store."""
import logging
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", ".."))

from fakes_intake import APIKEY  # noqa: E402
from test_qualify import World as QWorld  # noqa: E402
from test_runner import NIGHT, NOON, Q, World  # noqa: E402

from tiering.offload import altmount as am  # noqa: E402
from tiering.offload import newznab as nz  # noqa: E402
from tiering.offload import nntp_stat as ns  # noqa: E402
from tiering.offload import qualify as q  # noqa: E402
from tiering.offload import runner  # noqa: E402


# ---------------------------------------------------------------- qualify: step 1 only

def _qualify(w, ix, **row):
    reader = am.WebDavReader(w.dav.url, "u", "p")
    importer = am.ImportClient(w.am.url, APIKEY, reader=reader, mount_path="/mnt/am",
                               poll_interval=0, sleep=lambda s: None)
    p, s = ns.Checker(w.prim.cfg()), ns.Checker(w.sec.cfg())
    try:
        return q.qualify({**w.row, **row}, reader=reader, importer=importer, indexers=ix,
                         stat_primary=p, stat_secondary=s, archive_dir=w.archive)
    finally:
        p.close()
        s.close()


def _client(w, tmp_path, **kw):
    return nz.NewznabClient([nz.Indexer("one", w.nz.url, "nzkey")], state_path=str(tmp_path / "nz.json"),
                            min_interval=0, grab_interval=0, **kw)


def test_ahead_does_the_nzb_step_only_and_the_demote_then_searches_nothing(tmp_path):
    w = QWorld(tmp_path)
    try:
        ahead = _client(w, tmp_path)
        r = _qualify(w, ahead, ahead=True)
        assert r.ok and set(r.steps) == {"nzb"} and os.path.exists(r.fields["nzb_path"])
        assert w.am.uploads == [] and w.dav.range_requests == 0, "nothing imported, nothing read"
        assert (ahead.searches, ahead.grabs) == (1, 1)
        later = _client(w, tmp_path)  # the demote's own step, a fresh client on the same kept state
        assert _qualify(w, later).ok
        # no search; the one grab is the restore step's alternative, the exact NZB comes from the store
        assert (later.searches, later.grabs) == (0, 1), "the search answer and the NZB were kept"
    finally:
        w.close()


def test_ahead_leaves_the_rest_of_the_budget_to_others(tmp_path):
    w = QWorld(tmp_path)
    try:
        ix = _client(w, tmp_path, search_budget=2)
        assert _qualify(w, ix, ahead=True).ok and not ix.has_room()  # one of two searches: half is used
        r = _qualify(w, ix, ahead=True, release_name="Other.Movie.2020.1080p.BluRay.x264-GRP", title="Other")
        assert r.reasons == ["nzb_unsure"] and r.steps["nzb"]["why"] == "reserve" and ix.searches == 1
    finally:
        w.close()


# ---------------------------------------------------------------- runner

def _rig(tmp_path, monkeypatch, n=2, clock_t=NOON, **kw):
    w = World(tmp_path, monkeypatch, clock_t=clock_t, **kw)
    ids = []
    for i in range(n):
        w.row(f"m{i}", i, w.movie(i))
        ids.append(f"m{i}")
    calls = []
    answer = {"default": Q(True)}

    def qual(row):
        calls.append((row["id"], bool(row.get("ahead"))))
        a = answer.get(row["id"], answer["default"])
        if isinstance(a, Exception):
            raise a
        return a
    w.runner.deps.qualify = qual
    return w, ids, calls, answer


def test_looks_up_outside_the_window_and_never_touches_the_rows(tmp_path, monkeypatch):
    w, ids, calls, _ = _rig(tmp_path, monkeypatch)
    rows = {i: dict(w.state.rows[i]) for i in ids}
    w.run()  # noon: no demotes, but the plan has its list
    assert w.runner.demote_todo == [] or not list(w.runner.demote_todo)
    assert sorted(w.runner.ahead_ids) == ids and calls == []
    w.runner._ahead_batch()
    assert sorted(calls) == [("m0", True), ("m1", True)]
    assert w.ops("demote") == [] and {i: w.state.rows[i] for i in ids} == rows
    assert set(w.state.kv_get(None, "nzb_ahead")) == set(ids)
    w.runner._ahead_batch()
    assert len(calls) == 2, "a fresh verdict is not asked again"


def test_the_batch_logs_one_line(tmp_path, monkeypatch, caplog):
    w, ids, calls, answer = _rig(tmp_path, monkeypatch, n=3)
    answer["m2"] = Q(False, ["no_exact_nzb"])
    w.run()
    with caplog.at_level(logging.INFO):
        w.runner._ahead_batch()
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("look-ahead")]
    assert lines == ["look-ahead: ready 2, refused 1"]


def test_a_file_refused_ahead_takes_no_slot_and_is_recorded_once(tmp_path, monkeypatch):
    w, ids, calls, answer = _rig(tmp_path, monkeypatch)
    answer["m1"] = Q(False, ["no_exact_nzb"])
    w.run()
    w.runner._ahead_batch()
    assert w.state.kv["nzb_miss"].keys() == {"m1"}
    w.clock.t = NIGHT
    w.run()
    assert ("m1", False) not in calls and ("m0", False) in calls, "m1 never reached a worker"
    assert w.ops("demote") == ["m0"]
    assert [e[1] for e in w.state.evlog if e[0] == "m1"] == ["qualify_failed"]


def test_a_changed_file_or_an_old_verdict_is_looked_up_again(tmp_path, monkeypatch):
    w, ids, calls, _ = _rig(tmp_path, monkeypatch, n=1)
    w.run()
    r = w.runner
    r._ahead_batch()
    assert len(calls) == 1
    w.state.rows["m0"]["mtime_ns"] = 7  # L was replaced
    r._ahead_batch()
    assert len(calls) == 2
    r._ahead_batch()
    assert len(calls) == 2
    w.clock.t += runner.AHEAD_TTL + 1
    r._ahead_batch()
    assert len(calls) == 3


def test_unsure_records_nothing_and_holds_the_look_ahead(tmp_path, monkeypatch):
    w, ids, calls, answer = _rig(tmp_path, monkeypatch)
    answer["default"] = Q(False, ["nzb_unsure"])
    answer["default"].steps = {"nzb": {"ok": False, "why": "partial search"}}
    w.run()
    w.runner._ahead_batch()
    assert len(calls) == 1, "the indexers could not answer: the next file waits too"
    assert w.runner.ahead_hold > w.clock()
    assert "nzb_miss" not in w.state.kv and "nzb_ahead" not in w.state.kv
    w.runner._ahead_batch()
    assert len(calls) == 1


def test_stops_while_indexers_hold_is_set(tmp_path, monkeypatch):
    w, ids, calls, _ = _rig(tmp_path, monkeypatch)
    w.run()
    w.runner.night["indexers_hold"] = w.clock() + 600
    w.runner._ahead_batch()
    assert calls == []


def test_gives_way_to_a_promote_and_stops_at_once_on_stop(tmp_path, monkeypatch):
    w, ids, calls, _ = _rig(tmp_path, monkeypatch)
    w.run()
    w.runner.promote_running.add("x")
    t = threading.Thread(target=w.runner._ahead_batch)
    t.start()
    time.sleep(0.3)
    assert calls == [] and t.is_alive()
    w.runner.stop.set()
    t.join(3)
    assert not t.is_alive() and calls == []


def test_an_error_in_the_look_ahead_leaves_the_demotes_running(tmp_path, monkeypatch, caplog):
    w, ids, calls, answer = _rig(tmp_path, monkeypatch)
    w.run()
    answer["default"] = RuntimeError("boom")
    r = w.runner
    t = threading.Thread(target=r._ahead_forever)
    with caplog.at_level(logging.WARNING):
        t.start()
        end = time.time() + 5
        while not r.ahead_hold and time.time() < end:
            time.sleep(0.01)
        r.stop.set()
        t.join(5)
    assert [x.getMessage() for x in caplog.records if "look-ahead" in x.getMessage()] == ["look-ahead failed: RuntimeError"]
    r.stop.clear()
    answer["default"] = Q(True, [], {"nzb_path": "/n.nzb", "remote_path": "r", "sha256": "ff" * 32})
    w.clock.t = NIGHT
    w.run()
    assert w.ops("demote") == ids
