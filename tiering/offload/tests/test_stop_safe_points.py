"""A runner stop (SIGTERM) ends the long operations at a safe point and defers them (as e4154bf
does for a release swap): STOPPED, the row left resumable, no try, failure, alert or bad mark."""

import os


from fakes_intake import FakeNewznab  # noqa: F401  (keeps the path set up as the sibling tests do)
from tiering.offload import altmount as am
from tiering.offload import ops, runner, substitute
from tiering.offload import state as st
from tiering.offload.tests import test_weekly as tw
from tiering.offload.tests.test_ops import ID, MIB, Env, FakeReader
from tiering.offload.tests.test_ops_wait import CS, HEAD, N, SIZE, fill_lines
from tiering.offload.tests.test_qualify import World as QWorld
from tiering.offload.tests.test_restore import Importer, Remote, e, restore  # noqa: F401
from tiering.offload.tests.test_runner import Res
from tiering.offload.tests.test_runner import w as rw  # noqa: F401


def test_the_stopped_reason_is_one_string():
    assert ops.STOPPED == runner.STOPPED == substitute.STOPPED


class StopAfter(FakeReader):
    """Raises the stop flag once ``n`` ranges have been read."""

    def __init__(self, data, n, flag):
        super().__init__(data)
        self.n, self.flag = n, flag

    def read_range(self, remote_path, offset, length):
        out = super().read_range(remote_path, offset, length)
        if len(self.calls) >= self.n:
            self.flag.append(1)
        return out


def kinds(env):
    return [x["kind"] for x in st.events(env.db, ID)]


def test_a_stop_during_the_promote_fill_keeps_the_chunks_and_a_later_run_finishes(tmp_path):
    env = Env(tmp_path, size=SIZE)
    assert env.offload().ok
    flag = []
    rd = StopAfter(env.data, 3, flag)
    r = env.promote(rd, stop=lambda: bool(flag))
    assert not r.ok and r.reason == ops.STOPPED and len(rd.calls) == 3  # no 4th chunk
    row = st.get(env.db, ID)
    assert row["state"] == "promoting" and os.path.islink(env.lib)  # L still the symlink: nothing swapped
    assert len(fill_lines(env)) == 3  # the three fsynced chunks stay listed
    assert not any(k.endswith("failed") or "mismatch" in k for k in kinds(env))
    rd2 = FakeReader(env.data)
    r = env.promote(rd2)
    assert r.ok and r.state == "whole" and env.read_lib() == env.data
    assert len(rd2.calls) == N - 3  # went on from the listed chunks
    assert CS and HEAD  # (sizes used by the layout above)


def test_a_stop_during_the_promote_hash_defers_with_the_stub_in_place(tmp_path):
    env = Env(tmp_path, size=SIZE)
    assert env.offload().ok
    seen = []

    def stop():  # false through the fill, true once the whole-file hash starts reading
        seen.append(1)
        return len(seen) > N + 2
    r = env.promote(FakeReader(env.data), stop=stop)
    assert not r.ok and r.reason == ops.STOPPED
    assert os.path.islink(env.lib) and st.get(env.db, ID)["state"] == "promoting"
    assert len(fill_lines(env)) == N  # the fill finished: the stop was in the hash
    assert env.promote().ok and env.read_lib() == env.data


def test_a_stop_during_the_offload_scan_leaves_the_hardlink_stub_and_resumes(tmp_path):
    env = Env(tmp_path, size=SIZE)
    n = []

    def stop():
        n.append(1)
        return len(n) > 2
    r = env.offload(stop=stop)
    assert not r.ok and r.reason == ops.STOPPED and len(n) == 3
    row = st.get(env.db, ID)
    assert row["state"] == "offloading" and row["step"] == 2  # the documented resume state
    assert os.path.exists(env.lib) and not os.path.islink(env.lib)  # L untouched: no stub swap yet
    with open(env.lib, "rb") as f:
        assert f.read() == env.data
    assert "failed" not in kinds(env)
    r = env.offload()
    assert r.ok and r.state == "offloaded" and os.path.islink(env.lib)


def test_a_stop_during_the_restore_copy_keeps_l_and_the_marker_and_resumes(e, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ops, "RESTORE_SYNC_EVERY", MIB)
    flag, rem = [], Remote(e.new)
    real = rem.read_range

    def read(remote, off, n):
        if len(rem.reads) >= 3:
            flag.append(1)
        return real(remote, off, n)
    rem.read_range = read
    imp = Importer()
    res = restore(e, remote=rem, importer=imp, chunk=MIB, stop=lambda: bool(flag))
    assert not res.ok and res.reason == ops.STOPPED
    assert os.path.islink(e.lib) and st.get(e.db, ID)["state"] == "offloaded"  # old file untouched
    assert os.path.exists(e.lib + ops.RESTORE_TMP_SUFFIX) and st.kv_get(e.db, f"restore:{ID}")
    assert "restore_failed" not in [x["kind"] for x in st.events(e.db, ID)]
    good = Remote(e.new)
    res = restore(e, remote=good, importer=imp, chunk=MIB)
    assert res.ok and len(imp.calls) == 1 and min(good.reads) >= 2 * MIB
    assert (e.root / "lib" / "Other.Release.2020.1080p.mkv").read_bytes() == e.new


