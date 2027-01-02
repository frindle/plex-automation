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
