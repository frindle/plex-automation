"""An offload that has not punched yet (the stub is whole), and the re-read of a bad chunk."""
import pytest

from tiering.offload import ops
from tiering.offload import state as st
from tiering.offload.tests.test_ops import ID, MIB, Crash, Env, FakeReader, assert_whole
from tiering.offload.tests.test_ops import _punch_supported

pytestmark = pytest.mark.skipif(not _punch_supported(), reason="no PUNCH_HOLE")


def test_promote_before_the_punch_swaps_the_whole_stub_in_without_fetching(tmp_path):
    env = Env(tmp_path)
    try:
        with pytest.raises(Crash):
            env.offload(after_step=env.hook(4))  # L is the tierfs symlink, the stub is whole
        row = st.get(env.db, ID)
        assert row["state"] == "offloading" and row["step"] < ops.OFFLOAD_PUNCH_STEP
        reader = FakeReader(env.data, fail_times=999)  # any fetch would fail
        res = env.promote(reader)
        assert res.ok and reader.calls == []
        assert_whole(env)
    finally:
        env.db.close()


def test_promote_of_a_punched_stub_recorded_before_the_punch_still_fills(tmp_path):
    env = Env(tmp_path)
    try:
        with pytest.raises(Crash):
            env.offload(after_step=env.hook(6))
        st.set_state(env.db, ID, "offloading", step=5)  # the punch happened, its record did not
        reader = FakeReader(env.data)
        res = env.promote(reader)
        assert res.ok and reader.calls
        assert_whole(env)
    finally:
        env.db.close()


@pytest.fixture
def offloaded(tmp_path):
    env = Env(tmp_path)
    assert env.offload().state == "offloaded"
    yield env
    env.db.close()


def test_recheck_passes_when_a_later_read_is_right(offloaded, monkeypatch):
    env = offloaded
    slept = []
    monkeypatch.setattr(ops, "_sleep", slept.append)
    reader = FakeReader(env.data, fail_times=1)  # the first read fails, the next serves good bytes
    row = st.get(env.db, ID)
    assert ops.recheck_chunk(row, reader, 12 * MIB, str(env.root / "manifests"),
                             pauses=(0.0, 1.0))
    assert len(reader.calls) == 2 and slept == [1.0]


def test_recheck_fails_when_every_read_is_bad(offloaded, monkeypatch):
    env = offloaded
    monkeypatch.setattr(ops, "_sleep", lambda s: None)
    row = st.get(env.db, ID)
    mdir = str(env.root / "manifests")
    bad = FakeReader(env.data, corrupt_at=12 * MIB + 5)
    assert not ops.recheck_chunk(row, bad, 12 * MIB, mdir, pauses=(0.0, 1.0))
    down = FakeReader(env.data, fail_times=99)
    assert not ops.recheck_chunk(row, down, 12 * MIB, mdir, pauses=(0.0, 1.0))
    # an offset in the head is no chunk of the middle: it cannot be told, so False
    assert not ops.recheck_chunk(row, FakeReader(env.data), 0, mdir)


def test_recheck_verdict_tells_wrong_bytes_from_an_unreadable_copy(offloaded, monkeypatch):
    env = offloaded
    monkeypatch.setattr(ops, "_sleep", lambda s: None)
    row = st.get(env.db, ID)
    mdir = str(env.root / "manifests")
    v = ops.recheck_chunk_verdict
    assert v(row, FakeReader(env.data), 12 * MIB, mdir) == "right"
    assert v(row, FakeReader(env.data, corrupt_at=12 * MIB + 5), 12 * MIB, mdir, pauses=(0.0, 1.0)) == "wrong"
    # every read raised: nothing is known about the bytes
    assert v(row, FakeReader(env.data, fail_times=99), 12 * MIB, mdir, pauses=(0.0, 1.0)) == "unknown"
    assert v(row, FakeReader(env.data), 0, mdir) == "unknown"  # an offset in the head: no chunk
    assert v(row, FakeReader(env.data), 12 * MIB, str(env.root / "nowhere")) == "unknown"  # no manifest


