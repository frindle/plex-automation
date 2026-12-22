"""After a live-stitched promote the file is a hybrid: the runner pass swaps a qualifying whole
release in once nobody plays it, keeps the stitched file when none qualifies (one alert), and
keeps the pending entry across restarts."""
import os
import sys
from types import SimpleNamespace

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
