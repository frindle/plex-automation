"""Guards around promote and restore that keep a row from being lost or stuck:

- a reader outage never fails a row as 'remote unreadable' (which starts the lost-file flow)
- a damaged stub that cannot be rebuilt right now is a retry, not a lost file
- a full disk tells waiting players at once
- an arr replace/rename of L during a promote does not leave a stuck or wrongly failed row
- a row whose L the arr's delete removed can still be restored
"""
import os

import pytest

from tiering.offload import ops
from tiering.offload import state as st
from tiering.offload.runner import ORPHAN_NOTES, UNOBTAINABLE
from tiering.offload.tests.test_ops import ID, MIB, Crash, Env, FakeReader, _punch_supported
from tiering.offload.tests.test_restore import REMOTE, Importer, Remote  # noqa: F401

pytestmark = pytest.mark.skipif(not _punch_supported(), reason="no PUNCH_HOLE")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "_sleep", lambda s: None)
    e = Env(tmp_path)
    assert e.offload().ok
    yield e
    e.db.close()


def fill_lines(env):
    try:
        with open(os.path.join(os.path.dirname(env.manifest), f"{ID}.fill")) as f:
            return f.read().split("\n")[:-1]
    except FileNotFoundError:
        return []


def row(env):
    return st.get(env.db, ID)


# ---- a read-error outage is not a lost file

def test_outage_alone_does_not_fail_the_row(env):
    for _ in range(5):
        r = env.promote(FakeReader(env.data, fail_times=10**6))
        assert not r.ok and r.state == "promoting"
    assert row(env)["state"] == "promoting"
    assert env.promote().ok  # the remote is back: the promote completes


def test_read_errors_over_the_span_still_fail_the_row(env, monkeypatch):
    monkeypatch.setenv("TIERING_READ_ERROR_SPAN_S", "0")
    r = None
    for _ in range(ops.READ_ERROR_LIMIT):
        r = env.promote(FakeReader(env.data, fail_times=10**6))
    assert r.state == "failed" and r.reason == ops.REASON_UNREADABLE
    assert row(env)["state"] == "failed"


def test_a_success_between_read_errors_resets_the_run(env, monkeypatch):
    monkeypatch.setenv("TIERING_READ_ERROR_SPAN_S", "0")
    for _ in range(ops.READ_ERROR_LIMIT - 1):
        assert not env.promote(FakeReader(env.data, fail_times=10**6)).ok
    st.log_event(env.db, ID, "promote_short_remote", {})  # any other event ends the run
    r = env.promote(FakeReader(env.data, fail_times=10**6))
    assert r.state == "promoting"


# ---- a damaged stub that cannot be rebuilt now is not a lost file

class WrongSize(FakeReader):
    def read_range(self, remote_path, offset, length):
        return super().read_range(remote_path, offset, length)[:-1]


def damage_head(env):
    with open(env.stub, "r+b") as f:
        b = f.read(1)
        f.seek(0)
        f.write(bytes([b[0] ^ 0xFF]))


def test_damaged_stub_with_a_bad_remote_answer_is_a_retry(env, monkeypatch):
    monkeypatch.setenv("TIERING_RESTUB_RETRY_S", "0")
    damage_head(env)
    r = env.promote(WrongSize(env.data))
    assert not r.ok and r.state == "promoting" and r.reason != ops.REASON_UNREADABLE
    assert row(env)["state"] == "promoting"
    assert env.promote().ok  # the remote answers right again
    with open(env.lib, "rb") as f:
        assert f.read() == env.data


def test_a_stub_that_stays_unrepairable_never_reads_as_a_lost_file(env, monkeypatch):
    monkeypatch.setenv("TIERING_RESTUB_RETRY_S", "0")
    damage_head(env)
    r = None
    for _ in range(ops.READ_ERROR_LIMIT):
        r = env.promote(WrongSize(env.data))
    assert r.state == "failed" and r.reason == ops.REASON_STUB_DAMAGED
    assert r.reason not in UNOBTAINABLE


# ---- a full disk tells the waiting players at once

def test_disk_full_precheck_writes_a_failed_line_then_drops_it(env, monkeypatch):
    seen = []
    monkeypatch.setattr(ops, "_sleep", lambda s: seen.append(fill_lines(env)))
    monkeypatch.setattr(ops.shutil, "disk_usage",
                        lambda p: type("U", (), {"total": 10**12, "free": 1000, "used": 0})())
    r = env.promote(FakeReader(env.data))
    assert not r.ok and r.state == "promoting"
    assert seen and seen[0] and seen[0][-1].startswith("failed "), seen
    assert not any(ln.startswith("failed ") for ln in fill_lines(env))  # dropped again


# ---- L replaced or renamed while a promote runs

def test_l_replaced_while_promoting_fails_the_row_with_an_orphan_note(env):
    with pytest.raises(Crash):
        env.promote(after_step=env.hook(1))  # crash at step 1: the row sits in promoting
    assert row(env)["state"] == "promoting"
    os.unlink(env.lib)
    with open(env.lib, "wb") as f:  # the arr imports an upgrade at the same path
        f.write(b"new release")
    r = env.promote()
    assert r.state == "failed" and r.reason == "L replaced"
    assert row(env)["restore_note"] in ORPHAN_NOTES
    assert any(ln.startswith("failed ") for ln in fill_lines(env))


