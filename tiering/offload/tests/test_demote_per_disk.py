"""Several demotes at once, at most one per disk; the night's cap and the NNTP limit hold."""
import json
import logging
import os
import threading
import time
from collections import deque

import pytest

from test_runner import GB, World, Res
from offload import newznab
from offload.runner import Runner


class Rig:
    """A World whose demote waits `hold` seconds, then until `meet` have been inside at once, and
    records how many ran at once."""

    def __init__(self, tmp_path, monkeypatch, disks, hold=0.15, meet=1, sizes=None, real_key=False, **cfg):
        self.cur = self.peak = 0
        self.mu = threading.Condition()
        self.hold, self.meet, self.order, self.queue = hold, meet, [], []
        self.during = None  # optional hook(row) run inside the demote
        rig = self

        def demote(world, db, row, apply):
            with rig.mu:
                rig.cur += 1
                rig.peak = max(rig.peak, rig.cur)
                rig.order.append(row["id"])
                rig.mu.notify_all()
            try:
                if rig.during:
                    return rig.during(world, db, row)
                time.sleep(rig.hold)
                with rig.mu:  # a loaded machine starts the next worker later than any fixed hold
                    rig.mu.wait_for(lambda: rig.peak >= rig.meet, 30)
                world.state.set_state(db, row["id"], "offloaded")
                return Res(True, "offloaded")
            finally:
                with rig.mu:
                    rig.cur -= 1
        monkeypatch.setattr(World, "_demote", demote)
        monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))  # not the test machine's own load
        self.w = World(tmp_path, monkeypatch, **cfg)
        for i, d in enumerate(disks):
            path = self.w.movie(i, path=str(tmp_path / (d if real_key else "lib") / f"m{i}.mkv"))
            if real_key:
                os.makedirs(os.path.dirname(path), exist_ok=True)
            self.w.row(f"m{i}", i, path, "whole", **({"size": sizes[i]} if sizes else {}))
        if not real_key:  # a stand-in key by file name; the real-key tests below do not patch
            monkeypatch.setattr(Runner, "_demote_key", lambda s, disk: disks[int(os.path.basename(disk)[1:-4])]
                                if s.cfg.demote_concurrency > 1 else 0)
        spawn = Runner._spawn_demote_worker

        def snap(s):
            self.queue = list(s.demote_todo)
            spawn(s)
        monkeypatch.setattr(Runner, "_spawn_demote_worker", snap)


