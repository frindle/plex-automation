"""Several demotes at once, at most one per disk; the night's cap and the NNTP limit hold."""
import threading
import time

from test_runner import GB, World, Res
from offload import usenet_read as ur
from offload.nntp_stat import NntpUnavailable, ProviderCfg
from offload.runner import Runner


class Rig:
    """A World whose demote waits `hold` seconds and records how many ran at once."""

    def __init__(self, tmp_path, monkeypatch, disks, hold=0.15, **cfg):
        self.cur = self.peak = 0
        self.mu = threading.Lock()
        self.hold, self.order, self.queue = hold, [], []
        self.during = None  # optional hook(row) run inside the demote
        rig = self

        def demote(world, db, row, apply):
            with rig.mu:
                rig.cur += 1
                rig.peak = max(rig.peak, rig.cur)
                rig.order.append(row["id"])
            try:
                if rig.during:
                    return rig.during(world, db, row)
                time.sleep(rig.hold)
                world.state.set_state(db, row["id"], "offloaded")
                return Res(True, "offloaded")
            finally:
                with rig.mu:
                    rig.cur -= 1
        monkeypatch.setattr(World, "_demote", demote)
        self.w = World(tmp_path, monkeypatch, **cfg)
        for i, d in enumerate(disks):
            self.w.row(f"m{i}", i, self.w.movie(i), "whole")
        monkeypatch.setattr(Runner, "_demote_key", lambda s, id: disks[int(id[1:])]
                            if s.cfg.demote_concurrency > 1 else 0)
        spawn = Runner._spawn_demote_worker

        def snap(s):
            self.queue = list(s.demote_todo)
            spawn(s)
        monkeypatch.setattr(Runner, "_spawn_demote_worker", snap)


def test_two_disks_overlap(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a", "b"], demote_concurrency=2)
    r.w.run()
    assert sorted(r.order) == ["m0", "m1"] and r.peak == 2


def test_one_disk_never_overlaps(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a", "a", "a"], demote_concurrency=3)
    r.w.run()
    assert len(r.order) == 3 and r.peak == 1


def test_concurrency_one_runs_in_queue_order(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a", "b", "c"], hold=0.02)
    r.w.run()
    assert r.peak == 1 and r.order == r.queue and len(r.order) == 3


def test_a_busy_disk_does_not_hold_up_a_later_row_on_a_free_one(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, ["a", "a", "b"], demote_concurrency=2)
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


def _file(cfg, factory, gated=True):
    return ur.UsenetFile(b"", cfg, 10, conn_factory=factory, gated=gated)


class _C:
    def __init__(self, log, bad=False):
        self.log, self.bad = log, bad

    def open(self):
        if self.bad:
            raise NntpUnavailable("network", "down")
        self.log.append("open")

    def close(self):
        self.log.append("close")

    def body(self, mid):
        return [b"x"]


def test_nntp_limit_holds_and_is_released_after_an_exception():
    cfg = ProviderCfg("127.0.0.1", port=1, tls=False)
    log = []
    a, b = _file(cfg, lambda c: _C(log)), _file(cfg, lambda c: _C(log))
    a._body_once(0, "m")
    done = threading.Event()

    def other():
        b._body_once(0, "m")
        done.set()
    t = threading.Thread(target=other)
    t.start()
    assert not done.wait(0.3) and log.count("open") == 1  # a second file waits for the gate
    ungated = _file(cfg, lambda c: _C(log), gated=False)
    ungated._body_once(0, "m")  # promotes do not share it
    a.release()
    assert done.wait(5) and log.count("open") == 3
    t.join()
    b.release()
    ungated.close()
    # a connection that fails to open gives the gate back
    bad = _file(cfg, lambda c: _C(log, bad=True))
    try:
        bad._body_once(0, "m")
    except NntpUnavailable:
        pass
    good = _file(cfg, lambda c: _C(log))
    good._body_once(0, "m")
    good.close()
