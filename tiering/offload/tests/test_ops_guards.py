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


def test_a_test_unreadable_row_fails_without_waiting_out_the_span(env):
    from tiering.offload.runner import TestUnreadable

    class Dead(FakeReader):
        def read_range(self, remote_path, offset, length):
            raise TestUnreadable(5, "test")

    r = None
    for _ in range(ops.READ_ERROR_LIMIT):  # the default 24 h span stands: only the error type differs
        r = env.promote(Dead(env.data))
    assert r.state == "failed" and r.reason == ops.REASON_UNREADABLE
    assert r.reason in UNOBTAINABLE  # so the runner takes the switch, replace or lost route
    assert not env.promote(FakeReader(env.data, fail_times=10**6)).ok


def test_a_success_between_read_errors_resets_the_run(env, monkeypatch):
    monkeypatch.setenv("TIERING_READ_ERROR_SPAN_S", "0")
    for _ in range(ops.READ_ERROR_LIMIT - 1):
        assert not env.promote(FakeReader(env.data, fail_times=10**6)).ok
    st.log_event(env.db, ID, "promote_short_remote", {})  # any other event ends the run
    r = env.promote(FakeReader(env.data, fail_times=10**6))
    assert r.state == "promoting"


@pytest.mark.parametrize("kind", ["register_unlisted", "weekly_flag"])
def test_a_check_or_register_event_between_read_errors_keeps_the_run(env, monkeypatch, kind):
    assert kind in ops.NO_VERDICT_EVENTS
    monkeypatch.setenv("TIERING_READ_ERROR_SPAN_S", "0")
    for _ in range(ops.READ_ERROR_LIMIT - 1):
        assert not env.promote(FakeReader(env.data, fail_times=10**6)).ok
        st.log_event(env.db, ID, kind, {})  # logged every night on such a row: it says nothing about the remote
    r = env.promote(FakeReader(env.data, fail_times=10**6))
    assert r.state == "failed" and r.reason == ops.REASON_UNREADABLE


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


@pytest.mark.parametrize("content, gone", [(b"failed 0\n", True), (b"open 0\nfailed 0\n", False)])
def test_disk_full_removes_the_fill_file_this_promote_emptied_but_not_one_with_content(env, monkeypatch, content, gone):
    with pytest.raises(Crash):
        env.promote(after_step=env.hook(1))
    st.set_state(env.db, ID, "promoting", step=0)
    fp = ops.fill_path(os.path.dirname(env.manifest), ID)
    with open(fp, "wb") as f:  # what a cut-short hold leaves
        f.write(content)
    monkeypatch.setattr(ops, "_sleep", lambda s: None)
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda p: type("U", (), {"total": 10**12, "free": 1000, "used": 0})())
    assert not env.promote(FakeReader(env.data)).ok
    assert os.path.exists(fp) is not gone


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
    assert not r.ok and r.state == "offloaded"
    assert row(env)["state"] == "offloaded"  # where the runner follows a rename or finds a delete
    assert not any(ln.startswith("failed ") for ln in fill_lines(env))
    assert fill_lines(env)  # the fill is kept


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


def test_a_redownloaded_lost_row_is_not_relinked(env, tmp_path):
    lose(env, tmp_path)
    st.set_state(env.db, ID, "failed", restore_note="lost: re-downloaded")
    res = ops.restore_from_path(env.db, ID, Importer(), Remote(env.data), apply=True,
                                keep_name=False, tierfs_mount=str(tmp_path / "mount"))
    assert not res.ok and res.reason == "L is not the tierfs symlink for this id"
    assert not os.path.lexists(env.lib)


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
    assert not r.ok and r.state == "offloaded"  # waits for L, never failed
    assert fill_lines(env)  # filled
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
    fp = ops.fill_path(os.path.dirname(env.manifest), ID)
    with open(fp, "wb") as f:  # the cut-short promote had only its failed line; the middle is to fetch
        f.write(b"failed 0\n")
    damage_head(env)  # the stub repair reads the remote before _fill_middle ever starts
    seen = []

    class Watching(FakeReader):
        def read_range(self, remote_path, offset, length):
            seen.append(any(ln.startswith("failed ") for ln in fill_lines(env)))
            return super().read_range(remote_path, offset, length)
    assert env.promote(Watching(env.data)).ok
    assert seen and not any(seen)  # tierfs would send no want while a failed line stood


# ---- an arr rename or delete of L while a row promotes

def _rename_at_swap(env, name="Renamed (2020).mkv"):
    moved = os.path.join(os.path.dirname(env.lib), name)

    def hook(step):
        env.fake_tierfs()
        if step == 3 and os.path.lexists(env.lib):
            os.rename(env.lib, moved)
    return moved, hook


