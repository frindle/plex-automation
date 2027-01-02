"""The alternative of a fully remote file is prepared before a live rebuild needs it (substitute.warm / take_warm / drop_warm),
and a viewer's pick checks the articles while the import runs."""
import dataclasses
import os
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import test_substitute as TS  # noqa: E402
from test_substitute_swap import facts  # noqa: E402


def world(tmp_path, monkeypatch, **kw):
    w = TS.world(tmp_path, monkeypatch, **kw)
    w.importer.job_of = lambda remote: "job1"
    w.removed = []
    w.importer.remove = lambda job: w.removed.append(job)
    w.d = dataclasses.replace(w.deps, probe=lambda head: facts(), donor=True)
    return w


def test_a_prepared_alternative_is_taken_once_and_not_fetched_again(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    assert w.sub.warm(w.db, w.row, w.d) and len(w.importer.calls) == 1
    assert not w.sub.warm(w.db, w.row, w.d) and len(w.importer.calls) == 1  # one per row
    rec = w.sub.take_warm(w.db, w.row["id"], w.d)
    assert rec["remote"] == TS.NEW_REMOTE and rec["path"] == "plan.nzb"
    assert w.sub.take_warm(w.db, w.row["id"], w.d) is None and w.scored == []  # no search, the stored list only


def test_a_pick_waits_for_the_alternative_that_is_being_prepared(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    ev = threading.Event()
    w.sub._warm_live[w.row["id"]] = ev

    def prepared():  # its own connection: sqlite's are per thread
        db = w.st.open_db(str(tmp_path / "t.db"))
        w.sub._put(db, w.sub.WARM_KEY, w.row["id"], {"remote": TS.NEW_REMOTE, "path": "plan.nzb", "ts": 1.0})
        ev.set()
    threading.Timer(0.2, prepared).start()
    assert w.sub.take_warm(w.db, w.row["id"], w.d, wait=5)["remote"] == TS.NEW_REMOTE
    w.sub._warm_live.pop(w.row["id"], None)


def test_a_release_that_failed_is_not_handed_out_and_an_unused_one_is_dropped(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    w.sub.warm(w.db, w.row, w.d)
    assert w.sub.take_warm(w.db, w.row["id"], w.d, skip=[TS.NEW_REMOTE]) is None
    assert w.removed == ["job1"]
    w.sub.warm(w.db, w.row, w.d)
    w.sub.drop_warm(w.db, w.row["id"], w.d, older_than=3600)  # too young
    assert w.sub._one(w.db, w.sub.WARM_KEY, w.row["id"])
    w.t[0] += 7200
    w.sub.drop_warm(w.db, w.row["id"], w.d, older_than=3600)
    assert w.sub._one(w.db, w.sub.WARM_KEY, w.row["id"]) is None and w.removed == ["job1", "job1"]


def test_the_articles_are_checked_while_the_import_runs_for_a_viewer(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    started, seen = threading.Event(), []
    orig = w.importer.import_nzb
    w.importer.import_nzb = lambda raw, title: (started.set(), orig(raw, title))[1]

    def stat(raw):
        seen.append(started.wait(3))  # a check that came first would wait here for an import that has not begun
        return "ok"
    d = dataclasses.replace(w.d, stat_raw=stat)
    assert w.sub.choose(w.db, w.row, d, True, only="plan.nzb")["ok"] and seen == [True]
    w2 = world(tmp_path / "b", monkeypatch, planned_stat="gone") if (tmp_path / "b").mkdir() is None else None
    w2.importer.import_nzb = lambda raw, title: (w2.removed.append("imported"), "/x")[1]
    res = w2.sub.choose(w2.db, w2.row, dataclasses.replace(w2.d, stat_raw=lambda raw: "gone"), True, only="plan.nzb")
    assert not res["ok"]


def _proved(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, found=None)
    monkeypatch.setattr(w.sub, "own_facts", lambda row, d: {"duration_s": 100.0})
    monkeypatch.setattr(w.sub, "same_cut", lambda own, new, d, **k: None)
    w.d = dataclasses.replace(w.d, probe=lambda head: {"duration_s": 100.0})
    return w


def test_the_first_good_proof_of_a_movie_keeps_its_import_standing(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    res = w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    assert res["ok"] and res["remote"] == TS.NEW_REMOTE and res["job"] and w.removed == []
    assert w.sub._one(w.db, w.sub.WARM_KEY, w.row["id"])["stand"] is True
    assert w.sub.take_warm(w.db, w.row["id"], w.d)["path"] == "plan.nzb"  # a rebuild takes it: no import, no wait


def test_an_episode_keeps_no_standing_import(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    w.row["kind"] = "episode"
    assert w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")["ok"] and len(w.removed) == 1
    assert w.sub._one(w.db, w.sub.WARM_KEY, w.row["id"]) is None


def test_the_nightly_check_keeps_a_good_standing_import_and_replaces_a_lost_one(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    assert w.sub.stand_check(w.db, w.row, w.d) == "" and len(w.importer.calls) == 1
    w.d.reader.size = lambda remote: (_ for _ in ()).throw(OSError("AltMount restarted"))
    w.sub.stand_check(w.db, w.row, w.d)
    assert w.removed[0] == "job1"  # the lost one is dropped, the import made again from the stored list


def test_a_stale_or_replaced_standing_import_goes(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    w.sub.stand_check(w.db, {**w.row, "state": "whole"}, w.d)  # swapped, undone or replaced: it goes
    assert w.sub._one(w.db, w.sub.WARM_KEY, w.row["id"]) is None and w.removed == ["job1"]


def test_a_standing_import_is_not_swept_as_old(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    w.d = dataclasses.replace(w.d, clock=lambda: 10 * w.sub.WARM_TTL_S)
    w.sub.drop_warm(w.db, w.row["id"], w.d, older_than=w.sub.WARM_TTL_S)
    assert w.sub._one(w.db, w.sub.WARM_KEY, w.row["id"]) is not None


def test_a_standing_import_is_taken_fresh_and_checked_again_when_the_proof_is_old(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    old = dataclasses.replace(w.d, clock=lambda: w.d.clock() + w.sub.STAND_MAX_S + 1)
    assert w.sub.take_warm(w.db, w.row["id"], old) is None and w.removed == ["job1"]
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    assert w.sub.take_warm(w.db, w.row["id"], w.d)["stand"] is True and len(w.removed) == 1


def test_the_nightly_look_at_a_standing_import_is_one_size_read(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    late = dataclasses.replace(w.d, clock=lambda: w.d.clock() + 30 * 3600)
    n = len(w.importer.calls)
    assert w.sub.stand_check(w.db, w.row, late) == "" and len(w.importer.calls) == n
    assert w.sub._one(w.db, w.sub.WARM_KEY, w.row["id"])["ts"] == late.clock()  # seen tonight: not "old" 30 h later again