def test_mismatch_pause_stops_on_abort_and_after_the_copy_deadline(monkeypatch):
    import threading

    class R:
        def __init__(self):
            self.n = 0

        def read_range(self, path, off, n):
            self.n += 1
            return b"x" * n
    slept = []
    monkeypatch.setattr(ops, "_sleep", slept.append)
    # a cancelled promote does not sit out the pause
    ab = threading.Event()
    ab.set()
    with pytest.raises(ops._Aborted):
        ops._fetch_from(R(), "/r", 0, 4, b"\0" * 32, 5.0, abort=ab)
    ab2 = threading.Event()
    waited = []
    ab2.wait = lambda t=None: (waited.append(t), True)[1]  # the pause is the abort's wait: set during it
    r = R()
    with pytest.raises(ops._Aborted):
        ops._fetch_from(r, "/r", 0, 4, b"\0" * 32, 50.0, abort=ab2, mismatch_pauses=(2.0, 10.0, 30.0))
    assert waited == [2.0] and slept == [] and r.n == 1
    # the copy's own time is used up: no more re-reads
    clock = iter([100.0, 200.0, 300.0, 400.0])
    monkeypatch.setattr(ops, "_mono", lambda: next(clock))
    r = R()
    with pytest.raises(ops.ChunkMismatch):
        ops._fetch_from(r, "/r", 0, 4, b"\0" * 32, 30.0, mismatch_pauses=(2.0, 10.0, 30.0))
    assert r.n == 1 and slept == []


def test_a_mismatch_pause_never_runs_past_the_copys_time_budget(monkeypatch):
    import threading
    class R:
        def read_range(self, p, off, n):
            return b"x" * n
    now = [100.0]
    monkeypatch.setattr(ops, "_mono", lambda: now[0])
    ab = threading.Event()
    waited = []

    def wait(t=None):
        waited.append(t)
        now[0] += t
        return False
    ab.wait = wait
    with pytest.raises(ops.ChunkMismatch):
        ops._fetch_from(R(), "/r", 0, 4, b"\0" * 32, 5.0, abort=ab, mismatch_pauses=(2.0, 10.0, 30.0))
    assert waited and all(w <= 5.0 for w in waited) and sum(waited) <= 5.0, waited


def test_a_neighbour_of_a_stretch_being_rebuilt_gets_one_re_read(monkeypatch):
    # the gone run goes on: each neighbour sitting out the whole ladder kept the rebuild waiting
    class R:
        def __init__(self):
            self.n = 0

        def read_range(self, p, off, n):
            self.n += 1
            return b"x" * n
    slept = []
    monkeypatch.setattr(ops, "_sleep", slept.append)
    monkeypatch.setattr(ops, "MISMATCH_PAUSES", (2.0, 10.0, 30.0))
    monkeypatch.setattr(ops, "QUICK_PAUSES", (2.0,))
    r = R()
    with pytest.raises(ops.ChunkMismatch):
        ops._fetch_from(r, "/r", 0, 4, b"\0" * 32, 600.0, quick=lambda: True)
    assert r.n == 2 and slept == [2.0]
    r, slept[:] = R(), []
    with pytest.raises(ops.ChunkMismatch):
        ops._fetch_from(r, "/r", 0, 4, b"\0" * 32, 600.0, quick=lambda: False)
    assert r.n == 4 and slept == [2.0, 10.0, 30.0]  # no rebuild next to it: the whole ladder


def test_a_run_of_wrong_reads_beside_a_stretch_is_beside_it_too():
    owned, suspect = {10, 11}, {12, 13, 14, 16}
    assert ops._beside(12, owned, suspect) and ops._beside(14, owned, suspect)  # 12-14 read wrong together
    assert ops._beside(9, owned, set())
    assert not ops._beside(16, owned, suspect)  # 15 is not being re-read: the run stops there
    assert not ops._beside(14, owned, {14})  # nothing between it and the stretch reads wrong
