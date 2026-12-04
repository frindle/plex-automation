"""What counts as a play of a local file. Backup, hash, scrub and integrity tools read every
file each night; their reads show only in the access time and must not restart the idle
clock (TIERING_ATIME_COUNTS=plex, the default). Real files on a file system that updates
access times, real reads by other processes; no mocked clocks on the file side."""
import multiprocessing
import os
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from offload import paths, runner, state  # noqa: E402
from offload.hotset import DAY  # noqa: E402
from test_runner import NIGHT, World  # noqa: E402

EVE = NIGHT - 8 * 3600
OLD = EVE - 40 * DAY  # the file landed long ago: Plex's own analysis is done


@pytest.fixture(autouse=True)
def _default_rule(monkeypatch):
    monkeypatch.delenv("TIERING_ATIME_COUNTS", raising=False)


def _atime_moves(tmp_path) -> bool:
    p = tmp_path / "probe"
    p.write_bytes(b"x" * 100)
    os.utime(p, (OLD, OLD))
    with open(p, "rb") as f:
        f.read()
    return os.stat(p).st_atime > OLD + 10


@pytest.fixture
def real_atime(tmp_path):
    if not _atime_moves(tmp_path):
        pytest.skip("this file system does not update access times")


def _file(w, rk=1, rid="m"):
    path = w.movie(rk)
    w.row(rid, rk, path, "whole")
    with open(path, "wb") as f:
        f.write(os.urandom(4096))
    os.utime(path, (OLD, OLD))
    return path


def _py_read(path):
    with open(path, "rb") as f:
        while f.read(1 << 16):
            pass


READERS = {
    "cat": lambda p, tmp: subprocess.run(["cat", p], stdout=subprocess.DEVNULL, check=True),
    "sha256sum": lambda p, tmp: subprocess.run(["sha256sum", p], stdout=subprocess.DEVNULL, check=True),
    "tar": lambda p, tmp: subprocess.run(["tar", "-cf", str(tmp / "b.tar"), "-C", os.path.dirname(p),
                                          os.path.basename(p)], check=True),
}


def _first_look(w, path):
    w.clock.t = EVE
    w.run()  # the first sight only notes the access time
    assert w.ops("demote") == []


@pytest.mark.parametrize("tool", sorted(READERS))
def test_a_read_by_a_tool_that_is_no_player_is_not_a_play(tmp_path, monkeypatch, real_atime, tool):
    w = World(tmp_path, monkeypatch, clock_t=EVE)
    path = _file(w)
    _first_look(w, path)
    READERS[tool](path, tmp_path)
    assert os.stat(path).st_atime > OLD + 10, "the read really moved the access time"
    w.clock.t = NIGHT
    w.run()
    assert w.ops("demote") == ["m"], "a backup-style read must not keep the file whole"
    assert "1" not in w.state.plays_seen


def test_plex_cannot_be_asked_the_read_is_judged_on_the_next_answer(tmp_path, monkeypatch, real_atime):
    """One failed Plex read must not turn a backup read into a stored play: the file stays
    local this pass, and the next pass with an answer judges the read."""
    w = World(tmp_path, monkeypatch, clock_t=EVE)
    path = _file(w)
    _first_look(w, path)
    _py_read(path)
    w.fail.add("play_history")
    w.clock.t = NIGHT
    w.run()
    assert w.ops("demote") == []
    assert "1" not in w.state.plays_seen
    w.fail.discard("play_history")
    w.clock.t = NIGHT + 1 * DAY
    w.run()
    assert w.ops("demote") == ["m"]
    assert "1" not in w.state.plays_seen


def test_a_misspelt_switch_keeps_files_local_and_logs_once(tmp_path, monkeypatch, real_atime, caplog):
    monkeypatch.setenv("TIERING_ATIME_COUNTS", "alwyas")
    w = World(tmp_path, monkeypatch, clock_t=EVE)
    path = _file(w)
    _first_look(w, path)
    _py_read(path)
    w.clock.t = NIGHT
    with caplog.at_level("ERROR"):
        w.run()
    assert w.ops("demote") == []
    assert "1" in w.state.plays_seen
    assert sum("TIERING_ATIME_COUNTS" in r.getMessage() for r in caplog.records) == 1


def test_with_always_a_read_from_outside_plex_protects_the_file(tmp_path, monkeypatch, real_atime):
    monkeypatch.setenv("TIERING_ATIME_COUNTS", "always")
    w = World(tmp_path, monkeypatch, clock_t=EVE)
    path = _file(w)
    _first_look(w, path)
    _py_read(path)
    w.clock.t = NIGHT
    w.run()
    assert w.ops("demote") == []
    assert "1" in w.state.plays_seen


