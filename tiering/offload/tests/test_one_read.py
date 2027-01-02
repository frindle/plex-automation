"""One read instead of two: _offload takes the sums and kept files from the read qualify makes of L
(qualify.hash_local_par2 with a PreScan), when nothing about the file or its plan changed."""
import json
import os
import shutil
import sys

import blake3
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import test_ops as T  # noqa: E402

from tiering.offload import ops, qualify  # noqa: E402
from tiering.offload import state as st  # noqa: E402
from tiering.offload.qualify import Stopping  # noqa: E402

pytestmark = T.pytestmark
MIB, ID = T.MIB, T.ID
PAR2 = {"vols": [], "slice": None, "descs": []}  # nothing to prove: the read is all that matters here


class FakeTap:
    """Keeps a hash of what it saw beside the stub, as the real taps keep their files."""

    def __init__(self, stub):
        self.path, self.h, self.committed = ops.subkeep.path_for(stub, ID), blake3.blake3(), False
        self.f = open(self.path + ".tmp", "wb")

    def feed(self, off, blk):
        self.h.update(blk)

    def commit(self, sha256):
        self.f.write(self.h.digest() + bytes.fromhex(sha256))
        self.f.close()
        os.replace(self.path + ".tmp", self.path)
        self.committed = True
        return {"tracks": 1}

    def close(self):
        self.f.close()
        if not self.committed:
            for p in (self.path + ".tmp", self.path):
                if os.path.exists(p):
                    os.unlink(p)


@pytest.fixture(autouse=True)
def fake_tap(monkeypatch):
    monkeypatch.setattr(ops, "_offload_tap", lambda plan, stub, id: (FakeTap(stub), ""))
    yield
    ops._PRESCANS.clear()


@pytest.fixture
def env(tmp_path):
    e = T.Env(tmp_path)
    yield e
    e.db.close()


def qualify_reads(env, head_frac=0.20, stop=None):
    """What the runner does before qualify, and what qualify does to L."""
    ps = ops.prescan_open(ID, env.lib, len(env.data), head_frac, stub_root=str(env.root / "stubs"))
    assert ps is not None
    sha, verdict = qualify.hash_local_par2(env.lib, len(env.data), PAR2, stop, sink=ps)
    assert (sha, verdict) == (env.sha, "ok")
    return ps


def scans(monkeypatch):
    calls = []
    real = ops._scan
    monkeypatch.setattr(ops, "_scan", lambda *a, **k: calls.append(1) or real(*a, **k))
    return calls


def artifacts(env):
    m = json.load(open(env.manifest))
    m.pop("stub_path")
    return (m, open(env.chunks, "rb").read(), open(ops.subkeep.path_for(env.stub, ID), "rb").read(),
            {k: v for k, v in st.get(env.db, ID).items() if k in ("head_b3", "tail_b3", "mtime_ns", "dev", "ino")})


def test_proven_file_is_read_once_and_the_result_is_the_same(env, tmp_path_factory, monkeypatch):
    other = T.Env(tmp_path_factory.mktemp("two"))  # the two-read way, on the same bytes
    other.data, other.row["sha256"] = env.data, env.sha
    st.upsert(other.db, other.row)
    shutil.copyfile(env.lib, other.lib)
    os.utime(other.lib, ns=(T.MTIME_NS, T.MTIME_NS))
    assert other.offload().ok
    want = artifacts(other)
    other.db.close()
    ps = qualify_reads(env)
    assert ps.done and ps.at == len(env.data)  # the one read, end to end
    calls = scans(monkeypatch)
    assert env.offload().ok
    assert calls == []
    got = artifacts(env)
    assert got[:3] == want[:3] and got[3]["head_b3"] == want[3]["head_b3"] and got[3]["tail_b3"] == want[3]["tail_b3"]
    assert got[3]["mtime_ns"] == T.MTIME_NS
    ops.prescan_drop(ID)
    assert os.path.exists(ops.subkeep.path_for(env.stub, ID))  # a committed file stays


def test_file_changed_after_qualify_is_scanned_again(env, monkeypatch):
    qualify_reads(env)
    os.utime(env.lib, ns=(T.MTIME_NS + 10, T.MTIME_NS + 10))
    calls = scans(monkeypatch)
    assert env.offload().ok
    assert calls == [1]
    ops.prescan_drop(ID)
    assert env.sha == st.get(env.db, ID)["sha256"]


