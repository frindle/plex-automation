"""After a live-stitched promote the file is a hybrid: the runner pass swaps a qualifying whole
release in once nobody plays it, keeps the stitched file when none qualifies (one alert), and
keeps the pending entry across restarts."""
import os
import sys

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
