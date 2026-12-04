"""The terminal marker: a `failed` line in a row's fill file. The runner writes it for a row
nothing will fetch (failed by hand, lost, unobtainable on every copy), so tierfs answers a
waiting player read with EIO at once, as for a missing local file, instead of after
TIERFS_WAIT_S; it takes the line out again when the row can be fetched. A row on its way (a
promote, a demote, a live switch) keeps its players waiting. Fakes for the runner (World from
test_runner), the real ops helpers on real files and flocks."""
import os
import types
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_runner as T  # noqa: E402
from tiering.offload import ops  # noqa: E402


@pytest.fixture(autouse=True)
def _forget_lazy_imports():
    """offload.switch_live (and so offload.ops) is imported by the switch test: leave the
    offload submodules this test imported un-imported when it ends, as test_runner needs."""
    import offload
    had = {k for k in sys.modules if k.startswith("offload.")}
    attrs = set(vars(offload))
    yield
    for k in [k for k in sys.modules if k.startswith("offload.") and k not in had]:
        sys.modules.pop(k, None)
    for name in set(vars(offload)) - attrs:
        delattr(offload, name)


def lock_db(tmp_path):
    """A SQLite handle whose file decides where ops keeps its lock files."""
    db = sqlite3.connect(str(tmp_path / "locks.db"), check_same_thread=False)
    db.row_factory = sqlite3.Row
    return db


def world(tmp_path, monkeypatch, **kw):
    w = T.World(tmp_path, monkeypatch, **kw)
    w.lockdb = lock_db(tmp_path)
    w.marks = []

    def fill_marker(db, id, terminal, offset=0, recheck=None):
        res = ops.sync_fill_failed(w.lockdb, w.cfg.manifests, id, terminal, offset, recheck)
        w.marks.append((id, terminal, res))
        return res
    w.runner.deps.fill_marker = fill_marker
    w.runner.deps.grab = lambda db, id: ops.grab_lock(w.lockdb, id)
    return w


def fpath(w, id):
    return os.path.join(w.cfg.manifests, f"{id}.fill")


def stub(w, id, state, fill=None, manifest=True):
    """A row with tierfs's files for it: the manifest, and the fill file when given."""
    w.row(id, None, str(w.tmp / "lib" / f"{id}.mkv"), state)
    if manifest:
        with open(os.path.join(w.cfg.manifests, f"{id}.json"), "w") as f:
            f.write("{}")
    if fill is not None:
        with open(fpath(w, id), "wb") as f:
            f.write(fill)