def test_file_changed_during_qualify_read_is_not_used(env, monkeypatch):
    ps = ops.prescan_open(ID, env.lib, len(env.data), 0.20, stub_root=str(env.root / "stubs"))
    real = ps.feed

    def touch_then_feed(off, blk):
        if off == 0:
            os.utime(env.lib, ns=(T.MTIME_NS + 10, T.MTIME_NS + 10))
        real(off, blk)
    ps.feed = touch_then_feed
    qualify.hash_local_par2(env.lib, len(env.data), PAR2, sink=ps)
    assert not ps.done


def test_other_layout_is_scanned_again(env, monkeypatch):
    qualify_reads(env, head_frac=0.30)
    calls = scans(monkeypatch)
    assert env.offload().ok  # offload plans with 0.20
    assert calls == [1]
    ops.prescan_drop(ID)


def test_other_plan_is_scanned_again(env, monkeypatch):
    qualify_reads(env)
    real = ops._offload_plan

    def other(*a):
        plan, why = real(*a)
        return {**plan, "subs": {7: "x"}}, why
    monkeypatch.setattr(ops, "_offload_plan", other)
    calls = scans(monkeypatch)
    assert env.offload().ok
    assert calls == [1]
    ops.prescan_drop(ID)


def test_nothing_qualify_read_means_a_scan(env, monkeypatch):  # a restarted service, or a requested offload
    calls = scans(monkeypatch)
    assert env.offload().ok
    assert calls == [1]


@pytest.mark.parametrize("how", ["refused", "stopped"])
def test_qualify_refusal_or_stop_leaves_nothing_beside_the_stub(env, how):
    if how == "stopped":
        n = []
        ps = ops.prescan_open(ID, env.lib, len(env.data), 0.20, stub_root=str(env.root / "stubs"))
        with pytest.raises(Stopping):
            qualify.hash_local_par2(env.lib, len(env.data), PAR2, lambda: n.append(1) or len(n) > 3, sink=ps)
    else:
        qualify_reads(env)  # the read was whole, a later qualify step refused the file
    assert os.listdir(env.root / "stubs")  # the tap's .tmp is there while the runner holds it
    ops.prescan_drop(ID)  # what the runner's finally does
    assert os.listdir(env.root / "stubs") == [] and ID not in ops._PRESCANS


def test_runner_hands_the_prescan_to_qualify_and_drops_it_when_qualify_refuses(tmp_path, monkeypatch):
    import test_runner as R
    rops = R.runner.ops  # the runner tests load the package as `offload`
    w = R.World(tmp_path, monkeypatch)
    w.row("a" * 20, 1, w.movie(1), "whole")
    seen = []
    ps = object.__new__(rops.PreScan)
    ps.sp = None
    ps.tap = FakeTap(str(tmp_path / f"{ID}.mkv"))
    rops._PRESCANS["a" * 20] = ps
    monkeypatch.setattr(rops, "prescan_open", lambda *a, **k: ps)
    real = w._qualify
    w.qualify_ok = False
    w.runner.deps.qualify = lambda row: seen.append(row.get("prescan")()) or real(row)
    w.run()
    assert seen == [ps] and "a" * 20 not in rops._PRESCANS
    assert not os.path.exists(ops.subkeep.path_for(str(tmp_path / f"{ID}.mkv"), ID) + ".tmp")


def test_a_stub_that_is_there_already_and_a_failing_close(env, monkeypatch):
    stub = env.root / "stubs" / f"{ID}{os.path.splitext(env.lib)[1]}"
    stub.parent.mkdir(exist_ok=True)
    stub.write_bytes(b"an earlier attempt's")
    assert ops.prescan_open(ID, env.lib, len(env.data), 0.20, stub_root=str(stub.parent)) is None
    stub.unlink()
    ps = ops.prescan_open(ID, env.lib, len(env.data), 0.20, stub_root=str(stub.parent))
    ps.begin(os.stat(env.lib))
    ps.feed(0, bytes(ops.MIB + 1))  # the sums are cut at 1 MiB marks
    assert ps.bad

    def close():
        raise OSError(5, "I/O error")
    monkeypatch.setattr(ps, "close", close)
    ops.prescan_drop(ID)  # does not raise: it would end the runner's worker
    assert ops._PRESCANS == {}
