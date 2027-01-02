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


def _gone():
    from offload import altmount as am  # the module the code under test imported
    return am.AltMountNotFound("gone")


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
    w.d.reader.size = lambda remote: (_ for _ in ()).throw(_gone())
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


def test_an_old_standing_import_is_taken_at_the_gap_without_a_new_check(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    late = dataclasses.replace(w.d, clock=lambda: w.d.clock() + 90 * 3600)
    assert w.sub.take_warm(w.db, w.row["id"], late)["stand"] is True and w.removed == []


def test_a_page_open_replaces_a_standing_import_that_altmount_lost(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    n = len(w.importer.calls)
    w.d.reader.size = lambda remote: (_ for _ in ()).throw(_gone()) if len(w.importer.calls) == n else 1000
    assert w.sub.warm(w.db, w.row, w.d) and len(w.importer.calls) == n + 1  # not "a record exists": a new import, before the viewer


def test_a_standing_import_whose_first_minutes_miss_an_article_is_replaced(tmp_path, monkeypatch):
    from offload import shortstart
    w = _proved(tmp_path, monkeypatch)
    monkeypatch.setattr(shortstart, "first_ids", lambda raw, size, end: ["a", "b"])
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    asked = []
    d = dataclasses.replace(w.d, stat_pool=lambda ids: asked.append(list(ids)) or 0)
    assert w.sub.stand_check(w.db, w.row, d) == "" and asked == [["a", "b"]] and w.removed == []
    d = dataclasses.replace(w.d, stat_pool=lambda ids: 1)
    w.sub.stand_check(w.db, w.row, d)
    assert w.removed[0] == "job1"  # gone everywhere: dropped, the next one prepared
    assert "plan.nzb" in w.sub.bad_releases(w.db, w.row["id"])  # and the plain choice does not take it again


def test_a_standing_import_with_too_many_one_provider_articles_in_its_first_minutes_stays(tmp_path, monkeypatch):
    from offload import shortstart
    w = _proved(tmp_path, monkeypatch)
    monkeypatch.setattr(shortstart, "first_ids", lambda raw, size, end: ["a", "b"])
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    d = dataclasses.replace(w.d, stat_pool=lambda ids: "600 articles only one provider claims")
    w.sub.stand_check(w.db, w.row, d)
    assert w.removed == [] and "plan.nzb" not in w.sub.bad_releases(w.db, w.row["id"])


def test_the_records_of_rows_that_are_gone_or_not_offloaded_are_swept(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    assert w.sub.stand_sweep(w.db, w.d) == 0
    w.st.update_if(w.db, w.row["id"], "offloaded", state="failed")
    assert w.sub.stand_sweep(w.db, w.d) == 1 and w.removed == ["job1"]
    assert w.sub._one(w.db, w.sub.WARM_KEY, w.row["id"]) is None


def test_a_record_the_nightly_proof_wrote_meanwhile_is_not_overwritten(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    real = w.sub.choose

    def choose(*a, **k):
        res = real(*a, **k)
        w.sub._put(w.db, w.sub.WARM_KEY, w.row["id"], {"remote": "other", "path": "x", "job": "j0", "stand": True})
        return res
    monkeypatch.setattr(w.sub, "choose", choose)
    assert w.sub.warm(w.db, w.row, w.d)
    assert w.sub._one(w.db, w.sub.WARM_KEY, w.row["id"])["remote"] == "other" and w.removed == ["job1"]


def test_the_nightly_look_at_a_standing_import_is_one_size_read(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    late = dataclasses.replace(w.d, clock=lambda: w.d.clock() + 30 * 3600)
    n = len(w.importer.calls)
    assert w.sub.stand_check(w.db, w.row, late) == "" and len(w.importer.calls) == n
    assert w.sub._one(w.db, w.sub.WARM_KEY, w.row["id"])["ts"] == late.clock()  # seen tonight: not "old" 30 h later again


def _night(monkeypatch, rows, clock, calls, **over):
    from offload import state as w_state
    from types import SimpleNamespace as NS

    from offload import backups, ops, runner, wiring
    db = over.pop("db")
    monkeypatch.setattr(wiring, "substitute_deps", lambda cfg, live=False: NS())
    monkeypatch.setattr(ops, "is_small", lambda m, id: id in over.get("small", ()))
    monkeypatch.setattr("offload.substitute.stand_sweep", lambda db, d: 0)
    monkeypatch.setattr("offload.substitute.stand_check", lambda db, r, d: calls.append(r["id"]) or "none stands")
    me = NS(deps=NS(page_start=1), cfg=NS(apply=True, manifests=None), clock=clock, stop=threading.Event(), state=w_state,
            _someone_watching=lambda r, now: r["id"] in over.get("watched", ()))
    runner.Runner._stand_night(me, db, rows, over.get("end", 1e9), looks=over.get("looks", False))
    return backups


def test_the_nightly_standing_imports_are_limited_and_ordered(tmp_path, monkeypatch):
    from offload import runner
    w = world(tmp_path, monkeypatch)
    monkeypatch.setattr(runner, "STAND_NEW_NIGHT", 2)
    rows = [{"id": f"m{i}", "kind": "movie"} for i in range(5)] + [{"id": "e", "kind": "episode"}]
    calls = []
    _night(monkeypatch, rows, lambda: 1e7, calls, db=w.db, small=("m3", "m4"), watched=("m3",))
    assert calls == ["m4", "m0"]  # fully remote first; a watched one and an episode left; two new ones at most
    again = []
    _night(monkeypatch, rows, lambda: 1e7 + 1, again, db=w.db, small=("m3", "m4"))
    assert "m4" not in again and "m0" not in again and "m3" in again  # one that found none waits PROVE_RETRY_S
    stopped = []
    _night(monkeypatch, rows, lambda: 1e7 + 2, stopped, db=w.db, end=5.0)
    assert stopped == []  # past the night's end
    w.sub._put(w.db, w.sub.WARM_KEY, "m2", {"remote": "r", "stand": True})
    first = []
    _night(monkeypatch, rows, lambda: 1e7 + 3, first, db=w.db, looks=True)
    assert first == ["m2"]  # the looks come before the proofs and touch only what stands


def test_altmount_not_answering_drops_nothing_only_a_404_does(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    w.d.reader.size = lambda remote: (_ for _ in ()).throw(OSError("AltMount is down"))
    assert w.sub.stand_check(w.db, w.row, w.d) == "" and not w.sub.warm(w.db, w.row, w.d)
    assert w.removed == [] and w.sub._one(w.db, w.sub.WARM_KEY, w.row["id"]) is not None


def test_a_play_that_resumes_the_row_as_promoting_keeps_its_standing_import(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    assert w.sub.stand_check(w.db, {**w.row, "state": "promoting"}, w.d) == "" and w.removed == []
    assert w.sub._one(w.db, w.sub.WARM_KEY, w.row["id"]) is not None


def test_a_look_does_not_write_back_a_record_the_gap_took_meanwhile(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    monkeypatch.setattr(w.sub, "start_missing", lambda db, row, d, rec: w.sub.take_warm(db, row["id"], d) and 0)
    assert w.sub.stand_check(w.db, w.row, w.d) == "" and w.sub._one(w.db, w.sub.WARM_KEY, w.row["id"]) is None


def test_the_sweep_leaves_the_record_of_a_swap_that_is_being_built(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    w.st.update_if(w.db, w.row["id"], "offloaded", state="failed")
    w.sub.journal_put(w.db, {"op": "swap", "phase": "prepared", "old": None, "nid": w.row["id"]})
    assert w.sub.stand_sweep(w.db, w.d) == 0 and w.removed == []


def test_a_release_that_failed_its_proof_never_becomes_the_standing_import(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    from offload import backups as bk
    row = {**w.row, "nzb_path2": None}  # the row's own second upload would lead the list
    bk.save(w.db, row, [{**bk.new_entry("bad.nzb"), "proven": {"ok": False, "why": "another cut", "ts": 1.0}}])
    asked = []
    real = w.sub.choose
    monkeypatch.setattr(w.sub, "choose", lambda *a, **k: asked.append(k.get("only")) or real(*a, **k))
    assert not w.sub.warm(w.db, row, w.d, stand=True) and asked == []  # only the failed one: nothing is imported


def test_a_look_does_not_overwrite_or_drop_the_next_one_the_gap_prepared(tmp_path, monkeypatch):
    w = _proved(tmp_path, monkeypatch)
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb")
    nxt = {"remote": "next", "path": "n.nzb", "job": "j2", "ts": 1.0, "stand": False}

    def gap(db, row, d, rec):  # the gap takes the standing one and the next one is prepared before the look ends
        w.sub.take_warm(db, row["id"], d)
        w.sub._put(db, w.sub.WARM_KEY, row["id"], nxt)
        return missing[0]
    missing = [0]
    monkeypatch.setattr(w.sub, "start_missing", gap)
    assert w.sub.stand_check(w.db, w.row, w.d) == "" and w.sub._one(w.db, w.sub.WARM_KEY, w.row["id"]) == nxt
    w.sub.prove_backup(w.db, w.row, w.d, "plan.nzb") if w.sub._one(w.db, w.sub.WARM_KEY, w.row["id"]) is None else None
    w.sub._put(w.db, w.sub.WARM_KEY, w.row["id"], {"remote": TS.NEW_REMOTE, "path": "plan.nzb", "job": "job1", "ts": 1.0, "stand": True,
                                                   "nzb_path": w.row.get("nzb_path")})
    missing[0] = 1  # it is bad, and the gap took it meanwhile
    assert w.sub.stand_check(w.db, w.row, w.d) == "" and w.sub._one(w.db, w.sub.WARM_KEY, w.row["id"]) == nxt and w.removed == []
