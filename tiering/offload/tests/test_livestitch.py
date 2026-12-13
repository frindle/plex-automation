"""The live stitch: the fill loop hands a chunk no copy has to the rebuild (a fake one here),
step 2 accepts a stitched stub only when every byte outside the rebuilt stretch is the
original's, and the rebuild itself (with stitch.py's planning and building faked) picks the
stretch, writes it, patches outside it with the original bytes kept, and resumes after a stop."""
import hashlib
import http.client
import json
import os
import threading
import time
import urllib.request
from types import SimpleNamespace

import blake3
import pytest

from tiering.offload import livestitch as ls
from tiering.offload import ops
from tiering.offload import state as st
from tiering.offload import stitch as sx
from tiering.offload.tests.test_ops import ID, MIB, Env, FakeReader, _punch_supported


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
    bytes go into the record's undo. `straddle`: the stretch also takes the first half of the
    next chunk (once the fill has it), and the record keeps the hash of its other half unless
    `edges` is False; `flip`: a byte of that other half changes after. `err`: the rebuild gives up;
    `late`: it gives up after its chunk was written and listed (the patch at B failed). `abandon_ok`
    is what abandon() answers (False: no rebuilt byte was left in the stub)."""

    def __init__(self, extra=(), keep=False, straddle=False, edges=True, flip=False, err=False, late=False,
                 abandon_ok=True):
        self.extra, self.keep = list(extra), keep
        self.straddle, self.edges, self.flip, self.err = straddle, edges, flip, err
        self.late, self.abandon_ok = late, abandon_ok
        self.taken, self.wrote, self.closed, self.abandoned = None, False, False, False
        self.done: set = set()

    def __call__(self, row, stub, fpath, cs, n, want):
        self.row, self.stub, self.cs = row, stub, cs
        return self

    def span(self):
        lo = self.row["head_len"] + self.taken * self.cs
        hi = min(lo + self.cs, self.row["size"] - self.row["tail_len"])
        return lo, hi + self.cs // 2 if self.straddle else hi

    def take(self, idx):
        self.taken = idx
        return True

    def owned(self):
        return {self.taken} - ({self.taken} if self.wrote else set()) if self.taken is not None else set()

    def needed(self):
        return [self.taken + 1] if self.straddle and self.taken is not None and not self.wrote else []

    def seen(self, done):
        self.done = set(done)

    def pending(self):
        return self.taken is not None and not self.wrote and not self.err

    def active(self):
        return self.taken is not None

    def error(self):
        failed = self.err or (self.late and self.wrote)
        return RuntimeError("gave up") if failed and self.taken is not None else None

    def abandon(self):
        self.abandoned = True
        return self.abandon_ok

    def dead_offsets(self):
        return [self.row["head_len"] + self.taken * self.cs] if self.taken is not None else []

    def finished(self):
        ready = self.taken is not None and (not self.straddle or self.taken + 1 in self.done)
        if self.taken is not None and not self.wrote and not self.err and ready:
            lo, hi = self.span()
            undo, edges = [], []
            with open(self.stub, "r+b") as f:
                for p, b in self.extra:
                    f.seek(p)
                    undo.append([p, f.read(1)[0]])
                    f.seek(p)
                    f.write(bytes([b]))
                if self.straddle:
                    e_hi = hi + self.cs // 2
                    f.seek(hi)
                    edges.append([hi, e_hi, blake3.blake3(f.read(e_hi - hi)).hexdigest()])
                    if self.flip:
                        f.seek(hi + 1)
                        b1 = f.read(1)[0]
                        f.seek(hi + 1)
                        f.write(bytes([b1 ^ 0xFF]))
                f.seek(lo)
                f.write(b"\x5a" * (hi - lo))
            os.makedirs(ls.work_dir(self.stub, ID), exist_ok=True)
            with open(os.path.join(ls.work_dir(self.stub, ID), ls.STATE), "w") as f:
                json.dump({"id": ID, "remote": "/r/other.mkv", "report": [{"seconds": 9.0}],
                           "jobs": [{"A": lo, "B": hi, "state": "applied", "seq": 1,
                                     "undo": undo if self.keep else [],
                                     "edges": edges if self.edges else []}]}, f)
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
    # the follow-up is queued: the original's hash is kept for the background replace
    assert st.kv_get(env.db, "stitched_pending", {})[ID]["was"] == json.loads(ev[0][1])["was"]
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


def test_a_stretch_into_the_next_chunk_is_kept_when_the_bytes_beside_it_match(env):
    reader, row = _dead_reader(env)
    fake = FakeRescue(straddle=True)
    r = env.promote(reader, urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole", r
    lo, hi = fake.span()
    assert env.read_lib() == env.data[:lo] + b"\x5a" * (hi - lo) + env.data[hi:]


@pytest.mark.parametrize("kw", [{"flip": True}, {"edges": False}])
def test_a_byte_beside_the_stretch_that_differs_or_was_never_recorded_fails_the_promote(env, kw):
    reader, row = _dead_reader(env)
    fake = FakeRescue(straddle=True, **kw)
    r = env.promote(reader, urgent=lambda: True, rescue=fake)
    assert not r.ok and r.state == "failed"
    _lo, hi = fake.span()
    assert json.loads(_events(env, "failed")[-1][1]).get("stitch") == f"bytes at {hi} beside a stretch differ from the original"


def _fill(env):
    return open(os.path.join(str(env.root / "manifests"), f"{ID}.fill")).read()


def test_a_rebuild_that_gives_up_after_writing_resets_the_fill_file_at_its_dead_chunk(env):
    row = st.get(env.db, ID)
    dead = row["head_len"] + 4 * MIB  # chunk 1: not where the remote part starts
    fake = FakeRescue(err=True)
    r = env.promote(FakeReader(env.data, corrupt_at=dead + 10), urgent=lambda: True, rescue=fake)
    assert not r.ok and r.state == "failed" and fake.abandoned and fake.taken == 1
    assert _fill(env) == f"failed {dead}\n"  # no chunk listed before stands


def test_a_rebuild_that_gives_up_with_nothing_written_only_fails_its_dead_chunk(env):
    row = st.get(env.db, ID)
    dead = row["head_len"] + 4 * MIB
    fake = FakeRescue(err=True, abandon_ok=False)
    r = env.promote(FakeReader(env.data, corrupt_at=dead + 10), urgent=lambda: True, rescue=fake)
    assert not r.ok and r.state == "failed"
    lines = _fill(env).split("\n")[:-1]
    # chunk 0 stands; wait lines went out while the dead chunk was re-read
    assert lines[-1] == f"failed {dead}" and set(lines[:-1]) - {"wait"} <= {str(row["head_len"])}


def test_a_rebuild_that_fails_after_its_last_chunk_was_listed_fails_the_file_as_a_chunk_mismatch(env):
    reader, row = _dead_reader(env)
    fake = FakeRescue(late=True)
    r = env.promote(reader, urgent=lambda: True, rescue=fake)
    assert not r.ok and r.state == "failed" and fake.abandoned and fake.wrote
    assert r.reason == ops.REASON_CHUNK_MISMATCH
    assert _fill(env) == f"failed {row['head_len']}\n"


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


def test_serve_and_http_file_read_back_the_bytes(tmp_path):
    data = os.urandom(3 * sx.HttpFile.BLOCK + 12345)
    s = ls._Serve(BytesReader(data), "/remote/Some Name.mkv", len(data), str(tmp_path))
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


class CountingReader(BytesReader):
    def __init__(self, data, zero_at=None):
        super().__init__(data)
        self.calls = []
        self.zero_at = zero_at
        self.lock = threading.Lock()

    def read_range(self, remote, off, n):
        with self.lock:
            self.calls.append(off)
        b = self.data[off:off + n]
        if self.zero_at is not None and off <= self.zero_at < off + n:
            return b[:self.zero_at - off] + bytes(len(ls.ZERO_RUN)) + b[self.zero_at - off + len(ls.ZERO_RUN):]
        return b


def test_pieces_are_fetched_once_and_kept_on_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(ls, "SERVE_PIECE", 64 * 1024)
    data = os.urandom(10 * 64 * 1024 + 999)
    rd = CountingReader(data)
    p = ls._Pieces(rd, "r", len(data), str(tmp_path / "part"))
    try:
        for k in (0, 3, 10, 3, 0):
            assert p.piece(k) == data[k * 64 * 1024:(k + 1) * 64 * 1024]
        p.pool.shutdown(wait=True)
        assert sorted(rd.calls) == sorted(set(rd.calls))  # no piece read twice
        assert 0 in rd.calls and 10 * 64 * 1024 in rd.calls
        assert (tmp_path / "part").exists()
    finally:
        p.close()
    assert not (tmp_path / "part").exists()


def test_a_piece_with_missing_segments_is_refused_and_not_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(ls, "SERVE_PIECE", 256 * 1024)
    data = os.urandom(3 * 256 * 1024)
    rd = CountingReader(data, zero_at=256 * 1024 + 1000)
    p = ls._Pieces(rd, "r", len(data), str(tmp_path / "part"))
    try:
        assert p.piece(1) is None
        assert p.piece(0) == data[:256 * 1024]
        p.pool.shutdown(wait=True)
        assert 1 not in p.have
        assert rd.calls.count(256 * 1024) == 1  # a cut piece is not read ahead again right away
    finally:
        p.close()


def test_no_read_ahead_once_the_disk_budget_is_used(tmp_path, monkeypatch):
    monkeypatch.setattr(ls, "SERVE_PIECE", 64 * 1024)
    data = os.urandom(12 * 64 * 1024)
    rd = CountingReader(data)
    p = ls._Pieces(rd, "r", len(data), str(tmp_path / "part"))
    try:
        p.kept = ls.SERVE_KEEP  # full: nothing more is kept, so nothing is read ahead to be thrown away
        for k in range(6):
            assert p.piece(k) == data[k * 64 * 1024:(k + 1) * 64 * 1024]
        p.pool.shutdown(wait=True)
        assert rd.calls == [k * 64 * 1024 for k in range(6)]
    finally:
        p.close()


def test_a_failed_disk_write_stops_keeping_and_read_ahead(tmp_path, monkeypatch):
    monkeypatch.setattr(ls, "SERVE_PIECE", 64 * 1024)
    data = os.urandom(4 * 64 * 1024)
    rd = CountingReader(data)
    p = ls._Pieces(rd, "r", len(data), str(tmp_path / "part"))

    def full(*a):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(ls.os, "pwrite", full)
    try:
        assert p.piece(0) == data[:64 * 1024]  # still served, straight from the release
        p.pool.shutdown(wait=True)
        assert p.nokeep and p.kept == 0 and not p.have
    finally:
        monkeypatch.undo()
        p.close()


def test_a_waiting_reader_gets_the_bytes_of_the_fetch_it_waited_on(tmp_path, monkeypatch):
    monkeypatch.setattr(ls, "SERVE_PIECE", 64 * 1024)
    data = os.urandom(2 * 64 * 1024)
    gate, inside = threading.Event(), threading.Event()

    class Slow(CountingReader):
        def read_range(self, remote, off, n):
            if off == 0:
                inside.set()
                gate.wait(10)
            return super().read_range(remote, off, n)

    rd = Slow(data)
    p = ls._Pieces(rd, "r", len(data), str(tmp_path / "part"))
    p.kept = ls.SERVE_KEEP  # not kept on disk: without handing over, the waiter would read it again
    got = {}
    try:
        a = threading.Thread(target=lambda: got.setdefault("a", p._get(0)))
        a.start()
        assert inside.wait(10)
        b = threading.Thread(target=lambda: got.setdefault("b", p._get(0)))
        b.start()
        time.sleep(0.2)
        gate.set()
        a.join(10)
        b.join(10)
        assert got["a"] == got["b"] == data[:64 * 1024]
        assert rd.calls.count(0) == 1
    finally:
        gate.set()
        p.close()


def test_a_closed_cache_reads_nothing(tmp_path):
    data = os.urandom(1000)
    rd = CountingReader(data)
    p = ls._Pieces(rd, "r", len(data), str(tmp_path / "part"))
    p.close()
    assert p.piece(0) is None
    assert rd.calls == []


def test_serve_cuts_the_answer_at_missing_segments(tmp_path):
    data = os.urandom(3 * ls.SERVE_PIECE)
    rd = CountingReader(data, zero_at=ls.SERVE_PIECE + 5)
    s = ls._Serve(rd, "/remote/x.mkv", len(data), str(tmp_path))
    try:
        req = urllib.request.Request(s.url, headers={"Range": "bytes=0-"})
        with urllib.request.urlopen(req, timeout=10) as r:
            with pytest.raises(http.client.IncompleteRead):
                r.read()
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


def _rescue(stub, picks, encoder=("libx264", "veryfast"), build=_build, on_error=None):
    def pick(remote=None):
        picks.append(remote)
        return BytesReader(os.urandom(SIZE)), remote or "/r/other.mkv"
    return ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=encoder,
                     plan=_plan, build=build, on_error=on_error)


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


def test_the_release_is_picked_before_the_chunks_around_the_stretch_are_local(stub):
    # the pick takes minutes on the real system: it must not wait for the promote to fill
    # what the stretch reads around it, only the rebuild does
    picked = threading.Event()

    def pick(remote=None):
        picked.set()
        return BytesReader(os.urandom(SIZE)), "/r/other.mkv"
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=("libx264", "veryfast"),
                  plan=_plan, build=_build)
    try:
        assert r.take(4)
        assert picked.wait(5.0)  # nothing around the stretch is local yet
        assert r.pending() and ls.applied(stub.path, ID) == []
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    assert ls.applied(stub.path, ID) == [(5 * KIB, 7 * KIB)]


def test_a_rebuild_stopped_while_patching_resumes_from_the_original_bytes(stub):
    A, B = 5 * KIB, 7 * KIB
    with open(stub.path, "r+b") as f:  # the stopped run had patched already
        f.seek(PATCH_AT)
        f.write(b"\x77")
    _write_record(stub, "/r/kept.mkv", [_record(stub, A, B, "building", undo=[(PATCH_AT, stub.data[PATCH_AT])])])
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


def _record(stub, A, B, state, undo=(), seq=1):
    """the record of a stretch [A, B) as the rescue keeps it"""
    probe = _rescue(stub, [])
    probe._vcues()
    j = probe._job_at(A, B)
    j.update(state=state, undo=[list(u) for u in undo], seq=seq if undo else 0)
    return ls._job_record(j)


def _write_record(stub, remote, jobs):
    os.makedirs(ls.work_dir(stub.path, ID), exist_ok=True)
    with open(os.path.join(ls.work_dir(stub.path, ID), ls.STATE), "w") as f:
        json.dump({"id": ID, "remote": remote, "report": [], "jobs": jobs}, f)


def _b3(b):
    return blake3.blake3(b).hexdigest()


def test_a_dead_chunk_in_what_a_waiting_stretch_reads_widens_it_and_the_bytes_beside_it_are_kept(stub, monkeypatch):
    half = KIB // 2
    cues = [(10 * k, KIB + half + 2 * KIB * k) for k in range(7)]  # cues mid-chunk: 1.5, 3.5, ... 13.5 x 4 KiB
    monkeypatch.setattr(sx, "open_layout", lambda path: SimpleNamespace(vcues=lambda: cues, scale=1e9))
    r = _rescue(stub, [])
    try:
        assert r.take(4)  # [5, 6) x 4 KiB: the stretch is [3.5, 7.5), and chunk 6 is read beside it
        assert r.take(6)  # the same stretch, widened to [3.5, 9.5)
        assert len(r._jobs) == 1 and r.owned() == {3, 4, 5, 6, 7}
        r.seen(set(range(14)) - {4, 6})
        _wait(r)
    finally:
        r.close()
    A, B = 3 * KIB + half, 9 * KIB + half
    got = open(stub.path, "rb").read()
    assert ls.applied(stub.path, ID) == [(A, B)]
    assert got[A:B] == b"\xaa" * (B - A) and got[:A] == stub.data[:A] and got[B:PATCH_AT] == stub.data[B:PATCH_AT]
    assert ls.edges(stub.path, ID) == {(3 * KIB, A): _b3(stub.data[3 * KIB:A]),
                                       (B, 10 * KIB): _b3(stub.data[B:10 * KIB])}
    assert sorted(int(x) for x in open(stub.fpath).read().split()) == [KIB + k * KIB for k in range(3, 8)]


def test_a_waiting_stretch_that_reads_a_new_dead_chunk_becomes_one_with_it(stub):
    r = _rescue(stub, [])
    try:
        assert r.take(4)  # [5, 7) x 4 KiB, which reads up to 13 x 4 KiB after it
        assert r.take(11)  # [11, 13) on its own would be read by the first: one stretch [5, 13)
        assert len(r._jobs) == 1
        r.seen(set(range(14)) - {4, 11})
        _wait(r)
    finally:
        r.close()
    assert ls.applied(stub.path, ID) == [(5 * KIB, 13 * KIB)]


def test_two_stretches_far_apart_are_rebuilt_apart_and_the_first_keeps_the_original_byte(stub, monkeypatch):
    cues = [(100 * k, KIB + 2 * KIB * k) for k in range(7)]  # 100 s apart
    monkeypatch.setattr(sx, "open_layout", lambda path: SimpleNamespace(vcues=lambda: cues, scale=1e9))
    r = _rescue(stub, [])
    try:
        assert r.take(2) and r.take(10)
        assert len(r._jobs) == 2
        r.seen(set(range(14)) - {2, 10})
        _wait(r)
    finally:
        r.close()
    assert ls.applied(stub.path, ID) == [(3 * KIB, 5 * KIB), (11 * KIB, 13 * KIB)]
    assert ls.undo(stub.path, ID) == [(PATCH_AT, stub.data[PATCH_AT])]  # both patched it; the original wins
    assert open(stub.path, "rb").read()[PATCH_AT] == 0x77


def test_stretches_that_only_touch_are_tied():
    # a stretch shorter than a chunk right after one being built: no chunk, interior or need in common,
    # but the picture patch at the first one's B would land inside the second
    x = {"A": 3 * KIB, "B": 5 * KIB, "chunks": {2, 3}, "interior": {2, 3}, "need": set(), "state": "building",
         "undo": []}
    new = {"A": 5 * KIB, "B": 5 * KIB + KIB // 2, "chunks": {4}, "interior": set(), "need": set(), "state": "wait",
           "undo": []}
    assert ls.Rescue._tied(new, x) and ls.Rescue._tied(x, new)


def test_the_first_stretch_to_patch_a_byte_keeps_its_original_whatever_the_record_order(stub):
    first = stub.data[PATCH_AT]
    later = first ^ 0x55  # what the second stretch found there: the first one's patch
    _write_record(stub, "/r/kept.mkv", [_record(stub, 11 * KIB, 13 * KIB, "applied", undo=[(PATCH_AT, later)], seq=2),
                                         _record(stub, 3 * KIB, 5 * KIB, "applied", undo=[(PATCH_AT, first)], seq=1)])
    assert ls.undo(stub.path, ID) == [(PATCH_AT, first)]


def test_close_during_a_build_writes_nothing_and_a_tied_chunk_is_refused_meanwhile(stub):
    entered, go = threading.Event(), threading.Event()

    def build(S, c):
        entered.set()
        go.wait(5)
        return _build(S, c)

    r = _rescue(stub, [], build=build)
    try:
        assert r.take(4)  # [5, 7) x 4 KiB
        r.seen(set(range(14)) - {4})
        assert entered.wait(5)
        assert not r.take(6)  # [7, 9) touches a stretch whose rebuild has begun
        t = threading.Thread(target=r.close)
        t.start()
        time.sleep(0.2)  # close() has asked the rebuild to stop
        go.set()  # the piece comes back now: nothing may be written
        t.join(10)
    finally:
        go.set()
        r.close()
    assert open(stub.path, "rb").read() == stub.data
    assert ls.applied(stub.path, ID) == []


def test_a_new_stretch_after_a_restart_keeps_the_one_already_applied(stub):
    A, B = 5 * KIB, 7 * KIB
    with open(stub.path, "r+b") as f:
        f.seek(A)
        f.write(b"\xaa" * (B - A))
        f.seek(PATCH_AT)
        f.write(b"\x77")
    _write_record(stub, "/r/kept.mkv", [_record(stub, A, B, "applied", undo=[(PATCH_AT, stub.data[PATCH_AT])])])
    picks: list = []
    r = _rescue(stub, picks)
    try:
        assert r.finished() == {4, 5} and not r.pending()
        assert r.take(10)
        r.seen(set(range(14)) - {10})
        _wait(r)
    finally:
        r.close()
    assert ls.applied(stub.path, ID) == [(A, B), (11 * KIB, 13 * KIB)]
    assert ls.undo(stub.path, ID) == [(PATCH_AT, stub.data[PATCH_AT])]
    assert picks == ["/r/kept.mkv"]


def test_a_stretch_reaching_into_the_local_head_is_not_taken(stub, monkeypatch):
    cues = [(0, KIB // 2)] + [(10 * k, 3 * KIB + 2 * KIB * k) for k in range(1, 6)]
    monkeypatch.setattr(sx, "open_layout", lambda path: SimpleNamespace(vcues=lambda: cues, scale=1e9))
    r = _rescue(stub, [])
    try:
        assert not r.take(0) and not r._jobs
    finally:
        r.close()


def test_a_closed_rescue_writes_nothing(stub):
    r = _rescue(stub, [])
    assert r.take(4)
    r.close()
    r.seen(set(range(14)))
    time.sleep(0.2)
    assert open(stub.path, "rb").read() == stub.data
    assert ls.load_state(stub.path, ID) is None and not r.take(6)


def test_abandon_puts_the_original_bytes_back_under_the_patches(stub):
    r = _rescue(stub, [])
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        assert r.abandon()
    got = open(stub.path, "rb").read()
    assert got[PATCH_AT] == stub.data[PATCH_AT] and ls.load_state(stub.path, ID) is None
    assert not ls.revert(stub.path, ID)  # nothing left to put back


def test_the_shared_gpu_is_looked_at_again_after_a_minute(monkeypatch):
    monkeypatch.setattr(ls, "_ENC_CACHE", {})
    calls, t = [], [0.0]

    def run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=1 if len(calls) == 1 else 0)  # busy at first, free later

    def pick():
        return ls.pick_encoder("V_MPEGH/ISO/HEVC", run=run, now=lambda: t[0])
    assert pick() == ("libx265", "veryfast")
    t[0] = 30.0
    assert pick() == ("libx265", "veryfast") and len(calls) == 1
    t[0] = 61.0
    assert pick() == ("hevc_nvenc", None) and len(calls) == 2


@pytest.mark.parametrize("enc,fails,ok", [(("hevc_nvenc", None), 2, True), (("hevc_nvenc", None), 3, False),
                                          (("libx265", "veryfast"), 1, False)])
def test_a_failed_gpu_encode_is_tried_again_before_the_stretch_gives_up(stub, monkeypatch, enc, fails, ok):
    monkeypatch.setattr(ls, "GPU_WAIT_S", 0.01)
    n = [0]

    def build(S, c):
        n[0] += 1
        if n[0] <= fails:
            raise sx.ToolError("ffmpeg failed: no free encode session")
        return _build(S, c)
    told = []
    r = _rescue(stub, [], encoder=enc, build=build, on_error=told.append)
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        t = time.monotonic() + 10
        while r.pending() and r.error() is None and time.monotonic() < t:
            time.sleep(0.02)
    finally:
        r.close()
    if ok:
        assert r.error() is None and ls.applied(stub.path, ID) == [(5 * KIB, 7 * KIB)] and not told
    else:
        assert isinstance(r.error(), sx.ToolError) and not ls.applied(stub.path, ID)
        assert told == [r.error()]  # the alert hook hears of it once


def test_players_are_kept_waiting_while_a_wrong_chunk_is_re_read(env):
    # tierfs reads the remote after TIERFS_FILL_STALL_S of no listing: during the re-reads of a
    # chunk that came back wrong the fill file must still say something, or a player reads a
    # stretch that may be gone (zeros), or original bytes next to rebuilt ones
    row = st.get(env.db, ID)
    bad = row["head_len"] + 10
    fill = ops.fill_path(str(env.root / "manifests"), ID)
    saw, seen = threading.Event(), []

    class Slow(FakeReader):
        def read_range(self, remote_path, offset, length):
            if offset <= bad < offset + length and any(o == offset for o, _ in self.calls):
                saw.wait(10)  # the re-read waits until the test has seen a wait line
            return super().read_range(remote_path, offset, length)

    def watch():
        end = time.monotonic() + 10
        while time.monotonic() < end and not saw.is_set():
            try:
                with open(fill, "rb") as f:
                    if b"wait\n" in f.read():
                        seen.append(True)
                        saw.set()
            except OSError:
                pass
            time.sleep(0.05)
    th = threading.Thread(target=watch)
    th.start()
    r = env.promote(Slow(env.data, corrupt_at=bad), urgent=lambda: True)
    saw.set()
    th.join()
    assert seen, "no wait line while the wrong chunk was re-read"
    assert not r.ok  # no rebuild here: the chunk fails as before
