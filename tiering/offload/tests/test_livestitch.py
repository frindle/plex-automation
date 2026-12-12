"""The live stitch: the fill loop hands a chunk no copy has to the rebuild (a fake one here),
step 2 accepts a stitched stub only when every byte outside the rebuilt stretch is the
original's, and the rebuild itself (with stitch.py's planning and building faked) picks the
stretch, writes it, patches outside it with the original bytes kept, and resumes after a stop."""
import hashlib
import json
import os
import time
from types import SimpleNamespace

import pytest

from tiering.offload import livestitch as ls
from tiering.offload import ops
from tiering.offload import state as st
from tiering.offload import stitch as sx
from tiering.offload.tests.test_ops import ID, Env, FakeReader, _punch_supported


@pytest.fixture
def env(tmp_path, monkeypatch):
    if not _punch_supported():
        pytest.skip("no PUNCH_HOLE")
    monkeypatch.setattr(ops, "_sleep", lambda s: None)
    e = Env(tmp_path)
    assert e.offload().ok
    yield e
    e.db.close()


class FakeRescue:
    """Takes the dead chunk, writes 0x5A over it at the next tick and records the stretch as
    applied. `extra`: [(pos, byte)] written outside the stretch too; `keep`: their original
    bytes go into the record's undo."""

    def __init__(self, extra=(), keep=False):
        self.extra, self.keep = list(extra), keep
        self.taken, self.wrote, self.closed = None, False, False

    def __call__(self, row, stub, fpath, cs, n, want):
        self.row, self.stub, self.cs = row, stub, cs
        return self

    def span(self):
        lo = self.row["head_len"] + self.taken * self.cs
        return lo, min(lo + self.cs, self.row["size"] - self.row["tail_len"])

    def take(self, idx):
        self.taken = idx
        return True

    def owned(self):
        return {self.taken} - ({self.taken} if self.wrote else set()) if self.taken is not None else set()

    def needed(self):
        return []

    def seen(self, done):
        pass

    def pending(self):
        return self.taken is not None and not self.wrote

    def active(self):
        return self.taken is not None

    def error(self):
        return None

    def dead_offsets(self):
        return []

    def finished(self):
        if self.taken is not None and not self.wrote:
            lo, hi = self.span()
            undo = []
            with open(self.stub, "r+b") as f:
                for p, b in self.extra:
                    f.seek(p)
                    undo.append([p, f.read(1)[0]])
                    f.seek(p)
                    f.write(bytes([b]))
                f.seek(lo)
                f.write(b"\x5a" * (hi - lo))
            os.makedirs(ls.work_dir(self.stub, ID), exist_ok=True)
            with open(os.path.join(ls.work_dir(self.stub, ID), ls.STATE), "w") as f:
                json.dump({"id": ID, "remote": "/r/other.mkv", "report": [{"seconds": 9.0}],
                           "jobs": [{"A": lo, "B": hi, "state": "applied",
                                     "undo": undo if self.keep else []}]}, f)
            self.wrote = True
        return {self.taken} if self.wrote else set()

    def idle(self, s):
        pass

    def close(self):
        self.closed = True


def _dead_reader(env):
    row = st.get(env.db, ID)
    return FakeReader(env.data, corrupt_at=row["head_len"] + 10), row


def _events(env, kind):
    return [r for r in env.db.execute("SELECT kind, detail FROM events WHERE id=?", (ID,)) if r[0] == kind]