def test_a_stop_during_the_restore_verify_keeps_the_copy_for_the_next_call(e):  # noqa: F811
    flag = []

    class Halting(Remote):
        def read_range(self, remote, offset, length):
            out = super().read_range(remote, offset, length)
            if offset + length >= len(self.data):
                flag.append(1)  # the stop arrives with the copy's last range
            return out
    imp = Importer()
    res = restore(e, remote=Halting(e.new), importer=imp, stop=lambda: bool(flag))
    assert not res.ok and res.reason == ops.STOPPED
    mk = st.kv_get(e.db, f"restore:{ID}")
    assert st.get(e.db, ID)["step"] == ops.RESTORE_COPIED and mk["copied"] == len(e.new)  # copied whole, verify not run
    assert os.path.islink(e.lib) and st.get(e.db, ID)["state"] == "offloaded"
    assert "restore_failed" not in kinds(e)
    rem = Remote(e.new)
    res = restore(e, remote=rem, importer=imp)
    assert res.ok and len(imp.calls) == 1 and rem.reads == []  # no second copy


def test_a_stop_inside_the_restore_remote_hash_keeps_the_copy(e):  # noqa: F811
    class Halting(Remote):
        def sha256_full(self, remote, stop=None):
            raise am.ReadStopped()
    imp = Importer()
    res = restore(e, remote=Halting(e.new), importer=imp, stop=lambda: False)
    assert not res.ok and res.reason == ops.STOPPED
    assert os.path.exists(e.lib + ops.RESTORE_TMP_SUFFIX) and "restore_failed" not in kinds(e)
    assert restore(e, remote=Remote(e.new), importer=imp).ok


def test_a_stop_in_the_qualify_hash_is_not_a_strike_and_a_rerun_passes(tmp_path):
    w = QWorld(tmp_path)
    try:
        r = w.run(stop=lambda: True)
        assert not r.ok and r.reasons == ["stopped"] and "sha256" not in r.fields
        assert w.run().ok
    finally:
        w.close()


def test_a_stop_leaves_no_stale_alert_for_rows_it_did_not_reach(tmp_path):
    we = tw.Env(tmp_path, ["A", "B", "C"])
    for r in we.state.rows.values():
        r["last_stat_ok_ts"] = tw.DAY15 - 10 * 86400  # stale: an unreached row would alert
    n, alerts = [], []

    def stop():
        n.append(1)
        return len(n) > 1
    try:
        we.run(stop=stop, alert=alerts.append)
        assert not any("no complete STAT check" in a for a in alerts)
    finally:
        we.close()


def test_a_stopped_nightly_check_is_not_recorded_and_runs_again_at_start(rw):  # noqa: F811
    rw.row("a", 1, rw.movie(1), "offloaded")

    def weekly(db, summary=None, **kw):
        summary.update(finished=False, unreached=["a"])
    rw.runner.deps.weekly = weekly
    rw.runner.stop.set()
    rw.runner._weekly_worker()
    assert rw.runner.weekly_last == 0.0
    assert rw.runner._kv_get(rw.runner._open(), "weekly_last_ts") is None


def test_a_stopped_auto_restore_goes_to_the_lost_flow_without_an_alert(rw):  # noqa: F811
    rw.row("a", 1, rw.movie(1), "offloaded")
    marked = []

    class Rd:
        def mark_lost(self, db, id, kind, why):
            marked.append(id)
    rw.runner._redl = Rd()
    rw.runner.redownloader = lambda: Rd()
    rw.runner.deps.restore = lambda db, row, apply, keep_name, **kw: Res(False, "offloaded", 1, runner.STOPPED)
    rw.runner._restore_one("a", "bad_chunk")
    assert marked == ["a"] and not os.path.exists(rw.cfg.alerts)


def test_a_stop_ends_the_weekly_check_like_a_spent_budget(tmp_path):
    we = tw.Env(tmp_path, ["A", "B", "C"])
    n = []

    def stop():
        n.append(1)
        return len(n) > 1  # the first row is checked, the rest are not started
    summary = {}
    we.run(stop=stop, summary=summary)
    assert summary["finished"] is False and len(summary["unreached"]) == 2
    summary = {}
    we.run(summary=summary)
    assert summary["finished"] is True and summary["unreached"] == []


def test_a_stop_inside_the_weekly_full_read_leaves_the_rotation_where_it_was(tmp_path):
    we = tw.rotation_env(tmp_path, 4)
    try:
        good = {r["remote_path"]: r["sha256"] for r in we.state.rows.values()}

        flag = []

        class Rd(tw.SpyReader):
            def __init__(self, good, halt):
                super().__init__(good)
                self.halt = halt

            def sha256_full(self, path, stop=None):
                if self.halt:
                    flag.append(1)  # the stop arrives while the read is in progress
                if self.halt and stop():
                    raise am.ReadStopped()
                return super().sha256_full(path)
        att = str(tmp_path / "att.json")
        out = we.run(reader=Rd(good, True), now=tw.DAY3, attempts_path=att, stop=lambda: bool(flag))
        assert not any(r.get("failed") for r in out)
        rd = Rd(good, False)
        we.run(reader=rd, now=tw.DAY3 + 60, attempts_path=att)
        assert rd.calls == ["/N03.mkv"]  # the stopped row is read next, not skipped for the rotation
    finally:
        we.close()


def test_a_stopped_promote_costs_no_backoff_and_no_alert(rw):  # noqa: F811
    rw.row("a", 1, rw.movie(1), "offloaded")
    rw.runner._after(rw.runner._open(), "a", "promote", Res(False, "promoting", 1, runner.STOPPED))
    assert "a" not in rw.runner.fails and "a" not in rw.runner.retry_after
    assert not os.path.exists(rw.cfg.alerts)
