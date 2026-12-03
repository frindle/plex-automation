"""U15 and U16: the runner's writes to the kv keys it shares between threads (and, at a restart or a second
process, between processes) lose no update. Each test has a control that does the old read-change-write and
loses an update on the same harness, so a passing test means the harness could see a loss."""
import os
import subprocess
import sys
import threading

import pytest

from tiering.offload import runner
from tiering.offload import state as st

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kv_writers import KEYS, clear_one, names, old_write_one, write_one  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
N = 40


def make_runner(path):
    cfg = runner.Config(db=str(path), apply=True, tierfs_mount="/tfs", manifests="/tmp", stub_roots="/tmp",
                        alerts="/tmp/kv-alerts.jsonl", window=runner.parse_window("02:00-06:00"))
    return runner.Runner(cfg, runner.Deps(st, None, None, None, None))


def read(path, key):
    db = st.open_db(path)
    try:
        return st.kv_get(db, key, None)
    finally:
        db.close()


def run_threads(fns):
    errs = []

    def wrap(f):
        def go():
            try:
                f()
            except BaseException as e:  # noqa: BLE001
                errs.append(e)
        return go
    ts = [threading.Thread(target=wrap(f)) for f in fns]
    for t in ts:
        t.start()
    for t in ts:
        t.join(120)
    assert not errs, errs


@pytest.mark.parametrize("key", KEYS)
def test_the_old_pattern_loses_an_update_between_two_threads(tmp_path, key):
    """Control: two threads read, then write back what they read plus their own entry."""
    path = tmp_path / "s.db"
    st.open_db(path).close()
    gate = threading.Barrier(2, timeout=10)

    def old(name):
        db = st.open_db(path)
        cur = st.kv_get(db, key, [] if key == "flagged" else {})
        gate.wait()  # both have read the same value
        st.kv_set(db, key, sorted(set(cur) | {name}) if key == "flagged" else {**cur, name: 1.0})
        db.close()
    run_threads([lambda: old("a"), lambda: old("b")])
    assert len(names(read(path, key))) == 1  # one of the two entries is gone


@pytest.mark.parametrize("key", KEYS)
def test_two_threads_lose_no_update(tmp_path, key):
    path = tmp_path / "s.db"
    rn = make_runner(path)

    def writer(tag):
        def go():
            db = st.open_db(path)
            for i in range(N):
                write_one(rn, db, key, f"{tag}-{i}")
            db.close()
        return go
    run_threads([writer("a"), writer("b"), writer("c")])
    want = {f"{t}-{i}" for t in "abc" for i in range(N)}
    assert names(read(path, key)) == want
    if key == "flagged":
        assert rn.flagged == want  # the in-memory set agrees with the stored list


@pytest.mark.parametrize("key", KEYS)
def test_two_processes_lose_no_update(tmp_path, key):
    path = tmp_path / "s.db"
    st.open_db(path).close()
    env = {**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(os.path.dirname(HERE)))}
    ps = [subprocess.Popen([sys.executable, os.path.join(HERE, "kv_child.py"), str(path), key, tag, str(N)],
                           env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) for tag in "ab"]
    for p in ps:
        out = p.communicate(timeout=120)[0].decode(errors="replace")
        assert p.returncode == 0, out[-2000:]
    assert names(read(path, key)) == {f"{t}-{i}" for t in "ab" for i in range(N)}


@pytest.mark.parametrize("key", KEYS)
def test_the_old_pattern_loses_updates_between_two_processes(tmp_path, key):
    """Control for the two-process test: the same shape of run with the old read-change-write."""
    path = tmp_path / "s.db"
    st.open_db(path).close()
    code = ("import sys; sys.path.insert(0, %r); sys.path.insert(0, %r)\n"
            "from tiering.offload import state as st\nfrom kv_writers import old_write_one\n"
            "db = st.open_db(sys.argv[1])\n"
            "for i in range(%d): old_write_one(st, db, sys.argv[2], sys.argv[3] + '-' + str(i), 0.002)\n"
            % (os.path.dirname(os.path.dirname(os.path.dirname(HERE))), HERE, N))
    ps = [subprocess.Popen([sys.executable, "-c", code, str(path), key, tag], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT) for tag in "ab"]
    for p in ps:
        assert p.communicate(timeout=120)[0] is not None and p.returncode == 0
    assert len(names(read(path, key))) < 2 * N


@pytest.mark.parametrize("key", KEYS)
def test_a_clear_and_an_add_on_two_threads_keep_both(tmp_path, key):
    path = tmp_path / "s.db"
    rn = make_runner(path)
    db0 = st.open_db(path)
    for i in range(N):
        write_one(rn, db0, key, f"old-{i}")
    rn._gone_cache = None

    def adder():
        db = st.open_db(path)
        for i in range(N):
            write_one(rn, db, key, f"new-{i}")
        db.close()

    def clearer():
        db = st.open_db(path)
        for i in range(N):
            if key == "l_gone_since":
                rn._gone_cache = {f"old-{i}": 1.0}
            clear_one(rn, db, key, f"old-{i}")
        db.close()
    run_threads([adder, clearer])
    assert names(read(path, key)) == {f"new-{i}" for i in range(N)}


def test_a_weekly_flag_event_stores_its_flags_before_the_cursor_moves(tmp_path):
    """_ops_events: a crash between the two writes must not lose a flag the cursor already passed."""
    import inspect
    src = inspect.getsource(runner.Runner._ops_events)
    assert src.index("_flag_add") < src.index("weekly_flag_cursor")


def test_the_redownloader_is_built_once_when_two_threads_ask(tmp_path):
    """U16: PR 192's lazy build has a lock; two threads asking at once build one orchestrator."""
    built, gate = [], threading.Event()

    class Arrs:
        pass

    def arrs():
        built.append(1)
        gate.wait(0.3)  # the first build is slow, so the second thread arrives during it
        return Arrs()
    rn = make_runner(tmp_path / "s.db")
    rn.deps = runner.Deps(st, None, None, None, None, arrs=arrs)
    out = []
    run_threads([lambda: out.append(rn.redownloader()) for _ in range(4)])
    assert len(built) == 1
    assert len({id(x) for x in out}) == 1 and out[0] is not None


def test_the_redownloader_test_sees_a_missing_lock(tmp_path):
    """Control: with the lock replaced by one that never blocks, the same test builds more than once."""
    built, gate = [], threading.Event()

    class NoLock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def arrs():
        built.append(1)
        gate.wait(0.3)
        return object()
    rn = make_runner(tmp_path / "s.db")
    rn._redl_mu = NoLock()
    rn.deps = runner.Deps(st, None, None, None, None, arrs=arrs)
    run_threads([lambda: rn.redownloader() for _ in range(4)])
    assert len(built) > 1