def test_a_watched_dead_chunk_is_rebuilt_and_the_stitched_file_kept(env):
    reader, row = _dead_reader(env)
    fake = FakeRescue()
    r = env.promote(reader, urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole", r
    lo, hi = fake.span()
    want = env.data[:lo] + b"\x5a" * (hi - lo) + env.data[hi:]
    assert env.read_lib() == want
    assert st.get(env.db, ID)["sha256"] == hashlib.sha256(want).hexdigest()
    ev = _events(env, "stitched")
    assert len(ev) == 1 and json.loads(ev[0][1])["ranges"] == [[lo, hi]]
    assert fake.closed and not os.path.exists(ls.work_dir(env.stub, ID))


def test_a_byte_changed_outside_the_stretch_fails_the_promote(env):
    reader, row = _dead_reader(env)
    tail_byte = row["size"] - 100  # the local tail: no fetch overwrites it
    fake = FakeRescue(extra=[(tail_byte, env.data[tail_byte] ^ 0xFF)])
    r = env.promote(reader, urgent=lambda: True, rescue=fake)
    assert not r.ok and r.state == "failed"
    assert json.loads(_events(env, "failed")[-1][1]).get("stitch") == "tail differs from the original"
    assert not os.path.exists(ls.work_dir(env.stub, ID))


def test_a_patch_outside_the_stretch_with_its_original_byte_kept_is_accepted(env):
    reader, row = _dead_reader(env)
    tail_byte = row["size"] - 100
    fake = FakeRescue(extra=[(tail_byte, env.data[tail_byte] ^ 0xFF)], keep=True)
    r = env.promote(reader, urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole", r
    assert env.read_lib()[tail_byte] == env.data[tail_byte] ^ 0xFF


def test_nobody_watching_fails_as_before(env):
    reader, _row = _dead_reader(env)
    fake = FakeRescue()
    r = env.promote(reader, urgent=lambda: False, rescue=fake)
    assert not r.ok
    assert fake.taken is None and not _events(env, "stitched")


# ---- the local server and the HTTP file the plan reads the replacement through

class BytesReader:
    def __init__(self, data):
        self.data = data

    def size(self, remote):
        return len(self.data)

    def read_range(self, remote, off, n):
        return self.data[off:off + n]


def test_serve_and_http_file_read_back_the_bytes():
    data = os.urandom(3 * sx.HttpFile.BLOCK + 12345)
    s = ls._Serve(BytesReader(data), "/remote/Some Name.mkv", len(data))
    try:
        with sx.HttpFile(s.url) as f:
            assert f.size == len(data)
            f.seek(1000)
            assert f.read(5000) == data[1000:6000]
            f.seek(sx.HttpFile.BLOCK - 7)
            assert f.read(20) == data[sx.HttpFile.BLOCK - 7:sx.HttpFile.BLOCK + 13]
            f.seek(len(data) - 10)
            assert f.read(100) == data[-10:]
    finally:
        s.close()


# ---- the rebuild, with stitch.py's layout, plan and build faked

KIB = 4096
SIZE = 16 * KIB
PATCH_AT = 14 * KIB + 7  # outside the stretch, in a local chunk


@pytest.fixture
def stub(tmp_path, monkeypatch):
    data = os.urandom(SIZE)
    p = tmp_path / f"{ID}.mkv"
    p.write_bytes(data)
    fpath = tmp_path / f"{ID}.fill"
    fpath.write_bytes(b"")
    cues = [(10 * k, KIB + 2 * KIB * k) for k in range(7)]  # one every 2 chunks, 10 s apart
    monkeypatch.setattr(sx, "open_layout", lambda path: SimpleNamespace(vcues=lambda: cues, scale=1e9))
    monkeypatch.setattr(sx, "block_index", lambda blob, pos: [])
    monkeypatch.setattr(sx, "end_patches", lambda S, index: ([(PATCH_AT, 0x77)], [], {"ok": 1}))
    return SimpleNamespace(path=str(p), fpath=str(fpath), data=data,
                           row={"id": ID, "head_len": KIB, "tail_len": KIB, "size": SIZE})


def _plan(a, rep, work):
    half = (a.at + a.to) // 2
    return SimpleNamespace(chunks=[(a.at, half), (half, a.to)], gap_s=10.0, strat={}, orig=SimpleNamespace(cues_crc=None))


def _build(S, c):
    lo, hi = S.chunks[c]
    return lo, b"\xaa" * (hi - lo), {}


def _rescue(stub, picks):
    def pick(remote=None):
        picks.append(remote)
        return BytesReader(os.urandom(SIZE)), remote or "/r/other.mkv"
    return ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=("libx264", "veryfast"),
                     plan=_plan, build=_build)


def _wait(r, s=10.0):
    t = time.monotonic() + s
    while r.pending() and time.monotonic() < t:
        time.sleep(0.02)
    assert r.error() is None and not r.pending()


def test_rebuild_writes_the_stretch_lists_it_and_keeps_the_patched_byte(stub):
    picks: list = []
    r = _rescue(stub, picks)
    try:
        assert r.take(4)  # chunk 4 is [5, 6) x 4 KiB; the stretch runs cue to cue: [5, 7) x 4 KiB
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    got = open(stub.path, "rb").read()
    A, B = 5 * KIB, 7 * KIB
    assert ls.applied(stub.path, ID) == [(A, B)]
    assert got[A:B] == b"\xaa" * (B - A)
    assert got[:A] == stub.data[:A] and got[B:PATCH_AT] == stub.data[B:PATCH_AT]
    assert got[PATCH_AT] == 0x77 and ls.undo(stub.path, ID) == [(PATCH_AT, stub.data[PATCH_AT])]
    listed = open(stub.fpath).read().split()
    assert sorted(int(x) for x in listed) == [KIB + 4 * KIB, KIB + 5 * KIB]  # chunks 4 and 5
    assert picks == [None]


def test_a_rebuild_stopped_while_patching_resumes_from_the_original_bytes(stub):
    A, B = 5 * KIB, 7 * KIB
    with open(stub.path, "r+b") as f:  # the stopped run had patched already
        f.seek(PATCH_AT)
        f.write(b"\x77")
    os.makedirs(ls.work_dir(stub.path, ID))
    with open(os.path.join(ls.work_dir(stub.path, ID), ls.STATE), "w") as f:
        json.dump({"id": ID, "remote": "/r/kept.mkv", "report": [],
                   "jobs": [{"A": A, "B": B, "state": "building", "undo": [[PATCH_AT, stub.data[PATCH_AT]]]}]}, f)
    seen_at_plan = []

    def plan(a, rep, work):
        seen_at_plan.append(open(stub.path, "rb").read()[PATCH_AT])
        return _plan(a, rep, work)
    picks: list = []

    def pick(remote=None):
        picks.append(remote)
        return BytesReader(os.urandom(SIZE)), remote
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=("libx264", "veryfast"),
                  plan=plan, build=_build)
    try:
        r.seen(set(range(14)))
        _wait(r)
    finally:
        r.close()
    assert seen_at_plan == [stub.data[PATCH_AT]]  # the original byte was back before the plan
    assert picks == ["/r/kept.mkv"]
    assert ls.applied(stub.path, ID) == [(A, B)]
    assert ls.undo(stub.path, ID) == [(PATCH_AT, stub.data[PATCH_AT])]
    assert open(stub.path, "rb").read()[PATCH_AT] == 0x77