def fill(w, id):
    try:
        with open(fpath(w, id), "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def marked(w, id):
    return ops.fill_has_failed(fpath(w, id))


def want(w, id, off=4096):
    w.runner._want({"id": id, "ts": w.clock(), "ev": "want", "offset": off})
    w.runner.join()


# ---------------------------------------------------------------- the freeze


def test_a_want_on_a_failed_row_ends_the_wait_at_once(tmp_path, monkeypatch):
    """The freeze: a player reads past the local head of a row nothing will fetch. The want
    used to be dropped (a want only promotes an offloaded or promoting row) and tierfs waited
    TIERFS_WAIT_S; now the want writes the marker and tierfs answers within a poll."""
    w = world(tmp_path, monkeypatch)
    stub(w, "a", "failed", fill=b"0\n")
    want(w, "a", off=8192)
    assert w.ops("promote") == []
    assert fill(w, "a") == b"0\nfailed 8192\n"
    assert w.marks == [("a", True, "marked")]
    assert "a" not in w.runner.promote_running


def test_a_failed_row_with_no_fill_file_yet_gets_one(tmp_path, monkeypatch):
    """Failed before any promote ran: no fill file yet. tierfs reads the file once it
    appears, so the marker creates it."""
    w = world(tmp_path, monkeypatch)
    stub(w, "a", "failed")
    want(w, "a", off=0)
    assert fill(w, "a") == b"failed 0\n"


def test_a_row_failed_inside_the_want_spacing_is_marked_by_the_next_want(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    stub(w, "a", "offloaded", fill=b"0\n")
    w.promote_result["a"] = T.Res(False, "offloaded", reason="remote down")
    want(w, "a")
    assert w.ops("promote") == ["a"] and not marked(w, "a")
    w.state.rows["a"]["state"] = "failed"  # failed by hand while the player waits
    w.clock.t += 10
    want(w, "a")
    assert w.ops("promote") == ["a"], "inside the 60 s spacing no promote starts"
    assert marked(w, "a"), "but the row's marker is checked, and written"
    n = len(w.marks)
    w.clock.t += 1
    want(w, "a")
    w.clock.t += 5
    want(w, "a")
    assert len(w.marks) == n, "checked at most every few seconds, and not again once in step"


def test_a_want_on_a_fetchable_row_still_promotes_and_writes_no_marker(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    stub(w, "a", "offloaded", fill=b"0\n")
    want(w, "a")
    assert w.ops("promote") == ["a"]
    assert fill(w, "a") == b"0\n" and w.marks == []


# ---------------------------------------------------------------- each pass


def test_each_pass_marks_failed_rows_and_clears_rows_put_back(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    stub(w, "f", "failed", fill=b"0\n")
    stub(w, "o", "offloaded", fill=b"0\nfailed 0\n")  # a line a crash mid-promote left
    stub(w, "x", "failed", manifest=False)  # the orphan cleanup's: no manifest, left alone
    w.run()
    w.runner.join()
    assert fill(w, "f") == b"0\nfailed 0\n"
    assert fill(w, "o") == b"0\n"
    assert fill(w, "x") is None
    n = len(w.marks)
    w.run()
    w.runner.join()
    assert len(w.marks) == n, "nothing changed: one stat a row, no rewrite"
    ino = os.stat(fpath(w, "f")).st_ino
    # put back (`--mark-failed --undo`, a re-download): offloaded, L the tierfs symlink again
    w.row("f", None, str(w.tmp / "lib" / "f.mkv"), "offloaded")
    w.run()
    w.runner.join()
    assert fill(w, "f") == b"0\n"
    assert os.stat(fpath(w, "f")).st_ino != ino, "a new file, so tierfs reads it from the start"


def test_the_row_is_read_again_under_the_lock(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    stub(w, "a", "failed", fill=b"0\n")
    db = w.runner._open()
    row = w.state.get(db, "a")
    w.state.rows["a"]["state"] = "offloaded"  # put back after the pass read it
    assert w.runner._fill_marker(db, row) == ""
    assert not marked(w, "a")


# ---------------------------------------------------------------- on its way


def test_no_marker_while_the_row_is_on_its_way(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    stub(w, "a", "failed", fill=b"0\n")
    stub(w, "b", "failed", fill=b"0\n")
    db = w.runner._open()
    w.runner._hold("a")
    w.runner._hold("a")
    assert w.runner._fill_marker(db, w.state.get(db, "a")) == ""
    w.runner._mark_check("a")
    w.runner._release("a")
    assert not marked(w, "a"), "one switch still holds it"
    w.runner._release("a")
    assert marked(w, "a"), "the last release brings the marker in step"
    assert w.runner.grabbing == {}
    with w.runner.mu:
        w.runner.promote_running.add("b")
    assert w.runner._fill_marker(db, w.state.get(db, "b")) == ""
    assert not marked(w, "b")
    assert w.runner._fill_marker(db, w.state.get(db, "b"), mine=True) == "marked", \
        "the promote of the row itself may write it"


def test_a_lock_held_elsewhere_defers_the_marker_without_caching(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    stub(w, "a", "failed", fill=b"0\n")
    stub(w, "b", "failed", fill=b"0\n")
    db = w.runner._open()
    with ops.grab_lock(w.lockdb, "a"):  # a --switch-live in another process
        assert w.runner._fill_marker(db, w.state.get(db, "a")) == "grab"
        assert not marked(w, "a")
    assert w.runner._fill_marker(db, w.state.get(db, "a")) == "marked"
    with ops._id_lock(w.lockdb, "b") as held:  # a restore of the row
        assert held
        assert w.runner._fill_marker(db, w.state.get(db, "b")) == "busy"
        assert not marked(w, "b")
    assert w.runner._fill_marker(db, w.state.get(db, "b")) == "marked"


def test_a_live_switch_keeps_the_players_waiting_then_marks_what_it_left(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    stub(w, "a", "failed", fill=b"0\n")
    w.runner.deps.restore = lambda *a, **k: None
    w.runner.deps.switch_plex = lambda: object()
    from offload import switch_live as sl
    seen = {}

    def auto_switch(db, row, plex, *, apply, restore, search=False, **kw):
        seen["grabbing"] = w.runner.grabbing.get("a")
        seen["elsewhere"] = ops.grab_running(w.lockdb, "a")
        seen["marker"] = w.runner._fill_marker(db, w.state.get(db, "a"))
        seen["line"] = marked(w, "a")
        return {"outcome": None, "detail": "no session plays it"}
    monkeypatch.setattr(sl, "auto_switch", auto_switch)
    assert w.runner._auto_switch("a", "test") == "no_session"
    assert seen == {"grabbing": 1, "elsewhere": True, "marker": "", "line": False}
    assert marked(w, "a"), "nobody was moved: the players still on the stub stop waiting"
    assert w.runner.grabbing == {} and not ops.grab_running(w.lockdb, "a")


# ---------------------------------------------------------------- by hand


def _cli_row(tmp_path):
    from tiering.offload import state as st
    dbp = str(tmp_path / "t.db")
    db = st.open_db(dbp)
    st.upsert(db, {"id": "a", "lib_path": str(tmp_path / "a.mkv"), "state": "offloaded"})
    man = tmp_path / "man"
    man.mkdir()
    (man / "a.json").write_text("{}")
    (man / "a.fill").write_bytes(b"0\n")
    return st, db, dbp, man


def test_mark_failed_by_hand_writes_the_marker_and_undo_takes_it_out(tmp_path):
    from tiering.offload import runner as R
    st, db, dbp, man = _cli_row(tmp_path)
    env = {"TIERING_DB": dbp, "TIERING_APPLY": "1", "TIERFS_MANIFESTS": str(man)}
    assert R.mark_failed_main(["--mark-failed", "a"], env) == 0
    assert st.get(db, "a")["state"] == "failed"
    assert (man / "a.fill").read_bytes() == b"0\nfailed 0\n"
    assert R.mark_failed_main(["--mark-failed", "a", "--undo"], env) == 0
    assert st.get(db, "a")["state"] == "offloaded"
    assert (man / "a.fill").read_bytes() == b"0\n"


def test_mark_failed_dry_run_writes_nothing(tmp_path):
    from tiering.offload import runner as R
    st, db, dbp, man = _cli_row(tmp_path)
    env = {"TIERING_DB": dbp, "TIERFS_MANIFESTS": str(man)}
    assert R.mark_failed_main(["--mark-failed", "a"], env) == 0
    assert st.get(db, "a")["state"] == "offloaded"
    assert (man / "a.fill").read_bytes() == b"0\n"


# ---------------------------------------------------------------- ops


def test_fill_has_failed_needs_a_whole_line(tmp_path):
    p = str(tmp_path / "x.fill")
    assert not ops.fill_has_failed(p)
    with open(p, "wb") as f:
        f.write(b"0\nfailed 0")
    assert not ops.fill_has_failed(p), "tierfs skips a torn last line"
    with open(p, "wb") as f:
        f.write(b"0\nfailed 0\n")
    assert ops.fill_has_failed(p)


def test_sync_writes_and_clears_only_beside_a_manifest(tmp_path):
    db = lock_db(tmp_path)
    m = tmp_path / "m"
    m.mkdir()
    f = m / "a.fill"
    assert ops.sync_fill_failed(db, str(m), "a", True) == ""
    assert not f.exists(), "no manifest: nothing written"
    (m / "a.json").write_text("{}")
    assert ops.sync_fill_failed(db, str(m), "a", None) == ""
    assert ops.sync_fill_failed(db, str(m), "a", True, recheck=lambda: False) == ""
    assert not f.exists(), "the row moved on under the lock"
    assert ops.sync_fill_failed(db, str(m), "a", True, 4096) == "marked"
    assert f.read_bytes() == b"failed 4096\n"
    assert ops.sync_fill_failed(db, str(m), "a", True) == "", "already there"
    f.write_bytes(b"0\nfailed 4096\n8192\n")
    ino = f.stat().st_ino
    assert ops.sync_fill_failed(db, str(m), "a", False) == "cleared"
    assert f.read_bytes() == b"0\n8192\n" and f.stat().st_ino != ino
    assert ops.sync_fill_failed(db, str(m), "a", False) == ""


def test_grab_running_sees_any_holder(tmp_path):
    db = lock_db(tmp_path)
    assert not ops.grab_running(db, "a")
    with ops.grab_lock(db, "a"):
        with ops.grab_lock(db, "a"):  # shared: a switch and a substitute at once
            assert ops.grab_running(db, "a")
        assert ops.grab_running(db, "a")
    assert not ops.grab_running(db, "a")


def test_an_auto_restore_holds_the_grab_while_it_runs(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    stub(w, "a", "failed", fill=b"0\n")
    seen = {}

    def restore(db, row, apply, keep_name=True):
        seen["grabbing"] = w.runner.grabbing.get("a")
        seen["elsewhere"] = ops.grab_running(w.lockdb, "a")
        return types.SimpleNamespace(ok=True, reason="")
    w.runner.deps.restore = restore
    w.runner._restore_one("a", "test")
    assert seen == {"grabbing": 1, "elsewhere": True}
    assert w.runner.grabbing == {} and not ops.grab_running(w.lockdb, "a")