def test_l_replaced_before_the_swap_gets_an_orphan_note(env):
    def hook(step):
        env.fake_tierfs()
        if step == 3:
            os.unlink(env.lib)
            with open(env.lib, "wb") as f:
                f.write(b"new release")
    r = env.promote(after_step=hook)
    assert r.state == "failed"
    assert row(env)["restore_note"] in ORPHAN_NOTES


def test_l_renamed_during_the_fill_does_not_fail_a_filled_stub(env):
    moved = os.path.join(os.path.dirname(env.lib), "Renamed (2020).mkv")

    def hook(step):
        env.fake_tierfs()
        if step == 3:
            os.rename(env.lib, moved)
    r = env.promote(after_step=hook)
    assert not r.ok and r.state == "promoting"
    assert row(env)["state"] == "promoting"
    assert not any(ln.startswith("failed ") for ln in fill_lines(env))


# ---- a lost row can be restored although the arr's delete removed L

LOST = "lost: re-download requested"


def lose(env, tmp_path):
    nzb = tmp_path / "restore.nzb"
    nzb.write_bytes(b"<nzb/>")
    st.upsert(env.db, {"id": ID, "nzb_path2": str(nzb)})
    os.unlink(env.lib)  # the arr's delete removed the symlink
    st.set_state(env.db, ID, "failed", restore_note=LOST)


def test_lost_row_is_restored_with_the_symlink_put_back(env, tmp_path):
    lose(env, tmp_path)
    new = os.urandom(41 * MIB + 777)
    res = ops.restore_from_path(env.db, ID, Importer(), Remote(new), apply=True,
                                keep_name=False, tierfs_mount=str(tmp_path / "mount"))
    assert res.ok, res
    out = tmp_path / "lib" / "Other.Release.2020.1080p.mkv"
    assert out.read_bytes() == new
    assert not os.path.lexists(env.lib)  # the symlink was swapped for the file
    assert row(env)["restore_note"] == ops.RESTORED_NOTE


def test_lost_row_without_a_mount_keeps_the_old_refusal(env, tmp_path, monkeypatch):
    monkeypatch.delenv("TIERFS_MOUNT", raising=False)
    lose(env, tmp_path)
    res = ops.restore_from_path(env.db, ID, Importer(), Remote(env.data), apply=True,
                                keep_name=False)
    assert not res.ok and res.reason == "L is not the tierfs symlink for this id"


def test_a_failed_lost_restore_leaves_l_missing_again(env, tmp_path):
    lose(env, tmp_path)
    res = ops.restore_from_path(env.db, ID, Importer(exc=RuntimeError("x")), Remote(env.data),
                                apply=True, keep_name=False, tierfs_mount=str(tmp_path / "mount"))
    assert not res.ok
    assert not os.path.lexists(env.lib)
    assert row(env)["state"] == "failed" and row(env)["restore_note"] == LOST


def test_a_non_lost_failed_row_with_l_missing_is_still_refused(env, tmp_path):
    lose(env, tmp_path)
    st.set_state(env.db, ID, "failed", restore_note="something else")
    res = ops.restore_from_path(env.db, ID, Importer(), Remote(env.data), apply=True,
                                keep_name=False, tierfs_mount=str(tmp_path / "mount"))
    assert not res.ok and res.reason == "L is not the tierfs symlink for this id"


# ---- the promote's own bookkeeping

def test_l_renamed_before_the_promote_still_fills_the_stub(env):
    with pytest.raises(Crash):
        env.promote(after_step=env.hook(1))
    st.set_state(env.db, ID, "promoting", step=0)
    os.rename(env.lib, env.lib + ".renamed")
    r = env.promote(after_step=env.hook(expect_L=False))
    assert not r.ok and r.state == "promoting"  # waits for L, never failed
    assert row(env)["step"] >= 2  # filled and verified
    assert not any(ln.startswith("failed ") for ln in fill_lines(env))


def test_stub_rebuild_drops_the_stale_fill_file_before_the_rename(env, monkeypatch):
    from tiering.offload import restub
    damage_head(env)
    with open(os.path.join(os.path.dirname(env.manifest), f"{ID}.fill"), "w") as f:
        f.write("0\n")
    seen = []
    real = os.rename

    def rename(a, b):
        if b == env.stub:
            seen.append(bool(fill_lines(env)))
        return real(a, b)
    monkeypatch.setattr(restub.os, "rename", rename)
    assert env.promote().ok
    assert seen == [False]


def test_a_row_failed_elsewhere_mid_promote_keeps_its_mark(env):
    def hook(step):
        env.fake_tierfs()
        if step == 1:
            st.set_state(env.db, ID, "failed", restore_note="bad chunk")
    r = env.promote(after_step=hook)
    assert r.state == "failed" and not r.ok
    assert row(env)["state"] == "failed" and row(env)["restore_note"] == "bad chunk"


def test_a_failed_line_left_by_a_cut_short_promote_is_dropped_on_resume(env):
    with pytest.raises(Crash):
        env.promote(after_step=env.hook(1))
    st.set_state(env.db, ID, "promoting", step=0)
    ops._mark_failed(ops.fill_path(os.path.dirname(env.manifest), ID), 0)  # restart during the hold
    assert env.promote().ok