def test_a_real_play_in_plex_history_still_protects_the_file(tmp_path, monkeypatch, real_atime):
    w = World(tmp_path, monkeypatch, clock_t=EVE)
    path = _file(w)
    w.plays = [{"ratingKey": "1", "viewedAt": NIGHT - 2 * DAY, "accountID": 7}]
    _first_look(w, path)
    _py_read(path)
    w.clock.t = NIGHT
    w.run()
    assert w.ops("demote") == []


def test_an_import_inside_the_grace_is_not_a_play_even_with_always(tmp_path, monkeypatch, real_atime):
    monkeypatch.setenv("TIERING_ATIME_COUNTS", "always")
    w = World(tmp_path, monkeypatch, clock_t=EVE, hot=runner.hotset.Cfg(new_days=0))
    path = _file(w)
    t = time.time() - 3600  # landed an hour ago (reads carry the real time)
    os.utime(path, (t, t))
    _first_look(w, path)
    _py_read(path)  # Plex's own analysis
    w.clock.t = NIGHT
    w.run()
    assert w.ops("demote") == ["m"]


def test_a_nightly_backup_for_30_days_leaves_idle_files_eligible(tmp_path, monkeypatch, real_atime):
    w = World(tmp_path, monkeypatch, clock_t=EVE)
    paths_ = [_file(w, rk, f"m{rk}") for rk in (1, 2, 3)]
    _first_look(w, paths_[0])
    for day in range(30):
        w.calls.clear()
        w.clock.t = EVE + day * DAY
        w.run()  # the evening check notes the file
        for p in paths_:
            _py_read(p)  # the backup
        w.clock.t = NIGHT + day * DAY
        w.run()
        assert sorted(w.ops("demote")) == ["m1", "m2", "m3"], f"day {day}"
        for r in w.state.rows.values():
            r["state"] = "whole"  # put them back whole for the next night
    assert w.state.plays_seen == {}


def test_our_readers_leave_the_access_time_alone(tmp_path, real_atime):
    p = tmp_path / "f"
    p.write_bytes(b"y" * 5000)
    os.utime(p, (OLD, OLD))
    with paths.fopen_noatime(str(p)) as f:
        assert f.read() == b"y" * 5000
    fd = paths.open_noatime(str(p))
    try:
        assert os.pread(fd, 10, 0) == b"y" * 10
    finally:
        os.close(fd)
    if hasattr(os, "O_NOATIME"):
        assert os.stat(p).st_atime == OLD
    with open(p, "rb") as f:  # a plain read does move it: the helper makes the difference
        f.read()
    assert os.stat(p).st_atime > OLD + 10


def test_noatime_falls_back_when_the_process_does_not_own_the_file(tmp_path, monkeypatch):
    p = tmp_path / "f"
    p.write_bytes(b"z")
    real = os.open
    seen = []

    def deny(path, flags, *a):
        seen.append(flags)
        if getattr(os, "O_NOATIME", 0) and flags & os.O_NOATIME:
            raise PermissionError(1, "not owner")
        return real(path, flags, *a)

    monkeypatch.setattr(os, "O_NOATIME", getattr(os, "O_NOATIME", 0o1000000), raising=False)
    monkeypatch.setattr(os, "open", deny)
    with paths.fopen_noatime(str(p)) as f:
        assert f.read() == b"z"
    assert len(seen) == 2


# ---- local_atimes: two processes on one database

def _writer(db_path, tag, n, ready):
    ready.wait()
    db = state.open_db(db_path)
    ns = type("R", (), {})()
    ns.cfg = type("C", (), {"apply": True})()
    ns.state = state
    ns._kv_set = lambda *a: None
    ns._atimes_load = lambda d: state.kv_get(d, "local_atimes", {})
    for i in range(n):
        runner.Runner._atimes_update(ns, db, (), {f"{tag}{i}": float(i + 1)})
        time.sleep(0)


def test_two_processes_noting_access_times_lose_no_update(tmp_path):
    p = str(tmp_path / "s.db")
    state.open_db(p).close()
    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    procs = [ctx.Process(target=_writer, args=(p, t, 150, ready)) for t in "ab"]
    for pr in procs:
        pr.start()
    ready.set()
    for pr in procs:
        pr.join(60)
        assert pr.exitcode == 0
    got = state.kv_get(state.open_db(p), "local_atimes", {})
    assert len(got) == 300, f"{300 - len(got)} noted times lost"


def test_the_deploy_passes_the_switch_to_the_runner():
    root = os.path.join(os.path.dirname(__file__), "..", "..", "..")
    with open(os.path.join(root, "docker-compose.tiering.yml")) as f:
        assert "TIERING_ATIME_COUNTS: " in f.read()
    with open(os.path.join(root, ".env.example")) as f:
        assert "TIERING_ATIME_COUNTS" in f.read()
