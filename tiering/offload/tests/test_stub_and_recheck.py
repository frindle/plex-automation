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
