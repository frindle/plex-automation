"""A whole-file swap and a failed marker never end a reader who still has the old stub open
(a download or a copy through the mount), except one that only a replacement can help."""
import dataclasses
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import test_substitute as TS  # noqa: E402
from test_fill_marker import _forget_lazy_imports, fill, stub, world  # noqa: E402,F401
from test_substitute_runner import owner_id, runner_for  # noqa: E402
from test_substitute_swap import OLD  # noqa: E402

from tiering.offload import ops  # noqa: E402


def _open(h, holders):
    h.run.deps = dataclasses.replace(h.run.deps, open_holders=lambda p: holders)


def test_a_swap_waits_while_a_download_has_the_stub_open(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    _open(h, [4242])
    assert h.run._replace_one(OLD, "remote permanently short") is False
    assert h.calls == [] and owner_id(w) == OLD  # nothing was asked, nothing swapped
    _open(h, [])
    assert h.run._replace_one(OLD, "remote permanently short") is True  # the deferral used no try
    assert owner_id(w) != OLD


def test_a_failed_row_is_swapped_even_with_a_reader_stuck_on_it(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    w.st.update_if(w.db, OLD, "offloaded", state="failed")
    _open(h, [4242])
    assert h.run._replace_one(OLD, "remote permanently short") is True


def test_a_failed_marker_is_not_written_under_a_reader_of_a_row_restored_from_another_release(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    stub(w, "a", "failed")
    w.state.rows["a"].update(restore_note=ops.RESTORED_NOTE, stub_path=str(tmp_path / "a.mkv"))
    w.runner.deps = dataclasses.replace(w.runner.deps, open_holders=lambda p: [4242])
    db = w.runner._open()
    assert w.runner._fill_marker(db, w.state.get(db, "a")) == ""
    assert fill(w, "a") is None
    w.runner.deps = dataclasses.replace(w.runner.deps, open_holders=lambda p: [])
    assert w.runner._fill_marker(db, w.state.get(db, "a")) == "marked"
