"""After a live-stitched promote the file is a hybrid: the runner pass swaps a qualifying whole
release in once nobody plays it, keeps the stitched file when none qualifies (one alert), and
keeps the pending entry across restarts."""
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import test_substitute_real_path as RP  # noqa: E402
from test_substitute_runner import owner_id, runner_for  # noqa: E402
from test_substitute_round2 import local_world  # noqa: E402
from test_substitute_swap import OLD  # noqa: E402

WAS = "a" * 64


def pending(h):
    return h.run._kv_get(h.run._open(), "stitched_pending", {})


def queue(h, was=WAS):
    h.run._kv_set(h.run._open(), "stitched_pending", {OLD: {"was": was, "since": 1.0}})


def settle(h):
    h.run._stitched_pass(h.run._open(), h.run.clock())
    h.run.join()


def test_the_pass_replaces_only_when_plex_is_idle(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    queue(h)
    h.run._plex_idle = lambda row: False
    settle(h)
    assert h.calls == [] and OLD in pending(h)  # a viewer: no swap, no try used
    h.run._plex_idle = lambda row: True
    settle(h)
    assert h.calls == [OLD]


def test_exact_repairs_run_one_at_a_time(tmp_path, monkeypatch):
    h = runner_for(tmp_path, monkeypatch, local_world(tmp_path, monkeypatch))
    running, most = [], []

    def repair(id):
        running.append(id)
        most.append(len(running))
        time.sleep(0.05)
        running.remove(id)
        return True

    monkeypatch.setattr(h.run, "_repair_one", repair)
    ts = [threading.Thread(target=h.run._stitched_one, args=("r%d" % i,)) for i in range(3)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert most == [1, 1, 1]


def test_a_test_row_is_never_swapped(tmp_path, monkeypatch):
    # 12-19: the stitched follow-up swapped a real release into a test-held row
    w = local_world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    hold = tmp_path / "hold.json"
    hold.write_text('{"%s": true}' % OLD)
    monkeypatch.setenv("TIERING_TEST_HOLD_FILE", str(hold))
    queue(h)
    settle(h)
    assert h.calls == [] and owner_id(w) == OLD and OLD in pending(h)
    hold.write_text("{}")
    settle(h)
    assert owner_id(w) != OLD and pending(h) == {}


def test_a_row_whose_setup_kept_a_hold_copy_is_never_swapped(tmp_path, monkeypatch):
    # 12-22: f3e ended and removed its marks; the stitched follow-up then swapped a real release into its
    # test row, whose one mark left was the setup's hold-copy entry
    w = local_world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    keep = tmp_path / "hdr-hold.json"
    keep.write_text('{"%s": {"copy": "x"}}' % OLD)
    monkeypatch.setenv("TIERING_TEST_HOLDCOPY_FILE", str(keep))
    queue(h)
    settle(h)
    assert h.calls == [] and owner_id(w) == OLD and OLD in pending(h)


def test_a_successful_replace_drops_the_entry(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    queue(h)
    settle(h)
    assert owner_id(w) != OLD and pending(h) == {}


def test_nothing_qualifying_keeps_the_file_alerts_once_and_retries_after_the_cooldown(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch, planned=None, found=None)
    h = runner_for(tmp_path, monkeypatch, w)
    queue(h)
    settle(h)
    settle(h)  # inside the cooldown: not asked again
    assert h.calls == [OLD] and OLD in pending(h) and owner_id(w) == OLD
    w.t[0] += h.runner.REPLACE_COOLDOWN_S + 1
    settle(h)
    assert h.calls == [OLD, OLD]
    assert [a["kind"] for a in RP.alerts(h)].count("background_replace_failed") == 1


def test_the_pending_entry_survives_a_restart(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch, planned=None, found=None)
    h = runner_for(tmp_path, monkeypatch, w)
    queue(h)
    again = h.runner.Runner(h.runner.Config.from_env(h.env), h.deps)
    again.clock = lambda: w.t[0]
    assert OLD in again._kv_get(again._open(), "stitched_pending", {})


def test_a_row_whose_sha256_is_back_to_was_is_dropped(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    db = h.run._open()
    w.st.upsert(db, {"id": OLD, "sha256": WAS})
    queue(h)
    settle(h)
    assert pending(h) == {} and h.calls == []


def test_a_row_that_is_gone_is_dropped(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    h.run._kv_set(h.run._open(), "stitched_pending", {"no-such-row": {"was": WAS, "since": 1.0}})
    settle(h)
    assert pending(h) == {}


def _set_state(h, w, **fields):
    with w.db:
        for k, v in fields.items():
            w.db.execute(f"UPDATE files SET {k}=? WHERE id=?", (v, OLD))


def test_a_promoting_row_keeps_its_pending_entry(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    _set_state(h, w, state="promoting")
    queue(h)
    settle(h)
    assert OLD in pending(h) and h.calls == []


def test_a_promoting_row_still_at_was_keeps_its_pending_entry(tmp_path, monkeypatch):
    # the promote queued the follow-up and has not yet kept the stitched hash
    w = local_world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    _set_state(h, w, state="promoting", sha256=WAS)
    queue(h)
    settle(h)
    assert OLD in pending(h) and h.calls == []


def test_a_title_in_the_hot_set_is_not_replaced_yet(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    _set_state(h, w, rating_key="77")
    queue(h)
    h.run.desired_rks = {"77"}
    settle(h)
    assert h.calls == [] and OLD in pending(h)
    h.run.desired_rks = set()
    settle(h)
    assert h.calls == [OLD]


def test_the_substitute_is_given_a_plex_recheck(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    got = []

    def sub(db, row, apply, keep_name=True, plex_idle=None):
        got.append(plex_idle)
        return SimpleNamespace(ok=False, state=row["state"], step=0, reason="nothing")
    h.deps.substitute = sub
    h.run._replace_one(OLD, "stitched")
    assert len(got) == 1 and callable(got[0])
    h.run._plex_idle = lambda row: False
    assert got[0]() is False


def test_the_plex_list_names_the_mount_and_stitched_files_with_a_new_sps(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch, planned=None, found=None)
    (tmp_path / "shared").mkdir()
    fs = str(tmp_path / "shared" / "fs")
    h = runner_for(tmp_path, monkeypatch, w, TIERFS_MOUNT=fs)
    lst = tmp_path / "shared" / "plex-sps.list"
    db = h.run._open()
    settle(h)  # nothing pending: the mount alone
    assert lst.read_text().splitlines() == ["prefix " + fs + "/"]
    w.st.log_event(db, OLD, "stitched", {"report": [{"encoder": "hevc_nvenc", "sps_shared": False}]})
    queue(h)
    settle(h)  # nothing qualifies for a replace: the entry and the stitched file stay
    assert lst.read_text().splitlines() == ["prefix " + fs + "/", "path " + w.lib]
    w.st.log_event(db, OLD, "stitched", {"report": [{"encoder": "libx265", "sps_shared": True}]})
    settle(h)  # the latest stitch kept the original's SPS everywhere
    assert lst.read_text().splitlines() == ["prefix " + fs + "/"]


# ---- the exact original back before another release is looked for (runner._repair_one)

class FakeHook:
    def __init__(self):
        self.done = None

    def repaired(self, chunks, stats):
        self.done = (chunks, stats)


def repairable(tmp_path, monkeypatch, exact=b"the exact original!"):
    """A local stitched row (size and mtime as the row has them) and a repair that writes ``exact``."""
    w = local_world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    ls = os.lstat(w.lib)
    with w.db:
        w.db.execute("UPDATE files SET size=?, mtime_ns=?, sha256='b', nzb_path='n.nzb' WHERE id=?",
                     (ls.st_size, ls.st_mtime_ns, OLD))
    h.hook, h.args = FakeHook(), []

    def repair_exact(db, row, lib, tmp, want, ranges=()):
        h.args.append((lib, want))
        with open(tmp, "wb") as f:
            f.write(exact)
        return h.hook, {"lost": 1, "bytes": 4096, "chunks": 1}
    h.deps.repair_exact = repair_exact
    queue(h)
    return w, h


def test_the_pass_repairs_a_stitched_row_before_it_looks_for_another_release(tmp_path, monkeypatch):
    w, h = repairable(tmp_path, monkeypatch)
    old = open(w.lib, "rb").read()
    settle(h)
    assert h.calls == [] and pending(h) == {}  # no release swap, the entry is gone
    assert open(w.lib, "rb").read() == b"the exact original!" and h.args == [(w.lib, WAS)]
    assert open(w.held, "rb").read() == old  # the stitched file is kept
    row = w.st.get(w.db, OLD)
    assert row["sha256"] == WAS and row["state"] == "whole"
    assert h.hook.done == (1, {"lost": 1, "bytes": 4096, "chunks": 1})
    assert "stitched_repaired" in [e["kind"] for e in w.st.events(w.db, OLD)]
    assert not os.path.exists(w.lib + h.runner.ops.TMP_SUFFIX + "-par2")


@pytest.mark.parametrize("patched, want", [
    ({"patched": []}, [(5, 7), (9, 11)]),
    ({"patched": [[1, 2], [10, 1 << 16]]}, [(1, 2), (5, 7), (9, 18)]),  # joined, and never past the file's end
    ({}, [(0, 18)]),  # an event from before the patches were kept: read wide, the sha256 decides
])
def test_the_newest_stitch_says_which_stretches_the_upload_reads_again(tmp_path, monkeypatch, patched, want):
    w, h = repairable(tmp_path, monkeypatch)
    assert os.path.getsize(w.lib) == 18
    got = []
    exact = h.deps.repair_exact
    h.deps.repair_exact = lambda db, row, lib, tmp, want, ranges=(): got.append(ranges) or exact(db, row, lib, tmp, want)
    w.st.log_event(w.db, OLD, "stitched", {"ranges": [[1, 2]], "was": WAS})
    w.st.log_event(w.db, OLD, "stitched", {"ranges": [[5, 7], [9, 11]], "was": WAS, **patched})
    assert h.run._repair_one(OLD) is True and got == [want]


def test_a_stitch_the_row_did_not_come_from_names_no_stretch(tmp_path, monkeypatch):
    w, h = repairable(tmp_path, monkeypatch)
    got = []
    exact = h.deps.repair_exact
    h.deps.repair_exact = lambda db, row, lib, tmp, want, ranges=(): got.append(ranges) or exact(db, row, lib, tmp, want)
    w.st.log_event(w.db, OLD, "stitched", {"ranges": [[5, 9]], "was": "c" * 64})
    assert h.run._repair_one(OLD) is True and got == [[]]


def test_a_viewer_or_an_open_reader_stops_the_repair_and_nothing_is_built(tmp_path, monkeypatch):
    w, h = repairable(tmp_path, monkeypatch)
    h.run._plex_idle = lambda row: False
    assert h.run._repair_one(OLD) is False and h.args == []
    h.run._plex_idle = lambda row: True
    h.deps.open_holders = lambda path: [123]
    assert h.run._repair_one(OLD) is False and h.args == []
    assert open(w.lib, "rb").read() == b"the local original"


def test_a_file_that_is_not_the_one_the_row_describes_is_left_alone(tmp_path, monkeypatch):
    w, h = repairable(tmp_path, monkeypatch)
    with w.db:
        w.db.execute("UPDATE files SET size=size+1 WHERE id=?", (OLD,))
    assert h.run._repair_one(OLD) is False and h.args == []


def test_a_file_in_use_by_the_time_it_is_built_is_not_swapped(tmp_path, monkeypatch):
    w, h = repairable(tmp_path, monkeypatch)
    calls = []
    h.run._plex_idle = lambda row: calls.append(1) or len(calls) == 1  # idle at the start, a viewer at the swap
    assert h.run._repair_one(OLD) is False
    assert open(w.lib, "rb").read() == b"the local original" and not os.path.lexists(w.held)
    assert not os.path.exists(w.lib + h.runner.ops.TMP_SUFFIX + "-par2")


def test_the_repaired_file_has_the_old_files_mode(tmp_path, monkeypatch):
    w, h = repairable(tmp_path, monkeypatch)
    os.chmod(w.lib, 0o640)  # the builder's file is made with the process's umask (0o644)
    settle(h)
    assert open(w.lib, "rb").read() == b"the exact original!" and os.stat(w.lib).st_mode & 0o777 == 0o640


def test_a_repair_that_fails_leaves_the_file_and_the_release_swap_goes_on(tmp_path, monkeypatch):
    from tiering.offload.repair import RepairFailed
    w, h = repairable(tmp_path, monkeypatch)

    def refuse(db, row, lib, tmp, want, ranges=()):
        raise RepairFailed("too_many_lost", lost=9, capacity=5)
    h.deps.repair_exact = refuse
    settle(h)
    assert h.calls == [OLD] and not os.path.exists(w.lib + h.runner.ops.TMP_SUFFIX + "-par2")


def test_a_file_with_another_mtime_or_a_second_link_is_left_alone(tmp_path, monkeypatch):
    w, h = repairable(tmp_path, monkeypatch)
    os.link(w.lib, str(tmp_path / "other-link"))
    assert h.run._repair_one(OLD) is False and h.args == []
    os.unlink(tmp_path / "other-link")
    os.utime(w.lib, ns=(1, 1))  # the row has the mtime the file had
    assert h.run._repair_one(OLD) is False and h.args == []
    assert open(w.lib, "rb").read() == b"the local original"


def test_a_half_built_file_a_crash_left_is_swept(tmp_path, monkeypatch):
    from tiering.offload.repair import RepairFailed
    w, h = repairable(tmp_path, monkeypatch)
    left = w.lib + h.runner.ops.TMP_SUFFIX + "-par2"
    with open(left, "wb") as f:
        f.write(b"half")

    def refuse(db, row, lib, tmp, want, ranges=()):
        raise RepairFailed("too_many_lost", lost=9, capacity=5)
    h.deps.repair_exact = refuse
    assert h.run._repair_one(OLD) is False and not os.path.lexists(left)


def test_a_crash_after_the_exchange_is_finished_by_the_next_try(tmp_path, monkeypatch):
    w, h = repairable(tmp_path, monkeypatch)
    ls = os.lstat(w.lib)
    with open(w.lib, "wb") as f:  # the original is in the library, the row still says the stitched sha256
        f.write(b"the exact original!")
    os.utime(w.lib, ns=(ls.st_atime_ns, ls.st_mtime_ns))
    with w.db:
        w.db.execute("UPDATE files SET size=? WHERE id=?", (len(b"the exact original!"), OLD))
    settle(h)
    assert h.calls == [] and pending(h) == {}
    assert open(w.lib, "rb").read() == b"the exact original!" and w.st.get(w.db, OLD)["sha256"] == WAS


def test_a_stop_right_after_the_swap_leaves_a_hold_the_prune_knows_of(tmp_path, monkeypatch):
    # the stitched file is out of the library and the row's sha256 was not written (here the directory
    # sync fails; a kill does the same): the hold must be on record, or nothing ever removes that
    # full-size file and its name refuses every later repair and release swap
    w, h = repairable(tmp_path, monkeypatch)
    old = open(w.lib, "rb").read()

    def boom(path):
        raise OSError(5, "Input/output error")
    monkeypatch.setattr(h.runner.ops, "_fsync_dir", boom)
    assert h.run._repair_one(OLD) is False
    assert open(w.lib, "rb").read() == b"the exact original!" and open(w.held, "rb").read() == old
    rec = h.run._kv_get(h.run._open(), "repair_held", {})[OLD]
    assert rec["held"] == w.held and rec["ino"] == os.lstat(w.held).st_ino


def test_a_repair_whose_swap_did_not_happen_keeps_no_hold_record(tmp_path, monkeypatch):
    w, h = repairable(tmp_path, monkeypatch)
    old = open(w.lib, "rb").read()

    def boom(a, b):
        raise OSError(5, "Input/output error")
    monkeypatch.setattr(h.runner.ops, "_exchange", boom)
    assert h.run._repair_one(OLD) is False
    assert open(w.lib, "rb").read() == old and not os.path.lexists(w.held)
    assert OLD not in h.run._kv_get(h.run._open(), "repair_held", {})


def test_a_follow_up_that_cannot_start_is_tried_again(tmp_path, monkeypatch):
    # an id left in `stitching` with no thread for it would never get its follow-up
    w = local_world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    queue(h)

    def spawn(fn):
        raise RuntimeError("can't start new thread")
    h.run._spawn = spawn
    try:
        h.run._stitched_pass(h.run._open(), h.run.clock())
    except RuntimeError:
        pass
    assert OLD not in h.run.stitching
    del h.run._spawn  # threads start again: the next pass takes the id
    settle(h)
    assert h.calls == [OLD]