def test_rename_at_the_swap_returns_the_row_to_offloaded_and_completes_at_the_new_path(env):
    moved, hook = _rename_at_swap(env)
    r = env.promote(after_step=hook)
    assert not r.ok and r.state == "offloaded"
    assert row(env)["state"] == "offloaded"
    # the runner's _l_moved follows the rename for an offloaded row
    assert st.update_if(env.db, ID, "offloaded", lib_path=moved)
    r = env.promote(after_step=env.hook(expect_L=False))
    assert r.ok and row(env)["state"] == "whole"
    with open(moved, "rb") as f:
        assert f.read() == env.data


def test_delete_at_the_swap_leaves_an_offloaded_row_for_the_gone_flow(env):
    def hook(step):
        env.fake_tierfs()
        if step == 3 and os.path.lexists(env.lib):
            os.unlink(env.lib)
    r = env.promote(after_step=hook)
    assert not r.ok and r.state == "offloaded"
    assert row(env)["state"] == "offloaded"  # _reconcile and _l_gone act on offloaded rows only
    assert os.path.isfile(env.stub)  # nothing freed


def test_another_ids_link_at_l_waits_instead_of_orphaning(env):
    st.upsert(env.db, {"id": "other-id", "lib_path": "/x/other.mkv", "remote_path": "/r/o.mkv",
                       "nzb_path": "/n/o.nzb", "rating_key": "2", "kind": "movie", "sha256": "0" * 64})

    def hook(step):
        env.fake_tierfs()
        if step == 3:
            os.unlink(env.lib)
            os.symlink(os.path.join(os.path.dirname(env.entry), "other-id.mkv"), env.lib)
    r = env.promote(after_step=hook)
    assert not r.ok and r.state == "promoting"
    assert row(env)["state"] == "promoting" and row(env)["restore_note"] not in ORPHAN_NOTES
    # the runner's retry: only the other-id guard stops the takeover branch and the orphan cleanup
    r = env.promote()
    assert not r.ok and r.state == "promoting"
    assert row(env)["state"] == "promoting" and row(env)["restore_note"] not in ORPHAN_NOTES
    assert os.path.isfile(env.stub)


def _other_row(env):
    st.upsert(env.db, {"id": "other-id", "lib_path": "/x/other.mkv", "remote_path": "/r/o.mkv",
                       "nzb_path": "/n/o.nzb", "rating_key": "2", "kind": "movie", "sha256": "0" * 64})


def _other_link_at_l(env):
    os.unlink(env.lib)
    os.symlink(os.path.join(os.path.dirname(env.entry), "other-id.mkv"), env.lib)


def test_a_permanent_other_id_link_at_l_keeps_the_row_promoting(env):
    # a name swap: handing the row back to offloaded would let the runner's reconcile fail it
    # as "L replaced" and the orphan cleanup free the stub its own link still serves
    _other_row(env)

    def hook(step):
        env.fake_tierfs()
        if step == 3:
            _other_link_at_l(env)
    r = env.promote(after_step=hook)
    for _ in range(20):
        assert not r.ok and r.state == "promoting" and r.reason == ops.REASON_OTHER_ID_LINK
        assert row(env)["state"] == "promoting" and int(row(env)["step"]) == 3
        r = env.promote()
    assert row(env)["restore_note"] not in ORPHAN_NOTES and os.path.isfile(env.stub)
    assert os.readlink(env.lib).endswith("other-id.mkv")  # never swapped over


def test_an_other_id_link_before_the_fill_still_fills_the_stub(env):
    # an outage stops the fill at step 0, then an arr name swap puts another row's link at L:
    # the next promote fills the stub (its players are served wherever its link is now) and
    # waits at the swap, whatever step the swap landed on
    _other_row(env)
    env.fake_tierfs()
    r = env.promote(FakeReader(env.data, fail_times=10**6))
    assert r.state == "promoting" and int(row(env)["step"]) == 0
    assert not any(ln.isdigit() for ln in fill_lines(env))
    _other_link_at_l(env)
    r = env.promote(after_step=env.hook(expect_L=False))  # the other row's link dangles here
    assert not r.ok and r.state == "promoting" and r.reason == ops.REASON_OTHER_ID_LINK
    assert int(row(env)["step"]) == 3  # filled, checked and dated: only the swap waits
    with open(env.stub, "rb") as f:
        assert f.read() == env.data
    assert not any(ln.startswith("failed ") for ln in fill_lines(env))
    assert os.readlink(env.lib).endswith("other-id.mkv")


def test_the_runner_shuffle_reason_is_the_ops_reason():
    from tiering.offload.runner import SHUFFLE_REASON
    assert SHUFFLE_REASON == ops.REASON_OTHER_ID_LINK


# ---- a local write error mid-fill tells the players and stays resumable