def test_two_disks_overlap(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a", "b"], meet=2, demote_concurrency=2)
    r.w.run()
    assert sorted(r.order) == ["m0", "m1"] and r.peak == 2


def test_a_loaded_server_runs_one_at_a_time(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a", "b", "c"], demote_concurrency=3)
    monkeypatch.setattr(os, "getloadavg", lambda: (1e6, 0.0, 0.0))
    r.w.run()
    assert len(r.order) == 3 and r.peak == 1


def test_one_disk_never_overlaps(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a", "a", "a"], demote_concurrency=3)
    r.w.run()
    assert len(r.order) == 3 and r.peak == 1


def test_concurrency_one_runs_in_queue_order(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a", "b", "c"], hold=0.02)
    r.w.run()
    assert r.peak == 1 and r.order == r.queue and len(r.order) == 3


def test_a_busy_disk_does_not_hold_up_a_later_row_on_a_free_one(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a", "a", "b"], meet=2, demote_concurrency=2)
    r.w.run()
    # the second row of disk a waits; the row of disk b runs beside the first
    assert r.peak == 2 and len(r.order) == 3
    assert r.order.index("m2") < r.order.index("m1") or r.queue.index("m2") < r.queue.index("m1")


def test_the_night_cap_is_not_overshot_by_workers_starting_together(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, list("abcd"), demote_concurrency=4,
            demote_bytes_per_night=int(2.5 * GB))
    r.w.run()
    assert len(r.order) == 2


def test_a_failure_stops_new_starts(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, list("abcd"), demote_concurrency=2)
    started = threading.Event()

    def during(world, db, row):
        first, second = r.queue[0], r.queue[1]
        if row["id"] == first:
            started.wait(5)
            world.state.set_state(db, row["id"], "failed")
            return Res(False, "failed", reason="boom")
        assert row["id"] == second
        started.set()
        end = time.time() + 5
        while not world.runner.night["failed"] and time.time() < end:
            time.sleep(0.01)
        return Res(True, "offloaded")
    r.during = during
    r.w.run()
    assert sorted(r.order) == sorted(r.queue[:2])


def _two_disk_map(tmp_path):
    return [("/share", str(tmp_path / "d1")), ("/share", str(tmp_path / "d2"))]


def test_path_map_keys_one_demote_per_disk_prefix(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["d1", "d1", "d2"], real_key=True, demote_concurrency=3,
            path_map=_two_disk_map(tmp_path))
    ev = {"m0": threading.Event(), "m2": threading.Event()}
    per_disk = {}
    mu = threading.Lock()
    bad = []

    def during(world, db, row):
        disk = os.path.dirname(row["lib_path"])
        with mu:
            per_disk[disk] = per_disk.get(disk, 0) + 1
            if per_disk[disk] > 1:
                bad.append(row["id"])
        try:
            if row["id"] in ev:  # m0 (disk 1) and m2 (disk 2) must be inside at the same time
                ev[row["id"]].set()
                other = ev["m2" if row["id"] == "m0" else "m0"]
                assert other.wait(5)
            world.state.set_state(db, row["id"], "offloaded")
            return Res(True, "offloaded")
        finally:
            with mu:
                per_disk[disk] -= 1
    r.during = during
    r.w.run()
    assert sorted(r.order) == ["m0", "m1", "m2"] and not bad
    assert r.w.runner.disk_key == {"m0": str(tmp_path / "d1"), "m1": str(tmp_path / "d1"),
                                   "m2": str(tmp_path / "d2")}


def test_path_map_key_does_not_stat(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, demote_concurrency=2, path_map=_two_disk_map(tmp_path))
    monkeypatch.setattr(os, "stat", lambda *a, **k: (_ for _ in ()).throw(AssertionError("stat")))
    assert w.runner._demote_key(str(tmp_path / "d2" / "x" / "y.mkv")) == str(tmp_path / "d2")


def test_no_path_map_key_is_st_dev_taken_once(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, demote_concurrency=2)
    f = tmp_path / "f.mkv"
    f.write_text("x")
    assert w.runner._demote_key(str(f)) == os.stat(f).st_dev
    assert World(tmp_path, monkeypatch).runner._demote_key(str(f)) == 0  # concurrency 1: no key


def test_unknown_disk_key_is_question_mark_and_never_overlaps(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, demote_concurrency=2, path_map=_two_disk_map(tmp_path))
    assert w.runner._demote_key("/elsewhere/x.mkv") == "?"  # under no disk prefix
    assert World(tmp_path, monkeypatch, demote_concurrency=2).runner._demote_key(
        str(tmp_path / "nodir" / "missing.mkv")) == "?"
    rn = w.runner
    rn.demote_todo = deque(["a", "b"])  # no key known for either
    assert rn._demote_take() == ("a", "?")
    out, done = [], threading.Event()

    def second():
        out.append(rn._demote_take())
        done.set()
    waiting = threading.Event()
    real_wait = rn.demote_cv.wait

    def spy_wait(*a, **k):
        waiting.set()
        return real_wait(*a, **k)
    rn.demote_cv.wait = spy_wait
    t = threading.Thread(target=second)
    t.start()
    assert waiting.wait(5) and not done.is_set()  # "?" is one disk: b waits for a
    with rn.demote_cv:
        rn.demote_busy.pop("?")
        rn.demote_cv.notify_all()
    assert done.wait(5)
    t.join(5)
    assert out == [("b", "?")]


def test_a_plan_pass_keeps_the_disk_map_whole_while_it_builds_the_new_one(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["d1", "d2"], real_key=True, demote_concurrency=2,
            path_map=_two_disk_map(tmp_path))
    r.during = lambda world, db, row: Res(True, "whole")  # stays a candidate
    r.w.run()
    rn = r.w.runner
    old, old_key = dict(rn.disk), dict(rn.disk_key)
    assert len(old) == 2 and len(old_key) == 2
    seen = []
    orig = Runner._resolve_disk

    def spy(self, row):
        seen.append((dict(self.disk), dict(self.disk_key)))
        return orig(self, row)
    monkeypatch.setattr(Runner, "_resolve_disk", spy)
    r.w.run()
    assert seen and all(d == old and k == old_key for d, k in seen)


def test_the_night_cap_admits_a_row_that_fits_and_skips_the_one_that_does_not(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    r = Rig(tmp_path, monkeypatch, list("abc"), sizes=[6 * GB, 6 * GB, 3 * GB], demote_concurrency=3,
            demote_bytes_per_night=10 * GB)
    r.w.run()
    # one of the two 6 GB rows and the 3 GB row: 9 GB; the other 6 GB row is skipped, not run
    assert len(r.order) == 2 and "m2" in r.order
    skipped = ({"m0", "m1"} - set(r.order)).pop()
    assert f"demote {skipped} skipped: would pass the night's cap" in caplog.text
    assert skipped in r.w.runner.night["tried"]
    assert not r.w.runner.demote_reserved


def test_a_blocked_worker_puts_its_id_back_at_the_head(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a", "b"], demote_concurrency=2)
    calls = []

    def block(self, now, **kw):
        calls.append(1)
        return "" if len(calls) == 1 else "the night's byte cap is reached"  # the plan pass, then workers
    monkeypatch.setattr(Runner, "_demote_block", block)
    r.w.run()
    assert r.order == [] and set(r.w.runner.demote_todo) == {"m0", "m1"}


def test_kv_copies_are_taken_while_others_change_the_dicts(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    rn = w.runner
    rn.damaged = {str(i): [i, i] for i in range(50)}
    sent = []
    w.state.kv_set = lambda db, k, v: sent.append(v) or json.dumps(v)
    rn._kv_set_copy(None, "local_damaged", rn.damaged)
    assert sent[0] == rn.damaged and sent[0] is not rn.damaged
    stop, errs = threading.Event(), []

    def churn():
        i = 1000
        while not stop.is_set():
            with rn.mu:
                rn.damaged[str(i)] = [i, i]
                rn.damaged.pop(str(i - 40), None)
            i += 1
    t = threading.Thread(target=churn)
    t.start()
    try:
        for _ in range(300):
            try:
                rn._kv_set_copy(None, "local_damaged", rn.damaged)
            except RuntimeError as e:
                errs.append(e)
    finally:
        stop.set()
        t.join(5)
    assert not errs


def test_other_workers_reservations_do_not_drop_a_row_after_its_qualify(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, demote_concurrency=2, demote_bytes_per_night=5 * GB)
    w.row("m0", 0, w.movie(0), "whole")
    orig = World._qualify

    def qualify(self, row):
        self.runner.demote_reserved["other"] = 5 * GB  # another worker started meanwhile
        return orig(self, row)
    monkeypatch.setattr(World, "_qualify", qualify)
    w.run()
    assert w.ops("demote") == ["m0"]


def test_a_row_that_fits_alone_is_not_tried_when_only_others_reservations_hold_it(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, demote_concurrency=2, demote_bytes_per_night=10 * GB)
    w.row("m0", 0, w.movie(0), "whole", size=5 * GB)
    w.row("m1", 1, w.movie(1), "whole", size=11 * GB)
    rn = w.runner
    db, now = rn._open(), rn.clock()
    rn.demote_reserved["other"] = 6 * GB
    assert rn._over_cap(db, "m0", now, 5 * GB) == "wait"
    assert "m0" not in (rn._tonight(now).get("tried") or [])
    assert rn._over_cap(db, "m1", now, 11 * GB) == "skip"  # too big even alone
    assert "m1" in rn._tonight(now)["tried"]
    rn.demote_reserved.clear()
    assert rn._over_cap(db, "m0", now, 5 * GB) == ""


def test_wait_reserved_end_returns_when_one_ends_and_at_once_when_none(tmp_path, monkeypatch):
    rn = World(tmp_path, monkeypatch, demote_concurrency=2).runner
    assert rn._wait_reserved_end() is False
    rn.demote_reserved.update(a=1, b=1)
    out = []
    t = threading.Thread(target=lambda: out.append(rn._wait_reserved_end()))
    t.start()
    with rn.demote_cv:
        rn.demote_reserved.pop("a")
        rn.demote_cv.notify_all()
    t.join(5)
    assert out == [True] and not t.is_alive()


def test_requeue_never_duplicates_an_id(tmp_path, monkeypatch):
    rn = World(tmp_path, monkeypatch, demote_concurrency=2).runner
    rn.demote_todo = deque(["a"])
    rn._requeue("a")
    rn._requeue("b")
    assert list(rn.demote_todo) == ["b", "a"]


def test_a_raise_before_the_reservation_puts_the_row_back(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a"], demote_concurrency=2)

    def boom(self):
        raise RuntimeError("x")
    monkeypatch.setattr(Runner, "_yield_to_watched", boom)
    r.w.run()
    assert r.order == [] and list(r.w.runner.demote_todo) == ["m0"]


def test_path_map_key_is_the_disk_root_and_st_dev_is_cached(tmp_path, monkeypatch):
    pm = [("/share/Movies", "/mnt/disk1/Movies"), ("/share/TV", "/mnt/disk1/TV")]
    w = World(tmp_path, monkeypatch, demote_concurrency=2, path_map=pm)
    k = w.runner._demote_key
    assert k("/mnt/disk1/Movies/a.mkv") == k("/mnt/disk1/TV/b.mkv") == "/mnt/disk1"
    w = World(tmp_path, monkeypatch, demote_concurrency=2)
    (tmp_path / "x").mkdir()
    calls = []
    real = os.stat
    monkeypatch.setattr(os, "stat", lambda p, *a, **kw: calls.append(p) or real(p, *a, **kw))
    w.runner._demote_key(str(tmp_path / "x" / "a.mkv"))
    w.runner._demote_key(str(tmp_path / "x" / "b.mkv"))
    assert calls == [str(tmp_path / "x")]


def test_a_wait_whose_reservation_ended_asks_again_instead_of_dropping_the_row(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a"], hold=0.01, demote_concurrency=2)
    asked = []
    real = Runner._over_cap

    def over(self, db, id, now, size):
        asked.append(1)
        return "wait" if len(asked) == 1 else real(self, db, id, now, size)
    monkeypatch.setattr(Runner, "_over_cap", over)
    monkeypatch.setattr(Runner, "_wait_reserved_end", lambda self: False)  # it ended before the snapshot
    r.w.run()
    assert r.order == ["m0"] and len(asked) >= 2


def test_a_wait_ended_by_stop_starts_nothing_and_keeps_the_row(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a"], demote_concurrency=2)
    monkeypatch.setattr(Runner, "_over_cap", lambda self, db, id, now, size: "wait")

    def end(self):
        self.stop.set()
        return True
    monkeypatch.setattr(Runner, "_wait_reserved_end", end)
    r.w.run()
    assert r.order == [] and list(r.w.runner.demote_todo) == ["m0"]


def test_workers_log_took_and_done_only_above_concurrency_one(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="tiering.runner")
    r = Rig(tmp_path, monkeypatch, ["a", "b"], hold=0.02, demote_concurrency=2)
    r.w.run()
    took = [m.getMessage() for m in caplog.records if m.getMessage().startswith("demote worker took ")]
    done = [m.getMessage() for m in caplog.records if m.getMessage().startswith("demote worker done ")]
    assert sorted(took) == ["demote worker took m0 (disk key a)", "demote worker took m1 (disk key b)"]
    assert sorted(done) == ["demote worker done m0", "demote worker done m1"]


def test_concurrency_one_logs_no_worker_lines(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="tiering.runner")
    Rig(tmp_path, monkeypatch, ["a", "b"], hold=0.02).w.run()
    assert not [m for m in caplog.records if m.getMessage().startswith("demote worker ")]


def test_per_disk_two_lets_two_work_on_one_disk_not_three(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a", "a", "a"], meet=2, demote_concurrency=3, demote_per_disk=2)
    r.w.run()
    assert len(r.order) == 3 and r.peak == 2


def test_per_disk_keeps_the_load_brake(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a", "a"], demote_concurrency=2, demote_per_disk=2)
    monkeypatch.setattr(os, "getloadavg", lambda: (1e6, 0.0, 0.0))
    r.w.run()
    assert len(r.order) == 2 and r.peak == 1


def test_per_disk_leaves_an_unknown_disk_at_one(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["?", "?"], demote_concurrency=2, demote_per_disk=2)
    r.w.run()
    assert len(r.order) == 2 and r.peak == 1


def test_busy_count_drops_to_nothing_after_the_run(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a", "a", "b"], demote_concurrency=3, demote_per_disk=2)
    r.w.run()
    assert r.w.runner.demote_busy == {}


def test_a_taken_row_queued_again_is_not_taken_twice(tmp_path, monkeypatch):
    rn = Rig(tmp_path, monkeypatch, ["a"], demote_concurrency=3, demote_per_disk=2).w.runner
    rn.disk_key["m0"] = "a"
    rn.demote_todo = deque(["m0"])
    assert rn._demote_take() == ("m0", "a")
    rn.demote_todo = deque(["m0"])  # a pass queues it again while its worker waits on the cap
    rn.stop.set()  # the second take must find nothing free: it waits, and stop ends it with None
    assert rn._demote_take() is None
    rn.stop.clear()
    rn.demote_taken.discard("m0")
    assert rn._demote_take() == ("m0", "a")


@pytest.mark.parametrize("case", ["nobody", "viewer", "full read"])
def test_a_promote_holds_its_own_disk_and_a_viewers_holds_every_disk(tmp_path, monkeypatch, case):
    r = Rig(tmp_path, monkeypatch, ["a", "a", "b"], demote_concurrency=2, qualify_full_read=case == "full read")
    r.w.state.rows["m0"]["state"] = "promoting"
    r.w.delay = 1.0  # still running when the demotes are planned: a viewer's finished one holds its own disk only
    if case == "viewer":
        r.w.runner.watched["m0"] = r.w.clock()
    r.w.run()
    assert r.w.ops("promote") == ["m0"]
    assert r.order == (["m2"] if case == "nobody" else [])
    r.w.runner.watched.clear()
    r.w.run()
    assert "m1" in r.order, "the promote is over: its disk goes on"


def test_a_promote_that_starts_later_stops_only_its_own_disk(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a", "b"], demote_concurrency=2)
    run, qualify = r.w.runner, r.w._qualify

    def begins(row, *a, **kw):  # a promote on disk a starts while both rows are being qualified
        run.promote_key["p"] = "a"
        run.promote_running.add("p")
        return qualify(row)
    run.deps.qualify = begins
    r.w.run()
    assert r.order == ["m1"]
    now = r.w.clock()
    assert [run._demote_block(now, key=k) for k in ("a", "b", "?", "")] == ["a promote is pending", "", "a promote is pending", ""]
    run.promote_key.clear()  # its disk is unknown: every disk waits
    assert run._demote_block(now, key="b") == run._demote_block(now) == "a promote is pending"


def test_an_unanswered_search_holds_only_the_rows_that_would_search(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a", "a", "a", "b", "b"], demote_concurrency=2)
    run, now = r.w.runner, r.w.clock()
    run._tonight(now)["indexers_hold"] = now + 900
    r.w.state.kv_set(None, "nzb_ahead", {"m1": [1, 1, now - 60], "m2": [1, 1, now - 60, "refused"], "m3": [1, 1, now - 60],
                                         "m4": [1, 1, now - newznab.SEARCH_KEEP_S]})
    r.w.run()
    assert sorted(r.order) == sorted(r.w.ops("qualify")) == ["m1", "m3"], "found ahead: no search, no wait"
    r.w.clock.t += 901
    r.w.run()
    assert {"m0", "m4"} <= set(r.order)


def test_a_row_past_its_qualify_is_not_dropped_for_another_rows_search(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a"], demote_concurrency=2)
    run, qualify = r.w.runner, r.w._qualify

    def unanswered(row, *a, **kw):
        run.night["indexers_hold"] = r.w.clock() + 900
        return qualify(row)
    run.deps.qualify = unanswered
    r.w.run()
    assert r.order == ["m0"]