@pytest.mark.parametrize("err,kind", [(28, "promote_disk_full"), (5, "promote_write_error")])
def test_a_local_write_error_mid_fill_writes_a_failed_line_then_drops_it(env, monkeypatch, err, kind):
    seen = []
    monkeypatch.setattr(ops, "_sleep", lambda s: seen.append(fill_lines(env)))

    def boom(*a, **k):
        raise OSError(err, os.strerror(err))
    monkeypatch.setattr(ops.os, "pwrite", boom)
    r = env.promote(FakeReader(env.data))
    monkeypatch.undo()
    assert not r.ok and r.state == "promoting"
    assert seen and seen[0] and seen[0][-1].startswith("failed "), seen
    assert not any(ln.startswith("failed ") for ln in fill_lines(env))
    assert row(env)["state"] == "promoting"
    assert kind in [e["kind"] for e in st.events(env.db, ID)]


def test_a_failing_failed_line_write_does_not_raise(env, monkeypatch, tmp_path):
    real = os.write

    def boom(fd, data):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(ops.os, "write", boom)
    ops._mark_failed(str(tmp_path / "x.fill"), 0)  # logged, not raised
    monkeypatch.setattr(ops.os, "write", real)


def test_write_atomic_finishes_a_short_write_and_leaves_no_cut_file(monkeypatch, tmp_path):
    real, final, data = os.write, str(tmp_path / "x.chunks"), bytes(range(256)) * 4
    with monkeypatch.context() as m:  # a nearly full disk: each write takes a part and raises nothing
        m.setattr(ops.os, "write", lambda fd, b: real(fd, bytes(b[:100])))
        ops._write_atomic(final, data)
    with open(final, "rb") as f:
        assert f.read() == data

    def full(fd, b):
        raise OSError(28, "No space left on device")
    with monkeypatch.context() as m:
        m.setattr(ops.os, "write", full)
        with pytest.raises(OSError):
            ops._write_atomic(final, b"new")
    with open(final, "rb") as f:
        assert f.read() == data  # the old file stands
    assert os.listdir(tmp_path) == ["x.chunks"]  # and no temp file is left on the full disk


# ---- the promote's state writes never override another writer

def test_a_failed_mark_written_before_the_first_promote_write_is_kept(env, monkeypatch):
    real = ops.exchange_available

    def late():
        st.set_state(env.db, ID, "failed", restore_note="bad chunk")
        return real()
    monkeypatch.setattr(ops, "exchange_available", late)
    r = env.promote()
    assert not r.ok
    assert row(env)["state"] == "failed" and row(env)["restore_note"] == "bad chunk"


def test_a_failed_mark_between_the_exchange_and_the_record_does_not_strand_a_whole_l(env, monkeypatch):
    real = ops._try_exchange

    def exch(a, b):
        real(a, b)
        st.set_state(env.db, ID, "failed", restore_note="auto restore")
    monkeypatch.setattr(ops, "_try_exchange", exch)
    r = env.promote()
    assert r.ok and row(env)["state"] == "whole"
    with open(env.lib, "rb") as f:
        assert f.read() == env.data


# ---- stub damage tells the players too

def test_a_damaged_stub_with_the_remote_down_writes_a_failed_line(env, monkeypatch):
    seen = []
    monkeypatch.setenv("TIERING_RESTUB_RETRY_S", "0")
    monkeypatch.setattr(ops, "_sleep", lambda s: seen.append(fill_lines(env)))
    damage_head(env)
    r = env.promote(FakeReader(env.data, fail_times=10**6))
    assert not r.ok and r.state == "promoting"
    assert seen and seen[0] and seen[0][-1].startswith("failed "), seen
    assert not any(ln.startswith("failed ") for ln in fill_lines(env))


def test_an_unrepairable_stub_retry_writes_a_failed_line_then_drops_it(env, monkeypatch):
    seen = []
    monkeypatch.setenv("TIERING_RESTUB_RETRY_S", "0")
    monkeypatch.setattr(ops, "_sleep", lambda s: seen.append(fill_lines(env)))
    damage_head(env)
    r = env.promote(WrongSize(env.data))
    assert not r.ok and r.state == "promoting"
    assert seen and seen[-1] and seen[-1][-1].startswith("failed "), seen
    assert not any(ln.startswith("failed ") for ln in fill_lines(env))


def test_the_final_stub_damaged_fail_writes_a_failed_line(env, monkeypatch):
    monkeypatch.setenv("TIERING_RESTUB_RETRY_S", "0")
    damage_head(env)
    for _ in range(ops.READ_ERROR_LIMIT):
        r = env.promote(WrongSize(env.data))
    assert r.state == "failed"
    assert any(ln.startswith("failed ") for ln in fill_lines(env))


# ---- a lost-row relink never outlives an unexpected error

def test_an_unexpected_error_in_a_lost_restore_drops_the_made_link(env, tmp_path):
    lose(env, tmp_path)

    class Odd(Remote):
        def size(self, remote):
            raise ValueError("reader bug")
    with pytest.raises(ValueError):
        ops.restore_from_path(env.db, ID, Importer(), Odd(env.data), apply=True,
                              keep_name=False, tierfs_mount=str(tmp_path / "mount"))
    assert not os.path.lexists(env.lib)
