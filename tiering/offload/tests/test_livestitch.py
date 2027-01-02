"""The live stitch: the fill loop hands a chunk no copy has to the rebuild (a fake one here),
step 2 accepts a stitched stub only when every byte outside the rebuilt stretch is the
original's, and the rebuild itself (with stitch.py's planning and building faked) picks the
stretch, writes it, patches outside it with the original bytes kept, and resumes after a stop."""
import base64
import hashlib
import http.client
import io
import json
import os
import sys
import threading
import time
import urllib.request
from collections import Counter
from types import SimpleNamespace

import blake3
import pytest

from tiering.offload import copied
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


@pytest.fixture(autouse=True)
def _no_fetch_pauses(monkeypatch):
    monkeypatch.setattr(ls, "FETCH_PAUSES", ())  # tests that want the re-reads set their own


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
        self.synced: set = set()
        self.unsynced = threading.Event()  # seen() was told of a chunk no sync covers yet

    def __call__(self, row, stub, fpath, cs, n, want):
        self.row, self.stub, self.cs = row, stub, cs
        return self

    def span(self):
        lo = self.row["head_len"] + self.taken * self.cs
        hi = min(lo + self.cs, self.row["size"] - self.row["tail_len"])
        return lo, hi + self.cs // 2 if self.straddle else hi

    def take(self, idx, rest=False, more=()):
        self.taken = idx
        return True

    def owned(self):
        return {self.taken} - ({self.taken} if self.wrote else set()) if self.taken is not None else set()

    def needed(self):
        return [self.taken + 1] if self.straddle and self.taken is not None and not self.wrote else []

    def seen(self, done, synced=None):
        self.done = set(done)
        self.synced = set(self.done if synced is None else synced)
        if self.done - self.synced:
            self.unsynced.set()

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


def test_the_follow_up_is_queued_before_the_stitched_sha256_is_kept(env, monkeypatch):
    # a stop between the two writes must never leave the stitched hash with no follow-up
    reader, row = _dead_reader(env)
    was = row["sha256"]
    seen = []
    real = st.update_if

    def update_if(db, id, expect_state, **kw):
        if "sha256" in kw and kw["sha256"] != was:
            seen.append(st.kv_get(env.db, "stitched_pending", {}).get(ID, {}).get("was"))
        return real(db, id, expect_state, **kw)
    monkeypatch.setattr(st, "update_if", update_if)
    r = env.promote(reader, urgent=lambda: True, rescue=FakeRescue())
    assert r.ok and r.state == "whole", r
    assert seen == [was]


def test_a_byte_changed_outside_the_stretch_fails_the_promote(env):
    reader, row = _dead_reader(env)
    tail_byte = row["size"] - 100  # the local tail: no fetch overwrites it
    # a new rescue per call, as LiveStitch.make gives: the deferred ends repair refills and stitches again
    def make(*a):
        return FakeRescue(extra=[(tail_byte, env.data[tail_byte] ^ 0xFF)])(*a)
    r = env.promote(reader, urgent=lambda: True, rescue=make)
    assert not r.ok and r.state == "failed"
    assert json.loads(_events(env, "failed")[-1][1]).get("stitch") == "tail differs from the original"
    assert len(_events(env, "promote_stub_rebuilt")) == 1
    assert not os.path.exists(ls.work_dir(env.stub, ID))


def test_a_live_stitch_with_a_damaged_head_still_ends_whole(env):
    reader, row = _dead_reader(env)
    with open(env.stub, "r+b") as f:
        f.write(b"\x00" * 64)
    fakes = []
    def make(*a):
        fakes.append(FakeRescue()(*a))
        return fakes[-1]
    r = env.promote(reader, urgent=lambda: True, rescue=make)
    assert r.ok and r.state == "whole", r
    lo, hi = fakes[-1].span()
    assert env.read_lib() == env.data[:lo] + b"\x5a" * (hi - lo) + env.data[hi:]
    assert len(_events(env, "promote_stub_rebuilt")) == 1


def test_a_patch_outside_the_stretch_with_its_original_byte_kept_is_accepted(env):
    reader, row = _dead_reader(env)
    tail_byte = row["size"] - 100
    fake = FakeRescue(extra=[(tail_byte, env.data[tail_byte] ^ 0xFF)], keep=True)
    r = env.promote(reader, urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole", r
    assert env.read_lib()[tail_byte] == env.data[tail_byte] ^ 0xFF
    # the record goes with the promote: the event says which stretches differ from the original besides the rebuilt one
    ev = json.loads(_events(env, "stitched")[0][1])
    assert ev["patched"] == [[tail_byte, tail_byte + (1 << 16)]]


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


def test_a_rebuild_that_gives_up_after_writing_keeps_the_chunks_fetched_and_fails_at_its_dead_chunk(env):
    row = st.get(env.db, ID)
    dead = row["head_len"] + 4 * MIB  # chunk 1: not where the remote part starts
    fake = FakeRescue(err=True)
    r = env.promote(FakeReader(env.data, corrupt_at=dead + 10), urgent=lambda: True, rescue=fake)
    assert not r.ok and r.state == "failed" and fake.abandoned and fake.taken == 1
    lines = _fill(env).split("\n")[:-1]
    # what was fetched stays listed (the next promote does not read it again); the dead chunk does not
    assert lines[-1] == f"failed {dead}" and str(dead) not in lines[:-1]
    assert set(lines[:-1]) <= {str(row["head_len"] + k * 4 * MIB) for k in range(12)}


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
    lines = _fill(env).split("\n")[:-1]
    assert lines[-1] == f"failed {row['head_len']}" and str(row["head_len"]) not in lines[:-1]  # the rebuilt chunk is not listed


def _fill_chunks(env):
    return {int(x) for x in _fill(env).split("\n") if x.isdigit()}


def _sync_gate(monkeypatch, wait):
    """The fill's sync thread calls `wait()` before the real fdatasync; the rebuild's own calls pass."""
    real = os.fdatasync

    def gated(fd):
        if threading.current_thread().name.startswith("promote-sync"):
            wait()
        return real(fd)
    monkeypatch.setattr(ops.os, "fdatasync", gated)


def test_a_chunk_is_seen_by_the_rebuild_before_its_sync_and_listed_only_after(env, monkeypatch):
    reader, row = _dead_reader(env)
    fake = FakeRescue()
    was = fake.pending
    fake.pending = lambda: was() or not fake.unsynced.is_set()  # as the real rebuild: pending until applied, so the loop reports again
    at = {}

    def wait():
        assert fake.unsynced.wait(10), "the rebuild was not told of a chunk before its sync"
        at.update(listed=_fill_chunks(env), local=set(fake.done), synced=set(fake.synced))
    _sync_gate(monkeypatch, wait)
    r = env.promote(reader, urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole", r
    pend = {row["head_len"] + k * 4 * MIB for k in at["local"] - at["synced"]}
    assert pend and not pend & at["listed"]  # local to the rebuild, in no fill line while the sync is out


def test_a_failed_sync_lists_no_chunk_and_stalls_the_promote_as_a_write_error(env, monkeypatch):
    reader, row = _dead_reader(env)

    def boom():
        raise OSError(5, "I/O error")
    _sync_gate(monkeypatch, boom)
    r = env.promote(reader, urgent=lambda: True, rescue=FakeRescue())
    assert not r.ok and r.state == "promoting"
    assert "promote_write_error" in [e["kind"] for e in st.events(env.db, ID)]
    assert _fill_chunks(env) <= {row["head_len"]}  # only the seam chunk, listed before any sync


def test_the_rebuild_giving_up_waits_for_the_sync_before_it_rewrites_the_fill_file(env, monkeypatch):
    row = st.get(env.db, ID)
    fake = FakeRescue(err=True)
    n = {"out": 0}
    lock = threading.Lock()
    real = os.fdatasync

    def slow(fd):
        if threading.current_thread().name.startswith("promote-sync"):
            with lock:
                n["out"] += 1
                n["peak"] = max(n.get("peak", 0), n["out"])
            time.sleep(0.2)
            real(fd)
            with lock:
                n["out"] -= 1
            return
        return real(fd)
    monkeypatch.setattr(ops.os, "fdatasync", slow)
    left = []
    real_abandon = fake.abandon
    fake.abandon = lambda: left.append(n["out"]) or real_abandon()
    dead = row["head_len"] + 4 * MIB
    r = env.promote(FakeReader(env.data, corrupt_at=dead + 10), urgent=lambda: True, rescue=fake)
    assert not r.ok and fake.abandoned and left == [0]
    assert n["peak"] >= 1  # a sync was under way when it gave up


def test_a_full_group_tells_the_rebuild_of_its_chunks_before_the_fill_waits_for_the_sync(env, monkeypatch):
    reader = FakeReader(env.data)
    fake = FakeRescue()
    monkeypatch.setattr(ops, "SYNC_GROUP_MAX", 2)
    first = []

    def wait():
        if first:
            return
        first.append(1)
        t = time.monotonic() + 5
        while len(fake.done - fake.synced) < 2 and time.monotonic() < t:
            time.sleep(0.02)
        assert len(fake.done - fake.synced) >= 2, "the fill waited for the sync without telling the rebuild of the group"
    _sync_gate(monkeypatch, wait)
    r = env.promote(reader, urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole", r


def test_a_stop_lists_the_chunks_written_before_it(big, monkeypatch):
    row, fake, stopped = st.get(big.db, ID), FakeRescue(), threading.Event()
    _sync_gate(monkeypatch, lambda: stopped.wait(10))  # the sync ends only after the stop was asked
    res = big.promote(FakeReader(big.data), urgent=lambda: True, rescue=fake,
                      stop=lambda: len(fake.done) >= 3 and (stopped.set() or True))
    assert res.reason == ops.STOPPED, res
    seen = {row["head_len"] + k * 4 * MIB for k in fake.done}
    listed = {int(x) for x in open(os.path.join(str(big.root / "manifests"), f"{ID}.fill")).read().split("\n") if x.isdigit()}
    assert seen and seen <= listed  # chunks written and unsynced at the stop are listed, not refetched


class _Late0(FakeReader):
    """chunk 0 reads wrong only after the others were read"""
    def __init__(self, data, row):
        super().__init__(data)
        self.row = row

    def read_range(self, remote_path, offset, length):
        if offset == self.row["head_len"]:
            time.sleep(0.4)
            b = bytearray(super().read_range(remote_path, offset, length))
            b[10] ^= 0xFF
            return bytes(b)
        return super().read_range(remote_path, offset, length)


def test_a_search_wait_does_not_tell_the_rebuild_a_chunk_is_synced_before_it_is_listed(env, monkeypatch):
    row = st.get(env.db, ID)
    calls = []

    class Holds(FakeRescue):
        def listable(self, k, done):
            return False  # no chunk is listed while the search is out

        def seen(self, done, synced=None):
            if sys._getframe(1).f_code.co_name == "take_search":
                calls.append((set(done), set(synced)))
            super().seen(done, synced)

    def search(*a, **kw):
        t = time.monotonic() + 8
        while len(calls) < 4 and time.monotonic() < t:
            time.sleep(0.05)
        return False, set()
    monkeypatch.setattr(ops, "_search", search)
    env.promote(_Late0(env.data, row), urgent=lambda: True, rescue=Holds())
    assert calls and not [s for _d, s in calls if s], calls[:1]  # none was listed: none may be reported as synced


def test_a_head_start_that_gives_way_pauses_like_an_unwatched_one_and_still_rebuilds(env):
    reader, _row = _dead_reader(env)
    fake, paused = FakeRescue(), []
    r = env.promote(reader, urgent=lambda: ops.GIVE_WAY, rescue=fake, pause=lambda: paused.append(1))
    assert r.ok and r.state == "whole", r
    assert paused and _events(env, "stitched")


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
    def pick(remote=None, skip=()):
        picks.append(remote)
        return BytesReader(os.urandom(SIZE)), remote or "/r/other.mkv"
    return ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=encoder,
                     plan=_plan, build=build, on_error=on_error)


def _net(fpath):
    """(chunk offsets listed, chunk offsets held) the way tierfs reads the fill file"""
    listed, held = set(), set()
    for ln in open(fpath).read().split("\n")[:-1]:
        w = ln.split()
        if len(w) == 2 and w[0] == "hold":
            held.add(int(w[1]))
        elif len(w) == 2 and w[0] == "open":
            held.discard(int(w[1]))
        elif len(w) == 1 and w[0].isdigit():
            listed.add(int(w[0]))
    return listed, held


def _avail(fpath, off):
    """may a reader take the chunk at off: listed and not held (tierfs's rule)"""
    listed, held = _net(fpath)
    return off in listed and off not in held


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
    lines = open(stub.fpath).read().split("\n")[:-1]
    assert sorted(int(x) for x in lines if x.isdigit()) == [KIB + 4 * KIB, KIB + 5 * KIB]  # chunks 4 and 5
    assert _net(stub.fpath)[1] == set()  # nothing is held at the end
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
    assert sorted(_net(stub.fpath)[0]) == [KIB + k * KIB for k in range(3, 8)]


def test_needed_answers_when_the_cues_are_not_loaded_yet(stub):
    r = _rescue(stub, [])
    try:
        r._cues = None
        assert r.needed() == [] and r._cues is None  # nothing lost: the file is not opened
        assert r.take(4)
        want = r.needed()
        r._cues = None  # a promote resumed from a record
        assert r.needed() == want and r._cues is not None
        r._cues = None

        def boom():
            raise OSError("unreadable")
        r._vcues = boom
        assert sorted(r.needed()) == sorted(want)  # no near-first order, but an answer
    finally:
        r.close()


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


def test_the_chunks_before_a_are_fetched_first_in_order(stub):
    r = _rescue(stub, [])
    try:
        assert r.take(4)
        assert r.needed() == [0, 1, 2, 3, 6, 7, 8, 9, 10, 11]  # before A ascending, then from B up
        with r._cv:
            r._near = lambda j: {2, 3}
        assert r.needed() == [2, 3, 6, 7, 8, 9, 10, 11, 1, 0]  # the far look-back last
    finally:
        r.close()


def test_a_retry_drops_the_early_fit_and_only_one_runs_at_a_time(stub, monkeypatch):
    gate, starts = threading.Event(), []
    monkeypatch.setattr(sx, "early_fit", lambda src, url, cA, A, pre=None: starts.append(A) or gate.wait(10))
    r = _rescue(stub, [])
    try:
        assert r.take(4)
        r.seen({0, 1, 2, 3})
        t = time.monotonic() + 10
        while not starts and time.monotonic() < t:
            time.sleep(0.02)
        with r._cv:
            j = r._jobs[0]
            r._jobs.append({**j, "state": "wait"})  # a second waiting stretch
            r._jobs[1].pop("fit_pre")
        r._early()
        time.sleep(0.1)
        assert len(starts) == 1  # the running one blocks any other
        with r._cv:
            del r._jobs[1]
            assert j.get("fit_pre") is not None
        r._again_state(j)
        assert "fit_pre" not in j
    finally:
        gate.set()
        r.close()


def _early_started(r, starts):
    t = time.monotonic() + 10
    while not starts and time.monotonic() < t:
        time.sleep(0.02)
    assert starts


def test_a_stretch_cut_again_or_widened_keeps_the_early_fit_it_began_at_the_same_a(stub, monkeypatch):
    gate, starts = threading.Event(), []
    monkeypatch.setattr(sx, "early_fit", lambda src, url, cA, A, pre=None: starts.append(A) or gate.wait(10))
    r = _rescue(stub, [])
    try:
        assert r.take(4)
        r.seen({0, 1, 2, 3})
        _early_started(r, starts)
        with r._cv:
            fit = r._jobs[0]["fit_pre"]
        with r._cv:
            j = r._jobs[0]
            j["state"] = "planning"
        assert r._widen(j)  # ends at the next cue: a new job from the same A
        with r._cv:
            assert r._jobs[0] is not j and r._jobs[0]["B"] > j["B"] and r._jobs[0]["fit_pre"] is fit
        assert r.take(11)  # and cut again around a new dead chunk: one stretch from the same A
        with r._cv:
            assert len(r._jobs) == 1 and r._jobs[0]["A"] == 5 * KIB and r._jobs[0]["fit_pre"] is fit
        r._early()
        time.sleep(0.1)
        assert starts == [5 * KIB]  # no second fit beside the first
    finally:
        gate.set()
        r.close()


def test_no_early_fit_when_all_the_stretch_needs_is_local_already(stub, monkeypatch):
    starts = []
    monkeypatch.setattr(sx, "early_fit", lambda src, url, cA, A, pre=None: starts.append(A))
    r = _rescue(stub, [])
    try:
        assert r.take(4)
        with r._cv:
            j = r._jobs[0]
            j["state"] = "wait"
            r._local = frozenset(range(14))  # not told: the worker stays where it is
        r._early()
        time.sleep(0.1)
        assert starts == [] and "fit_pre" not in j
    finally:
        r.close()


def test_the_donor_fit_starts_when_the_chunks_before_a_are_here_and_the_plan_gets_it(stub, monkeypatch):
    calls, got = [], []
    monkeypatch.setattr(sx, "early_fit", lambda src, url, cA, A, pre=None: calls.append((cA, A)) or ("early",))

    def plan(a, rep, work):
        got.append(a.fit_pre.result())
        got.append(a.fit_pre.aligned.is_set())  # find_offset never waits on a finished early fit
        return _plan(a, rep, work)
    r = _rescue(stub, [])
    r._plan = plan
    try:
        assert r.take(4)
        r.seen({0, 1, 2, 3})  # the chunks after B are still missing: no plan yet
        t = time.monotonic() + 10
        while not calls and time.monotonic() < t:
            time.sleep(0.02)
        assert calls == [(20.0, 5 * KIB)] and got == []
        r.seen(set(range(14)) - {4, 5})
        _wait(r)
    finally:
        r.close()
    assert calls == [(20.0, 5 * KIB)] and got == [("early",), True]


def test_an_early_fit_that_fails_still_lets_find_offset_go_on_to_its_own_read(stub, monkeypatch):
    def early(src, url, cA, A, pre=None):
        raise ValueError("a read failed before its alignment")
    monkeypatch.setattr(sx, "early_fit", early)
    got = []

    def plan(a, rep, work):
        got.append((a.fit_pre.result(), a.fit_pre.aligned.is_set()))
        return _plan(a, rep, work)
    r = _rescue(stub, [])
    r._plan = plan
    try:
        assert r.take(4)
        r.seen({0, 1, 2, 3})
        t = time.monotonic() + 10
        while not r._jobs[0].get("fit_pre") and time.monotonic() < t:
            time.sleep(0.02)
        r._jobs[0]["fit_pre"].result(10)
        r.seen(set(range(14)) - {4, 5})
        _wait(r)
    finally:
        r.close()
    assert got == [(None, True)]


@pytest.mark.parametrize("cut", [True, False])
def test_an_early_fit_refused_over_a_cut_read_is_not_handed_to_the_plan(stub, monkeypatch, cut):
    got = []
    refusal = sx.Refuse("its framing cannot be proved")

    def early(src, url, cA, A, pre=None):
        if cut:
            r._serve.pieces.bad[0] = time.monotonic()
        return ("key", refusal, {})
    monkeypatch.setattr(sx, "early_fit", early)

    def plan(a, rep, work):
        got.append(a.fit_pre.result())
        return _plan(a, rep, work)
    r = _rescue(stub, [])
    r._plan = plan
    try:
        assert r.take(4)
        r.seen({0, 1, 2, 3})
        t = time.monotonic() + 10
        while not r._jobs[0].get("fit_pre") and time.monotonic() < t:
            time.sleep(0.02)
        r._jobs[0]["fit_pre"].result(10)
        r.seen(set(range(14)) - {4, 5})
        _wait(r)
    finally:
        r.close()
    assert got == [None if cut else ("key", refusal, {})]


def test_a_plan_is_told_the_bytes_up_to_the_other_stretches(stub, monkeypatch):
    cues, frees = [(100 * k, KIB + 2 * KIB * k) for k in range(7)], {}
    monkeypatch.setattr(sx, "open_layout", lambda path: SimpleNamespace(vcues=lambda: cues, scale=1e9))

    def plan(a, rep, work):
        frees[a.at, a.to] = a.free
        return _plan(a, rep, work)
    r = _rescue(stub, [])
    r._plan = plan
    try:
        assert r.take(2) and r.take(10)
        r.seen(set(range(14)) - {2, 10})
        _wait(r)
    finally:
        r.close()
    assert frees == {(3 * KIB, 5 * KIB): (0, 11 * KIB), (11 * KIB, 13 * KIB): (5 * KIB, float("inf"))}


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


def test_a_stretch_already_applied_takes_no_slot_of_the_cap(stub, monkeypatch):
    cues = [(100 * k, KIB + 2 * KIB * k) for k in range(7)]
    monkeypatch.setattr(sx, "open_layout", lambda path: SimpleNamespace(vcues=lambda: cues, scale=1e9))
    monkeypatch.setattr(ls, "MAX_JOBS", 1)
    r = _rescue(stub, [])
    try:
        assert r.take(2) and not r.take(10)  # one is being rebuilt: the cap holds
        r._jobs[0]["state"] = "applied"
        assert r.take(10) and len(r._jobs) == 2
    finally:
        r.close()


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


def test_a_stretch_that_stands_takes_no_place_among_those_rebuilt_at_once(stub, monkeypatch):
    monkeypatch.setattr(ls, "MAX_JOBS", 1)
    monkeypatch.setattr(ls, "LOOK_BACK_S", 10.0)  # a stretch reads the two chunks before it: none here ties another
    monkeypatch.setattr(ls, "LOOK_AHEAD_S", 0.0)
    _write_record(stub, "/r/kept.mkv", [_record(stub, 5 * KIB, 7 * KIB, "applied")])
    r = _rescue(stub, [])
    try:
        assert r.take(10)  # the applied one, from an earlier run of the promote, is not counted
        assert not r.take(0)  # one more at once is still refused
    finally:
        r.close()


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


def test_a_rebuild_that_gave_up_owns_the_chunks_it_shares_with_the_original(stub, monkeypatch):
    # the fill keeps the lines of every chunk fetched but finished() | owned() (ops gave_up): a chunk at the
    # edge of the stretch holds rebuilt bytes abandon() does not put back, and must not stay listed
    half = KIB // 2
    cues = [(10 * k, KIB + half + 2 * KIB * k) for k in range(7)]  # cues mid-chunk: 1.5, 3.5, ... 13.5 x 4 KiB
    monkeypatch.setattr(sx, "open_layout", lambda path: SimpleNamespace(vcues=lambda: cues, scale=1e9))
    calls = []

    def build(S, c):
        calls.append(c)
        if len(calls) > 1:
            raise ls.RescueError("no way to make the second piece")
        return _build(S, c)
    r = _rescue(stub, [], build=build)
    try:
        assert r.take(4)  # the stretch is [3.5, 7.5) x 4 KiB: chunks 2 and 6 are shared with the original
        assert r.owned() == {3, 4, 5}
        r.seen(set(range(14)) - {4})
        assert _until(lambda: r.error() is not None)
        bad = r.finished() | r.owned()
    finally:
        assert r.abandon()
    got = open(stub.path, "rb").read()
    wrong = {k for k in range(14) if got[_off(k):_off(k + 1)] != stub.data[_off(k):_off(k + 1)]}
    assert wrong and wrong <= bad


def test_a_record_that_cannot_be_read_once_is_not_taken_for_no_record(stub, monkeypatch):
    """the record is the only copy of the original bytes under the patches: a read that fails once
    neither drops it (revert) nor lets a new rescue open its chunks and write over it"""
    A, B = 5 * KIB, 7 * KIB
    _write_record(stub, "/r/kept.mkv", [_record(stub, A, B, "building", undo=[(PATCH_AT, stub.data[PATCH_AT])])])
    with open(stub.fpath, "w") as f:
        f.write(f"hold {5 * KIB}\n")
    path, fail = os.path.join(ls.work_dir(stub.path, ID), ls.STATE), [True]

    def flaky(p, *a, **kw):
        if p == path and fail[0]:
            raise OSError(5, "Input/output error")
        return open(p, *a, **kw)
    monkeypatch.setattr(ls, "open", flaky, raising=False)
    with pytest.raises(OSError):
        ls.revert(stub.path, ID)
    with pytest.raises(OSError):
        _rescue(stub, [])
    fail[0] = False
    assert open(stub.fpath).read() == f"hold {5 * KIB}\n"  # the half-built chunk is still held
    assert ls.undo(stub.path, ID) == [(PATCH_AT, stub.data[PATCH_AT])]


def test_the_shared_gpu_is_looked_at_again_after_a_minute(monkeypatch):
    monkeypatch.setenv("TIERING_QSV", "1")
    monkeypatch.setattr(ls, "_ENC_CACHE", {})
    calls, t = [], [0.0]

    def run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=1 if len(calls) == 1 else 0)  # busy at first, free later

    def pick():
        return ls.pick_encoder("V_MPEGH/ISO/HEVC", run=run, now=lambda: t[0])
    assert pick() == ("libx265", ls.X265_LIVE_PRESET)
    t[0] = 30.0
    assert pick() == ("libx265", ls.X265_LIVE_PRESET) and len(calls) == 1
    t[0] = 61.0
    assert pick() == ("hevc_qsv", None) and len(calls) == 2


def test_prewarm_probes_once_and_a_pick_during_it_waits_for_its_answer(stub, monkeypatch):
    monkeypatch.setattr(ls, "_ENC_CACHE", {})
    monkeypatch.setenv("TIERING_QSV", "1")
    monkeypatch.setattr(sx, "open_layout", lambda path: SimpleNamespace(
        vtrack=1, tracks={1: {"codec": "V_MPEGH/ISO/HEVC"}}, f=SimpleNamespace(close=lambda: None)))
    gate, calls = threading.Event(), []
    real = ls._pick_locked

    def slow(codec, fam, hevc, run, now):
        def probe(cmd, **kw):
            calls.append(cmd[cmd.index("-c:v") + 1])
            gate.wait(5)
            return SimpleNamespace(returncode=0 if calls[-1] == "hevc_qsv" else 1)
        return real(codec, fam, hevc, probe, now)
    monkeypatch.setattr(ls, "_pick_locked", slow)
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, lambda *a: None)
    r.prewarm()
    for _ in range(200):
        if calls:
            break
        time.sleep(0.01)
    assert calls == ["hevc_qsv"]  # the prewarm's probe is out
    got = []
    t = threading.Thread(target=lambda: got.append(ls.pick_encoder("V_MPEGH/ISO/HEVC")))
    t.start()
    time.sleep(0.05)
    assert not got  # it waits for the prewarm, it does not probe beside it
    gate.set()
    t.join(5)
    assert got == [("hevc_qsv", None)] and calls == ["hevc_qsv"]
    calls.clear()
    ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, lambda *a: None, encoder=("libx264", "veryfast")).prewarm()
    time.sleep(0.05)
    assert not calls  # an encoder given: nothing to look at


def test_hevc_qsv_is_the_only_encoder_probed_and_only_when_switched_on(monkeypatch):
    def pick(qsv, ok):
        monkeypatch.setattr(ls, "_ENC_CACHE", {})
        monkeypatch.delenv("TIERING_QSV", raising=False)
        if qsv:
            monkeypatch.setenv("TIERING_QSV", "1")
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return SimpleNamespace(returncode=0 if any(e in cmd for e in ok) else 1)
        return ls.pick_encoder("V_MPEGH/ISO/HEVC", run=run, now=lambda: 0.0), calls
    got, calls = pick(False, ("hevc_qsv", "hevc_nvenc"))  # off: nothing is probed, a graphics card is never asked
    assert got == ("libx265", ls.X265_LIVE_PRESET) and calls == []
    got, calls = pick(True, ("hevc_qsv",))
    assert got == ("hevc_qsv", None) and len(calls) == 1 and "-init_hw_device" in calls[0]
    got, calls = pick(True, ("hevc_nvenc", "hevc_qsv"))  # a card that would open is never probed
    assert got == ("hevc_qsv", None) and not any("nvenc" in " ".join(c) for c in calls)
    assert pick(True, ())[0] == ("libx265", ls.X265_LIVE_PRESET)


def _card_only(monkeypatch, tmp_path):
    (tmp_path / "pci" / "0000:03:00.0").mkdir(parents=True)
    (tmp_path / "sys" / "renderD128").mkdir(parents=True)
    (tmp_path / "sys" / "renderD128" / "device").symlink_to(tmp_path / "pci" / "0000:03:00.0")
    monkeypatch.setattr(sx, "DRM_SYSFS", str(tmp_path / "sys"))
    monkeypatch.delenv("TIERING_QSV_DEVICE", raising=False)
    monkeypatch.setenv("TIERING_QSV", "1")
    monkeypatch.setenv("TIERING_CPU_ENCODE", "0")
    monkeypatch.setattr(ls, "_ENC_CACHE", {})


def test_without_the_built_in_chip_no_encoder_is_asked_and_the_error_names_the_chip(monkeypatch, tmp_path):
    _card_only(monkeypatch, tmp_path)
    asked = []
    with pytest.raises(ls._NoChip, match=r"no video rebuild is possible: .*built-in chip \(PCI 0000:00:02.0\)"):
        ls.pick_encoder("V_MPEGH/ISO/HEVC", run=lambda cmd, **kw: asked.append(cmd), now=lambda: 0.0)
    assert asked == []  # not even a probe reached the card


def test_a_rebuild_without_the_built_in_chip_ends_at_once_and_does_not_hold_the_viewer(stub, monkeypatch, tmp_path):
    _card_only(monkeypatch, tmp_path)
    monkeypatch.setattr(ls, "HOLD_PAUSES", (30.0,))  # a hold would last 30 s: the test waits 5
    monkeypatch.setattr(ls, "GIVE_UP_S", 3600.0)
    _hevc_layout(monkeypatch)
    looks, errs = [], []
    real = ls.pick_encoder
    monkeypatch.setattr(ls, "pick_encoder", lambda c: looks.append(c) or real(c))
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, _picker([]), plan=_plan, build=_build, on_error=errs.append)
    _run(r, 5.0)
    assert len(looks) == 1 and isinstance(r.error(), ls._NoChip) and len(errs) == 1


def test_a_live_avc_rebuild_asks_h264_qsv_only(monkeypatch):
    monkeypatch.setattr(ls, "_ENC_CACHE", {})
    monkeypatch.setenv("TIERING_QSV", "1")
    calls = []

    def run(cmd, **kw):
        calls.append(cmd[cmd.index("-c:v") + 1])
        return SimpleNamespace(returncode=0 if calls[-1] == "h264_qsv" else 1)
    assert ls.pick_encoder("V_MPEG4/ISO/AVC", run=run, now=lambda: 0.0) == ("h264_qsv", None)
    assert calls == ["h264_qsv"]


def test_a_live_av1_rebuild_asks_the_gpus_first_then_libsvtav1(monkeypatch):
    def pick(qsv, ok):
        monkeypatch.setattr(ls, "_ENC_CACHE", {})
        monkeypatch.setattr(ls, "_GPUS", {})
        monkeypatch.delenv("TIERING_QSV", raising=False)
        if qsv:
            monkeypatch.setenv("TIERING_QSV", "1")
        calls = []

        def run(cmd, **kw):
            calls.append(cmd[cmd.index("-c:v") + 1])
            return SimpleNamespace(returncode=0 if calls[-1] in ok else 1)
        return ls.pick_encoder("V_AV1", run=run, now=lambda: 0.0), calls, ls.open_gpus("V_AV1")
    assert pick(False, ("av1_qsv",)) == (("libsvtav1", None), [], ())  # its preset: stitch.av1_fit
    assert pick(True, ("av1_qsv",)) == (("av1_qsv", None), ["av1_qsv"], ("av1_qsv",))
    assert pick(True, ("av1_nvenc", "av1_qsv")) == (("av1_qsv", None), ["av1_qsv"], ("av1_qsv",))
    assert pick(True, ()) == (("libsvtav1", None), ["av1_qsv"], ())
    for picked in (("av1_qsv", None), ("libsvtav1", None)):
        assert ls.live_encoder("V_AV1", 1920, 1080, pick=lambda c: picked) == picked + (None,)


def test_a_live_hevc_rebuild_falls_back_to_qsv_when_libx265_cannot_keep_the_sps():
    assert ls.live_encoder("V_MPEGH/ISO/HEVC", 1920, 1080, pick=lambda c: ("hevc_qsv", None)) == (
        "libx265", "superfast", "hevc_qsv")
    assert ls.live_encoder("V_MPEGH/ISO/HEVC", 3840, 2160, pick=lambda c: ("hevc_qsv", None)) == (
        "libx265", "superfast", "hevc_qsv")
    assert ls.live_encoder("V_MPEGH/ISO/HEVC", 7680, 4320, pick=lambda c: ("hevc_qsv", None)) == ("hevc_qsv", None, None)


@pytest.mark.parametrize("codec,w,h,gpu,want", [
    ("V_MPEGH/ISO/HEVC", 1920, 1080, True, ("libx265", "superfast", "hevc_qsv")),  # keeps the SPS; GPU if not
    ("V_MPEGH/ISO/HEVC", 1920, 800, False, ("libx265", "superfast", None)),
    ("V_MPEGH/ISO/HEVC", 3840, 2160, True, ("libx265", "superfast", "hevc_qsv")),
    ("V_MPEGH/ISO/HEVC", 7680, 4320, True, ("hevc_qsv", None, None)),  # too slow on the CPU
    ("V_MPEGH/ISO/HEVC", 3840, 2160, False, ("libx265", "superfast", None)),
    ("V_MPEG4/ISO/AVC", 1920, 1080, True, ("h264_qsv", None, None)),
    ("V_MPEG4/ISO/AVC", 1920, 1080, False, ("libx264", "veryfast", None))])
def test_a_live_hevc_rebuild_up_to_1080p_is_encoded_to_keep_the_original_sps(codec, w, h, gpu, want):
    hevc = codec == "V_MPEGH/ISO/HEVC"
    picked = (("hevc_qsv" if hevc else "h264_qsv"), None) if gpu else \
        (("libx265", ls.X265_LIVE_PRESET) if hevc else ("libx264", "veryfast"))
    assert ls.live_encoder(codec, w, h, pick=lambda c: picked) == want


@pytest.mark.parametrize("enc,fails,ok", [(("hevc_qsv", None), 2, True), (("hevc_qsv", None), 3, True),
                                          (("hevc_qsv", None), 6, True), (("hevc_qsv", None), 99, False),
                                          (("libx265", "veryfast"), 1, True), (("libx265", "veryfast"), 3, True),
                                          (("libx265", "veryfast"), 99, False)])
def test_a_failed_encode_is_tried_again_until_no_release_is_left(stub, monkeypatch, enc, fails, ok):
    monkeypatch.setattr(ls, "GPU_WAIT_S", 0.01)
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.01, 0.01))
    monkeypatch.setattr(ls, "GIVE_UP_S", 3600.0)
    monkeypatch.setattr(ls, "HOLD_PAUSES", (0.01,))
    n = [0]

    def build(S, c):
        n[0] += 1
        if n[0] <= fails:
            if n[0] == 7:  # the time limit passes at the seventh failure, however slow the machine is
                ls.GIVE_UP_S = 0.0
            raise sx.ToolError("ffmpeg failed: no free encode session")
        return _build(S, c)
    told = []
    r = _rescue(stub, [], encoder=enc, build=build, on_error=told.append)
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        t = time.monotonic() + 60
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


# ---- readers never see a chunk of a stretch before its rebuilt bytes are final

def _half_chunk_cues(monkeypatch):
    """cues half a chunk into every second chunk: the stretch [A, B) = [4.5, 6.5) x 4 KiB starts and ends
    inside chunks 3 and 5, which the fill lists with the original's bytes as ordinary chunks"""
    cues = [(10 * k, KIB // 2 + 2 * KIB * k) for k in range(8)]
    monkeypatch.setattr(sx, "open_layout", lambda path: SimpleNamespace(vcues=lambda: cues, scale=1e9))


def _off(k):
    return KIB + k * KIB


def test_a_reader_at_a_chunk_of_a_pending_stretch_gets_only_rebuilt_bytes(stub, monkeypatch):
    _half_chunk_cues(monkeypatch)
    A, B = KIB // 2 + 4 * KIB, KIB // 2 + 6 * KIB
    with open(stub.fpath, "w") as f:  # the fill got to the chunks beside the stretch before the dead one
        f.write(f"{_off(3)}\n{_off(5)}\n")
    go, built0 = threading.Event(), threading.Event()

    def build(S, c):
        if c == 1:
            built0.set()  # the first piece is written and listed before this
        go.wait(10)
        return _build(S, c)
    got = {}

    def reader(k):  # a stream, a download or a converted download that is at the fill front
        t = time.monotonic() + 10
        while not _avail(stub.fpath, _off(k)) and time.monotonic() < t:
            time.sleep(0.005)
        got[k] = (open(stub.path, "rb").read()[_off(k):_off(k) + KIB], _avail(stub.fpath, _off(k)))
    r = _rescue(stub, [], build=build)
    try:
        assert r.take(4)
        # the dead chunk's stretch holds the listed chunk 3 and 5 too: a read of them waits
        assert not _avail(stub.fpath, _off(3)) and not _avail(stub.fpath, _off(5))
        ths = [threading.Thread(target=reader, args=(k,)) for k in (3, 4, 5)]
        for t in ths:
            t.start()
        r.seen(set(range(14)) - {4})
        time.sleep(0.3)
        assert got == {}  # nothing of the stretch was rebuilt yet: every reader still waits
        go.set()
        for t in ths:
            t.join(10)
        _wait(r)
    finally:
        go.set()
        r.close()
    orig = stub.data
    # chunk 3 holds the original up to A and the rebuilt bytes from A: never the original's bytes after A
    assert got[3][0] == orig[_off(3):A] + b"\xaa" * (_off(4) - A)
    assert got[4][0] == b"\xaa" * KIB
    assert got[5][0] == b"\xaa" * (B - _off(5)) + orig[B:_off(6)]
    assert all(v[1] for v in got.values())
    assert _net(stub.fpath)[1] == set()  # all released at the end


def test_the_chunk_of_the_stretch_end_is_released_only_after_its_part_is_rebuilt(stub, monkeypatch):
    _half_chunk_cues(monkeypatch)
    with open(stub.fpath, "w") as f:
        f.write(f"{_off(3)}\n{_off(5)}\n")
    built0, go = threading.Event(), threading.Event()

    def build(S, c):
        if c == 1:
            built0.set()
            go.wait(10)
        return _build(S, c)
    r = _rescue(stub, [], build=build)
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        assert built0.wait(10)  # piece 0 is written: it ends inside chunk 4
        assert _avail(stub.fpath, _off(3))  # the chunk at A has all of its part of the stretch
        assert not _avail(stub.fpath, _off(4)) and not _avail(stub.fpath, _off(5))
        go.set()
        _wait(r)
    finally:
        go.set()
        r.close()
    assert _avail(stub.fpath, _off(4)) and _avail(stub.fpath, _off(5))


def test_the_chunk_of_the_late_patches_is_released_after_the_patches(stub, monkeypatch):
    # the picture at B is patched after the last piece: the chunk it lies in stays held until then
    late = _off(7)  # a middle chunk beyond the stretch, listed by the fill before the rebuild
    with open(stub.fpath, "w") as f:
        f.write(f"{late}\n")
    seen = []
    monkeypatch.setattr(sx, "end_patches", lambda S, index: ([(late + 5, 0x77)], [], {"ok": 1}))
    monkeypatch.setattr(ls.Rescue, "_late", lambda self, S, job: {7})
    real = sx.write_patches

    def spy(path, patches):
        seen.append(_avail(stub.fpath, late))  # a reader at the chunk during the patch
        return real(path, patches)
    monkeypatch.setattr(sx, "write_patches", spy)
    r = _rescue(stub, [])
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    assert seen == [False]
    assert _avail(stub.fpath, late) and open(stub.path, "rb").read()[late + 5] == 0x77


@pytest.mark.parametrize("waits", [None, 4])  # 4: the download waited for the first piece of the stretch, as it does
def test_a_cue_patch_in_the_local_tail_holds_the_stretch_end_until_it_is_written(stub, monkeypatch, waits):
    # 2178: a download right behind the rebuild read the tail's cues before their patch (the tail is
    # never held), so its copy differed from the file. The stretch's last chunk now waits for the patch.
    at = SIZE - 100  # in the local tail
    ref = {"pos": 5 * KIB, "pos_at": at, "pos_len": 1, "rel_at": None, "rel_len": 0}
    monkeypatch.setattr(sx, "end_patches", lambda S, index: ([], [(at, 0x77)], {"ok": 1}))
    monkeypatch.setattr(sx, "chunk_span", lambda S, c: S.chunks[c])

    def plan(a, rep, work):
        S = _plan(a, rep, work)
        S.copy_video, S.orig = True, SimpleNamespace(cues_crc=None, cue_refs=[ref], seg=0)
        return S
    seen = []
    real = sx.write_patches

    def spy(path, patches):
        seen.append(_avail(stub.fpath, _off(5)))  # a reader at the stretch's last chunk during the patch
        return real(path, patches)
    monkeypatch.setattr(sx, "write_patches", spy)
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14,
                  lambda remote=None, skip=(): (BytesReader(os.urandom(SIZE)), remote or "/r/other.mkv"),
                  encoder=("libx264", "veryfast"), plan=plan, build=_build, want=waits and (lambda: _off(waits)))
    try:
        assert r.take(4)  # the stretch [5, 7) x 4 KiB: chunks 4 and 5
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    assert seen == [False]
    assert _avail(stub.fpath, _off(5)) and open(stub.path, "rb").read()[at] == 0x77


def test_a_viewer_who_came_in_behind_the_start_passes_the_end_before_the_pieces_behind_them_are_built(stub, monkeypatch):
    # 12-31 f3e: the picture stopped 31 s at B, for eight pieces the viewer had never been near
    at, B = SIZE - 100, 7 * KIB  # a cue in the local tail; the picture at B lies in chunk 6
    ref = {"pos": 5 * KIB, "pos_at": at, "pos_len": 1, "rel_at": None, "rel_len": 0}
    monkeypatch.setattr(sx, "end_patches", lambda S, index: (sx.b_patches(S), [(at, stub.data[at] ^ 1)], {"ok": 1}))
    built, go = [], threading.Event()

    def plan(a, rep, work):
        S = _plan(a, rep, work)
        S.copy_video, S.bpatch, S.nxt, S.after_v = False, [(3, 0x55)], (B, B + 64), [(0, stub.data[B:B + 16])]
        S.orig = SimpleNamespace(cues_crc=None, cue_refs=[ref], seg=0, _read=lambda pos, n: stub.data[pos:pos + n])
        return S

    def build(S, c):
        built.append(c)
        if c == 0:
            go.wait(10)
        return _build(S, c)
    monkeypatch.setattr(sx, "chunk_span", lambda S, c: S.chunks[c])
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14,
                  lambda remote=None, skip=(): (BytesReader(os.urandom(SIZE)), remote or "/r/other.mkv"),
                  encoder=("libx264", "veryfast"), plan=plan, build=build, want=lambda: _off(5))
    with open(stub.fpath, "w") as f:
        f.write(f"{_off(6)}\n")  # the fill listed the chunk after the stretch
    try:
        assert r.take(4)  # [5, 7) x 4 KiB: chunks 4 and 5; the viewer waits in chunk 5, the second piece
        r.seen(set(range(14)) - {4})
        t = time.monotonic() + 10
        while built != [1, 0] and time.monotonic() < t:
            time.sleep(0.01)
        assert built == [1, 0]
        assert _avail(stub.fpath, _off(5)) and _avail(stub.fpath, _off(6))  # through B and on, while piece 0 is built
        data = open(stub.path, "rb").read()
        assert data[B + 3] == 0x55 and data[at] == stub.data[at] and not _avail(stub.fpath, _off(4))
        go.set()
        _wait(r)
    finally:
        go.set()
        r.close()
    assert open(stub.path, "rb").read()[at] == stub.data[at] ^ 1 and _avail(stub.fpath, _off(4))


def test_a_retry_holds_the_picture_at_the_end_again_before_its_original_bytes_go_back(stub, monkeypatch):
    # the piece before B is built and read, the one behind the viewer fails: B's chunk was let go with its patch
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.01, 0.01))
    B, orig = 7 * KIB, open(stub.path, "rb").read()[7 * KIB + 3]
    built, go, back, late = [], threading.Event(), [], []
    write = sx.write_patches

    def write_patches(path, patches):
        if (B + 3, orig) in [tuple(x) for x in patches]:
            back.append(_avail(stub.fpath, _off(6)))
        return write(path, patches)
    monkeypatch.setattr(sx, "write_patches", write_patches)
    monkeypatch.setattr(sx, "end_patches", lambda S, index: (sx.b_patches(S), [], {"ok": 1}))
    monkeypatch.setattr(sx, "chunk_span", lambda S, c: S.chunks[c])

    def plan(a, rep, work):
        S = _plan(a, rep, work)
        S.copy_video, S.bpatch, S.nxt, S.after_v = False, [(3, orig ^ 1)], (B, B + 64), [(0, stub.data[B:B + 16])]
        S.orig = SimpleNamespace(cues_crc=None, cue_refs=[], seg=0, _read=lambda pos, n: stub.data[pos:pos + n])
        return S

    def build(S, c):
        built.append(c)
        if built == [1, 0]:
            late.append(json.load(open(os.path.join(ls.work_dir(stub.path, ID), ls.STATE)))["jobs"][0]["late"])
            raise OSError("a read of the release failed")  # no encode fault, which would be tried again in place
        if c == 0:
            go.wait(10)
        return _build(S, c)
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14,
                  lambda remote=None, skip=(): (BytesReader(os.urandom(SIZE)), remote or "/r/other.mkv"),
                  encoder=("libx264", "veryfast"), plan=plan, build=build, want=lambda: _off(5))
    with open(stub.fpath, "w") as f:
        f.write(f"{_off(6)}\n")
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        t = time.monotonic() + 10
        while built != [1, 0, 0] and time.monotonic() < t:
            time.sleep(0.01)
        assert built == [1, 0, 0] and back == [False]  # held when the bytes went back
        assert late == [[6]]  # and a restart in the middle finds it in the record, to hold it before its own undo
        assert open(stub.path, "rb").read()[B + 3] == orig ^ 1 and _avail(stub.fpath, _off(6))  # patched, so open again
        go.set()
        _wait(r)
    finally:
        go.set()
        r.close()
    assert open(stub.path, "rb").read()[B + 3] == orig ^ 1 and _avail(stub.fpath, _off(6)) and _avail(stub.fpath, _off(4))


def test_a_restart_holds_the_chunks_of_a_stretch_still_to_rebuild_and_opens_stale_holds(stub):
    A, B = 5 * KIB, 7 * KIB
    _write_record(stub, "/r/kept.mkv", [_record(stub, A, B, "building")])
    with open(stub.fpath, "w") as f:  # a hold of a stretch that was lost with the old runner
        f.write(f"{_off(9)}\n{_off(4)}\nhold {_off(9)}\n")
    r = _rescue(stub, [])
    try:
        listed, held = _net(stub.fpath)
        assert held == {_off(4), _off(5)}  # the resumed stretch's chunks, the stale one is open
    finally:
        r.close()


def test_the_lines_of_an_applied_stretch_lost_with_a_power_cut_are_written_again(stub):
    A, B = 5 * KIB, 7 * KIB
    _write_record(stub, "/r/kept.mkv", [_record(stub, A, B, "applied")])
    r = _rescue(stub, [])
    try:
        assert _net(stub.fpath) == ({_off(4), _off(5)}, set())
    finally:
        r.close()


def test_abandon_with_nothing_rebuilt_gives_the_held_chunks_back(stub):
    r = _rescue(stub, [])
    try:
        assert r.take(4)
        assert _net(stub.fpath)[1] == {_off(4), _off(5)}
        r.close()
        assert not r.abandon()  # no record: nothing was written
        assert _net(stub.fpath)[1] == set()
    finally:
        r.close()


def test_a_chunk_is_listable_only_once_the_chunks_through_the_next_cue_are_verified(stub):
    r = _rescue(stub, [])
    try:
        # cues at 1, 3, 5, ... x 4 KiB: chunk 2 ends at 4 x 4 KiB, the next cue is at 5: chunk 4
        assert not r.listable(2, {2}) and not r.listable(2, {2, 3})
        assert r.listable(2, {2, 3, 4})
        assert r.listable(13, {13})  # the last chunk: no cue after it
        # cue_next is the same rule, for tierfs
        got = base64.b64decode(sx.cue_keys(stub.path, r.start, r.cs, r.end)["cue_next"])
        assert len(got) == r.n and len(set(got)) > 1
        for k, ahead in enumerate(got):
            assert r.listable(k, set(range(k, k + ahead + 1)))
            assert ahead == 0 or not r.listable(k, set(range(k, k + ahead)))
    finally:
        r.close()


# ---- the GPU, the order of the pieces and the reads of the replacement

def test_a_gpu_that_cannot_encode_hands_the_stretch_to_the_cpu_encoder(stub, monkeypatch):
    monkeypatch.setattr(ls, "GPU_WAIT_S", 0.01)
    encs = []

    def plan(a, rep, work):
        encs.append(a.video_encoder)
        S = _plan(a, rep, work)
        S.enc = a.video_encoder
        return S

    def build(S, c):
        if S.enc.endswith("_qsv"):
            raise sx.ToolError("ffmpeg failed: no encode session")
        return _build(S, c)

    def pick(remote=None):
        return BytesReader(os.urandom(SIZE)), "/r/other.mkv"
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=("hevc_qsv", None), plan=plan, build=build)
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    assert encs == ["hevc_qsv", "libx265"]  # planned again for the CPU, every piece anew
    assert ls.applied(stub.path, ID) == [(5 * KIB, 7 * KIB)]
    assert open(stub.path, "rb").read()[5 * KIB:7 * KIB] == b"\xaa" * (2 * KIB)
    assert _net(stub.fpath)[1] == set()


def test_a_live_hevc_rebuild_plans_for_libx265_and_names_the_gpu_for_a_stretch_with_its_own_sps(stub, monkeypatch):
    prev = sx.open_layout

    def lay(path):
        m = prev(path)
        m.tracks, m.vtrack, m.f = {1: {"codec": ls.HEVC, "w": 1920, "h": 1080}}, 1, SimpleNamespace(close=lambda: None)
        return m
    monkeypatch.setattr(sx, "open_layout", lay)
    monkeypatch.setattr(ls, "pick_encoder", lambda codec: ("hevc_qsv", None))
    asked = []

    def plan(a, rep, work):
        asked.append((a.video_encoder, a.video_preset, a.video_unshared))
        S = _plan(a, rep, work)
        S.enc = a.video_unshared  # the probe found the SPS cannot be kept: the plan took the GPU
        return S

    def pick(remote=None):
        return BytesReader(os.urandom(SIZE)), "/r/other.mkv"
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, plan=plan, build=_build)
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    assert asked == [("libx265", ls.X265_LIVE_PRESET, "hevc_qsv")]
    assert [x["encoder"] for x in r.report] == ["hevc_qsv"]


def test_the_piece_a_viewer_waits_at_is_built_first_and_the_wish_is_read_again(stub, monkeypatch):
    monkeypatch.setattr(sx, "chunk_span", lambda S, c: S.chunks[c])
    order, wish = [], [6 * KIB + 100]  # in the second piece of [5, 7) x 4 KiB

    def build(S, c):
        order.append(c)
        wish[0] = 5 * KIB  # the viewer seeks back to the start of the stretch
        return _build(S, c)

    def pick(remote=None):
        return BytesReader(os.urandom(SIZE)), "/r/other.mkv"
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=("libx264", "veryfast"),
                  plan=_plan, build=build, want=lambda: wish[0])
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    assert order == [1, 0]


def test_a_cut_read_of_the_replacement_is_read_again_before_the_answer_is_cut(tmp_path, monkeypatch):
    monkeypatch.setattr(ls, "SERVE_PIECE", 64 * 1024)
    monkeypatch.setattr(ls, "FETCH_PAUSES", (0.0, 0.0))
    data = os.urandom(3 * 64 * 1024)

    class Flaky(CountingReader):
        def read_range(self, remote, off, n):
            super().read_range(remote, off, n)
            if len(self.calls) == 1:
                raise TimeoutError("one read timed out")
            if len(self.calls) == 2:
                return b"\0" * n  # AltMount zero-fills what it did not fetch in time
            return self.data[off:off + n]
    rd = Flaky(data)
    p = ls._Pieces(rd, "r", len(data), str(tmp_path / "part"))
    try:
        assert p.piece(0) == data[:64 * 1024]
        assert len(rd.calls) >= 3 and 0 not in p.bad
    finally:
        p.close()


def test_the_cache_is_not_kept_beyond_the_free_space_the_fill_still_needs(tmp_path, monkeypatch):
    monkeypatch.setattr(ls, "SERVE_PIECE", 64 * 1024)
    data = os.urandom(4 * 64 * 1024)
    rd = CountingReader(data)
    p = ls._Pieces(rd, "r", len(data), str(tmp_path / "part"), floor=lambda: [(str(tmp_path), 1 << 60)])  # more than any disk
    try:
        assert p.piece(0) == data[:64 * 1024]  # still served
        p.pool.shutdown(wait=True)
        assert p.kept == 0 and not p.have and rd.calls == [0]  # not kept, nothing read ahead to be thrown away
    finally:
        p.close()


# ---- the fill loop

class LagRescue(FakeRescue):
    """a rescue whose listable() holds a chunk until the next one is verified"""

    def __call__(self, row, stub, fpath, cs, n, want):
        self.n = n
        return super().__call__(row, stub, fpath, cs, n, want)

    def listable(self, k, done):
        return k + 1 >= self.n or k + 1 in done


def test_the_fill_lists_a_chunk_only_after_the_chunks_the_rescue_waits_for(env):
    row = st.get(env.db, ID)
    fill = ops.fill_path(str(env.root / "manifests"), ID)
    cs = 4 * MIB
    snap = {}

    class Spy(FakeReader):
        def read_range(self, remote_path, offset, length):
            if offset == row["head_len"] + cs:  # chunk 1 is asked for: chunk 0 is verified, not listed
                with open(fill, "rb") as f:
                    snap["lines"] = f.read().split()
            return super().read_range(remote_path, offset, length)
    r = env.promote(Spy(env.data), urgent=lambda: False, rescue=LagRescue())
    assert r.ok
    assert str(row["head_len"]).encode() not in snap["lines"]


class WideRescue(FakeRescue):
    """takes chunk 0 and owns chunk 1 too (the stretch widened over its neighbour)"""

    def __init__(self):
        super().__init__()
        self.taken_ev = threading.Event()

    def span(self):
        lo, hi = super().span()
        return lo, min(hi + self.cs, self.row["size"] - self.row["tail_len"])

    def take(self, idx, rest=False, more=()):
        self.taken_ev.set()
        return super().take(idx)

    def owned(self):
        return ({self.taken, self.taken + 1} if self.taken is not None and not self.wrote else set())

    def finished(self):
        out = super().finished()
        return out | {self.taken + 1} if self.wrote else out


def test_a_fetch_error_on_a_chunk_the_rescue_owns_does_not_end_the_promote(env):
    row = st.get(env.db, ID)
    fake = WideRescue()

    class Down(FakeReader):
        def read_range(self, remote_path, offset, length):
            if offset == row["head_len"] + 4 * MIB:  # the neighbour: its error comes after the take
                fake.taken_ev.wait(10)
                raise ConnectionError("articles missing")
            return super().read_range(remote_path, offset, length)
    r = env.promote(Down(env.data, corrupt_at=row["head_len"] + 10), urgent=lambda: True, rescue=fake)
    assert fake.taken == 0 and r.ok and r.state == "whole", r


def test_the_fill_reads_what_the_rescue_owns_before_what_it_has_finished(env):
    calls = []

    class Spy(FakeRescue):
        def owned(self):
            calls.append("owned")
            return super().owned()

        def finished(self):
            calls.append("finished")
            return super().finished()
    env.promote(FakeReader(env.data), urgent=lambda: False, rescue=Spy())
    # a chunk listed between the two reads is in both sets, never in neither
    assert calls[:2] == ["owned", "finished"]


def test_a_promote_with_a_rescue_needs_no_room_for_a_rebuild_up_front(env, monkeypatch):
    # room for the fill and its margin, not for ls.WORK_MARGIN: a promote that never rebuilds
    # must not stall on a fullish disk (it did on every disk under 2 GiB spare, CI's included)
    row = st.get(env.db, ID)
    total = 1 << 40
    todo_bytes = row["size"]

    def du(path):
        return SimpleNamespace(total=total, used=0, free=todo_bytes + ops.RESTORE_SPACE_MARGIN + 1024)
    monkeypatch.setattr(ops.shutil, "disk_usage", du)
    assert todo_bytes + ops.RESTORE_SPACE_MARGIN + 1024 < todo_bytes + ops.RESTORE_SPACE_MARGIN + ls.WORK_MARGIN
    assert env.promote(FakeReader(env.data), urgent=lambda: False, rescue=FakeRescue()).ok


# ---- what a stretch whose rebuild failed tries next (it never just stops there)

def _picker(picks):
    def pick(remote=None, skip=()):
        picks.append(list(skip))
        return BytesReader(os.urandom(SIZE)), f"/r/other{len(picks)}.mkv"
    return pick


def _repl_plan(a, rep, work):
    S = _plan(a, rep, work)
    S.repl = a.repl
    return S


def _run(r, s=10.0):
    """take the stretch and let the rescue finish; the caller checks how it ended"""
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        t = time.monotonic() + s
        while r.pending() and time.monotonic() < t:
            time.sleep(0.02)
        assert not r.pending()
    finally:
        r.close()


def test_a_release_whose_plan_does_not_fit_gives_way_to_the_next(stub):
    picks, told, n = [], [], [0]

    def plan(a, rep, work):
        n[0] += 1
        if n[0] == 1:
            raise sx.Refuse("replacement does not line up after the gap (900 ms, confidence 0.80): other cut or speed")
        return _plan(a, rep, work)
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, _picker(picks), encoder=("libx264", "veryfast"),
                  plan=plan, build=_build, on_error=told.append)
    _run(r)
    assert r.error() is None and not told and picks == [[], ["/r/other1.mkv"]]
    assert ls.applied(stub.path, ID) == [(5 * KIB, 7 * KIB)]
    assert open(stub.path, "rb").read()[5 * KIB:7 * KIB] == b"\xaa" * (2 * KIB)


def test_a_refusal_of_the_original_itself_tries_no_other_release(stub):
    picks, told = [], []

    def plan(a, rep, work):
        raise sx.OrigRefuse("the frames around the gap do not follow one constant rate")
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, _picker(picks), encoder=("libx264", "veryfast"),
                  plan=plan, build=_build, on_error=told.append)
    _run(r)
    assert isinstance(r.error(), sx.OrigRefuse) and picks == [[]] and told == [r.error()]


def test_a_file_that_needs_a_cpu_encode_is_not_held_for_the_host(stub):
    # its codec has no GPU encoder and CPU encodes are off: it was held like a busy GPU, up to GIVE_UP_S,
    # with the viewer waiting at the stretch for something no wait changes
    picks, told = [], []

    def plan(a, rep, work):
        raise sx.OrigRefuse(sx.CPU_OFF)
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, _picker(picks), encoder=("libx264", "veryfast"),
                  plan=plan, build=_build, on_error=told.append)
    _run(r)  # held, it would still be pending here
    assert isinstance(r.error(), sx.OrigRefuse) and picks == [[]] and told == [r.error()]


def test_a_piece_that_failed_is_built_again_and_the_pieces_built_stay(stub, monkeypatch):
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.01, 0.01))
    picks, order = [], []

    def build(S, c):
        order.append(c)
        if order == [0, 1]:
            raise OSError("a read of the replacement failed")
        return _build(S, c)
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, _picker(picks), encoder=("libx264", "veryfast"),
                  plan=_plan, build=build)
    _run(r)
    assert r.error() is None and order == [0, 1, 1] and picks == [[]]  # the same release, piece 0 kept
    assert ls.applied(stub.path, ID) == [(5 * KIB, 7 * KIB)]
    assert _net(stub.fpath)[1] == set()  # nothing left held


def test_a_piece_the_release_cannot_fit_is_built_from_the_next_and_the_first_pieces_stay(stub):
    picks, calls = [], []

    def build(S, c):
        calls.append((S.repl, c))
        if len(calls) == 2:
            raise sx.Refuse("interval 3 needs 900 bytes, has 800")
        return _build(S, c)
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, _picker(picks), encoder=("libx264", "veryfast"),
                  plan=_repl_plan, build=build)
    _run(r)
    assert r.error() is None and picks == [[], ["/r/other1.mkv"]]
    (u1, c0), (u1b, c1), (u2, c1b) = calls
    assert (c0, c1, c1b) == (0, 1, 1) and u1 == u1b != u2  # piece 0 of the first release stays
    assert ls.applied(stub.path, ID) == [(5 * KIB, 7 * KIB)]


def test_the_error_stands_only_after_the_time_limit_not_a_count_of_releases(stub, monkeypatch):
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.01, 0.01))
    monkeypatch.setattr(ls, "GIVE_UP_S", 3600.0)
    monkeypatch.setattr(ls, "HOLD_PAUSES", (0.01,))
    monkeypatch.setattr(ls, "GPU_TRIES", 1)
    picks, told = [], []
    pick = _picker(picks)

    def until_six(remote=None, skip=()):  # the limit passes at the sixth pick, however slow the machine is
        if len(picks) == 5:
            ls.GIVE_UP_S = 0.0
        return pick(remote, skip)

    def build(S, c):
        raise sx.ToolError("ffmpeg failed")
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, until_six, encoder=("libx264", "veryfast"),
                  plan=_plan, build=build, on_error=told.append)
    _run(r, 60.0)
    assert isinstance(r.error(), sx.ToolError) and told == [r.error()]
    assert len(picks) == 6 and picks[:2] == [[], ["/r/other1.mkv"]]  # more than the old cap of releases
    assert len(r.failures) <= ls.FAILURES_KEPT
    assert not ls.applied(stub.path, ID)


def _fails_second_piece(calls):
    def build(S, c):
        calls.append(c)
        if len(calls) == 2:
            raise sx.Refuse("interval 3 needs 900 bytes, has 800")
        return _build(S, c)
    return build


def test_the_next_release_encodes_the_rest_when_the_pieces_kept_were_encoded(stub):
    # a copied rest beside an encoded piece leaves the picture at B unpatched: the next plan is told
    asked, calls = [], []

    def plan(a, rep, work):
        asked.append(a.video_copy)
        S = _repl_plan(a, rep, work)
        S.copy_video = False
        return S
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, _picker([]), encoder=("libx264", "veryfast"),
                  plan=plan, build=_fails_second_piece(calls))
    _run(r)
    assert r.error() is None and asked == [True, False] and calls == [0, 1, 1]


def test_a_plan_that_copies_beside_encoded_pieces_gives_way_to_the_next_release(stub):
    picks, asked, calls = [], [], []

    def plan(a, rep, work):
        asked.append(a.video_copy)
        S = _repl_plan(a, rep, work)
        S.copy_video = len(asked) == 2  # the second release's plan copies the picture anyway
        return S
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, _picker(picks), encoder=("libx264", "veryfast"),
                  plan=plan, build=_fails_second_piece(calls))
    _run(r)
    assert r.error() is None and asked == [True, False, False] and calls == [0, 1, 1]
    assert picks == [[], ["/r/other1.mkv"], ["/r/other1.mkv", "/r/other2.mkv"]]
    assert ls.applied(stub.path, ID) == [(5 * KIB, 7 * KIB)]


def test_a_late_chunk_only_an_earlier_try_patched_is_released(stub, monkeypatch):
    with open(stub.fpath, "w") as f:  # middle chunks beyond the stretch, listed by the fill
        f.write(f"{_off(7)}\n{_off(8)}\n")
    n = [0]

    def late(self, S, job):
        n[0] += 1
        return {7} if n[0] == 1 else {8}  # the first release's patch at B lands in 7, the next one's in 8
    monkeypatch.setattr(ls.Rescue, "_late", late)
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, _picker([]), encoder=("libx264", "veryfast"),
                  plan=_repl_plan, build=_fails_second_piece([]))
    _run(r)
    assert r.error() is None and n[0] >= 2
    assert _net(stub.fpath)[1] == set()  # 7 is not left held
    assert _avail(stub.fpath, _off(7)) and _avail(stub.fpath, _off(8))


def test_a_pick_that_failed_takes_no_turn_of_a_release(stub, monkeypatch):
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.01, 0.01))
    picks = []

    def pick(remote=None, skip=()):
        picks.append(list(skip))
        if len(picks) <= 3:
            raise OSError("the indexer did not answer")
        return BytesReader(os.urandom(SIZE)), "/r/ok.mkv"
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=("libx264", "veryfast"),
                  plan=_plan, build=_build)
    _run(r)
    assert r.error() is None and picks == [[], [], [], []] and r._tried == []
    assert ls.applied(stub.path, ID) == [(5 * KIB, 7 * KIB)]


def test_a_pick_that_keeps_failing_stands_after_pick_tries(stub, monkeypatch):
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.01, 0.01))
    monkeypatch.setattr(ls, "PICK_TRIES", 2)
    picks, told = [], []

    def pick(remote=None, skip=()):
        picks.append(list(skip))
        raise OSError("the indexer did not answer")
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=("libx264", "veryfast"),
                  plan=_plan, build=_build, on_error=told.append)
    _run(r)
    assert isinstance(r.error(), OSError) and told == [r.error()]
    assert len(picks) == ls.PICK_TRIES * (1 + len(ls.RETRY_PAUSES)) and r._tried == []


def test_a_pick_that_finds_no_release_now_is_asked_again(stub, monkeypatch):
    """the production pick says "nothing now" with a RescueError (a search that timed out, a provider
    that did not answer): that is no fault of the stretch's layout, and the rebuild does not end on it"""
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.01, 0.01))
    picks, told = [], []

    def pick(remote=None, skip=()):
        picks.append(list(skip))
        if len(picks) <= 2:
            raise ls.RescueError("no release to rebuild from after 3 s: live search failed (TimeoutError)")
        return BytesReader(os.urandom(SIZE)), "/r/ok.mkv"
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=("libx264", "veryfast"),
                  plan=_plan, build=_build, on_error=told.append)
    _run(r)
    assert r.error() is None and not told and picks == [[], [], []] and r._tried == []
    assert ls.applied(stub.path, ID) == [(5 * KIB, 7 * KIB)]


@pytest.mark.parametrize("cut,want", [(True, [[], ["/r/other1.mkv"]]), (False, [[]])])
def test_a_release_with_missing_segments_gives_way_at_once_and_a_failed_read_does_not(stub, monkeypatch, cut, want):
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.01, 0.01))
    monkeypatch.setattr(ls, "FETCH_PAUSES", (0.0, 0.0))
    picks, tries = [], []

    class Holed(BytesReader):
        def read_range(self, remote, off, n):
            if len(tries) > 1:
                return super().read_range(remote, off, n)
            if cut:
                return b"x" * (n - 1)
            raise TimeoutError("one read timed out")

    def pick(remote=None, skip=()):
        picks.append(list(skip))
        return Holed(os.urandom(SIZE)), f"/r/other{len(picks)}.mkv"

    def plan(a, rep, work):
        tries.append(1)
        with urllib.request.urlopen(a.repl) as f:
            f.read()
        return _plan(a, rep, work)
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=("libx264", "veryfast"),
                  plan=plan, build=_build)
    _run(r)
    assert r.error() is None and picks == want and len(tries) == 2


def test_when_the_pick_finds_no_other_release_the_one_that_failed_is_asked_again(stub, monkeypatch):
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.01, 0.01))
    monkeypatch.setattr(ls, "HOLD_PAUSES", (0.01,))
    picks, told, n = [], [], [0]

    def pick(remote=None, skip=()):
        picks.append(list(skip))
        if skip:
            raise ls.RescueError("every release left to rebuild from already failed")
        return BytesReader(os.urandom(SIZE)), "/r/only.mkv"

    def plan(a, rep, work):
        n[0] += 1
        if n[0] == 1:
            raise sx.Refuse("replacement does not line up after the gap (900 ms, confidence 0.80): other cut or speed")
        return _plan(a, rep, work)
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=("libx264", "veryfast"),
                  plan=plan, build=_build, on_error=told.append)
    _run(r)
    assert r.error() is None and not told
    assert picks == [[], ["/r/only.mkv"], []]
    assert ls.applied(stub.path, ID) == [(5 * KIB, 7 * KIB)]


# ---- a release that is gone: the probe, and one stretch for the rest of the file

@pytest.mark.parametrize("right,wrong,gone", [(0, 3, True), (1, 3, True), (2, 4, True), (0, 2, False),
                                              (1, 2, False), (2, 3, False), (3, 3, False)])
def test_gone_takes_three_wrong_chunks_and_two_in_three_of_those_read(right, wrong, gone):
    assert ops._gone(right, wrong) is gone


def test_the_probe_picks_the_chunks_next_to_the_dead_one_then_five_spread_to_the_end():
    assert ops._probe_picks(0, 100, set()) == [1, 2, 4, 23, 42, 61, 80, 99]
    assert ops._probe_picks(0, 100, {1, 2, 23}) == [3, 4, 5, 24, 42, 61, 80, 99]  # local or a rebuild's: the next one
    assert ops._probe_picks(97, 100, set()) == [98, 99]
    assert ops._probe_picks(0, 8, set()) == [1, 2, 4, 5, 6, 7]


PICKS = [1, 2, 4, 5, 6, 7]


class ProbeReader:
    """8 chunks of 4 KiB from offset 0. how(path, chunk) says what a read of that chunk from that copy
    gives: "right", "wrong" (other bytes), "short", or "down" (the read fails)."""

    def __init__(self, how):
        self.how, self.calls = how, []
        self.data = os.urandom(8 * KIB)
        self.digests = [blake3.blake3(self.data[k * KIB:(k + 1) * KIB]).digest() for k in range(8)]

    def read_range(self, path, off, n):
        self.calls.append((path, off // KIB))
        how = self.how(path, off // KIB)
        if how == "down":
            raise ConnectionError("articles missing")
        if how == "wrong":
            return bytes(n)
        return self.data[off:off + n - (how == "short")]

    def gone(self, picks=PICKS, paths=("/r/a",), tick=None):
        return ops._probe_gone(self, list(paths), picks, 0, 8 * KIB, KIB, self.digests, tick)


@pytest.mark.parametrize("a,b,verdict,reads", [("right", "wrong", "right", 1), ("wrong", "right", "right", 2),
                                               ("short", "right", "right", 2), ("wrong", "wrong", "wrong", 2),
                                               ("down", "wrong", "wrong", 2), ("down", "short", "unknown", 2)])
def test_a_probe_reads_a_chunk_once_from_each_copy_until_one_has_it(a, b, verdict, reads):
    rd = ProbeReader(lambda path, k: a if path == "/r/a" else b)
    assert ops._probe_chunk(rd, ["/r/a", "/r/b"], 2 * KIB, KIB, rd.digests[2]) == verdict
    assert rd.calls == [("/r/a", 2), ("/r/b", 2)][:reads]


def test_a_release_whose_probed_chunks_all_read_wrong_is_gone():
    rd = ProbeReader(lambda path, k: "wrong")
    assert rd.gone()
    assert sorted(rd.calls) == [("/r/a", k) for k in PICKS]  # one read each, no re-read


def test_a_chunk_the_twin_still_has_does_not_count_against_the_release():
    rd = ProbeReader(lambda path, k: "wrong" if path == "/r/a" else "right")
    assert not rd.gone(paths=("/r/a", "/r/b"))
    assert sorted(rd.calls) == sorted((p, k) for p in ("/r/a", "/r/b") for k in PICKS)
    assert ProbeReader(lambda path, k: "wrong").gone(paths=("/r/a", "/r/b"))  # gone from both copies


class RunReader:
    """n chunks of 1 KiB: those in `dead` read as zeros from every copy, those in `down` fail; those in
    `hang` wait for `go` (set when the test ends)"""

    def __init__(self, n, dead, down=(), hang=()):
        self.n, self.dead, self.down, self.hang = n, set(dead), set(down), set(hang)
        self.data = os.urandom(n * KIB)
        self.digests = [blake3.blake3(self.data[k * KIB:(k + 1) * KIB]).digest() for k in range(n)]
        self.calls, self.lock, self.go = [], threading.Lock(), threading.Event()

    def read_range(self, path, off, n):
        k = off // KIB
        with self.lock:
            self.calls.append(k)
        if k in self.hang:
            self.go.wait(5)
        if k in self.down:
            raise ConnectionError("articles missing")
        return bytes(n) if k in self.dead else self.data[off:off + n]

    def run(self, idx, skip=(), seen=None, lower=None):
        return ops._dead_run(self, ["/r/a"], idx, self.n, set(skip), 0, self.n * KIB, KIB, self.digests,
                             {} if seen is None else seen, lower=lower)


def test_run_steps_double_until_an_end_is_found_then_spread_between():
    assert ops._run_steps(0, None) == [1, 2, 4, 8]
    assert ops._run_steps(8, None) == [134, 260, 386, 512]  # no end yet: spread to RUN_MAX, which is always read
    assert ops._run_steps(256, None) == [320, 384, 448, 512]
    assert ops._run_steps(8, 16) == [9, 11, 12, 14]
    assert ops._run_steps(2, 4) == [3]
    assert ops._run_steps(0, None, 8) == [1, 2, 4, 8, 16, 32, 64, 128]
    assert ops._run_steps(0, 200, 8) == [22, 44, 66, 88, 111, 133, 155, 177]


def _old_dead_run(reader, paths, idx, n_chunks, skip, start, end, chunk_size, digests, seen):
    """the run search before the wide rounds (4 reads a side, always), kept as the reference"""
    def steps_of(lo, hi):
        if hi is None:
            return sorted({min(ops.RUN_MAX, (lo or 1) * 2 ** (i + bool(lo))) for i in range(4)})
        m = min(4, hi - lo - 1)
        return sorted({lo + (hi - lo) * j // (m + 1) for j in range(1, m + 1)})

    def verdict(c):
        return "end" if not 0 <= c < n_chunks or c in skip else seen.get(c)

    ends, lim = {}, {}
    for d in (1, -1):
        k = 1
        while k <= ops.RUN_MAX and verdict(idx + d * k) in (None, "wrong"):
            k += 1
        ends[d], lim[d] = [0, None], k
    while True:
        steps = {d: sorted({min(k, lim[d]) for k in steps_of(*e)}) for d, e in ends.items()
                 if e[0] < ops.RUN_MAX and (e[1] is None or e[1] - e[0] > 1)}
        if not steps:
            break
        for d, ks in steps.items():
            for k in ks:
                c = idx + d * k
                if verdict(c) is None:
                    seen[c] = ops._probe_chunk(reader, paths, start + c * chunk_size,
                                               min(chunk_size, end - (start + c * chunk_size)), digests[c])
        for d, ks in steps.items():
            e = ends[d]
            for k in ks:
                v = verdict(idx + d * k)
                if v == "wrong":
                    e[0] = max(e[0], k)
                else:
                    e[1] = k
                    break
    return {idx + d * j for d, (lo, _hi) in ends.items() for j in range(1, lo + 1)}


@pytest.mark.parametrize("n,dead,idx,skip,down", [
    (600, range(0, 246), 0, (), ()),  # 245 dead, the file edge closes one side
    (600, range(300, 546), 545, (), ()),  # the same from the other end
    (600, range(0, 246), 100, (99,), ()),  # a local chunk closes one side
    (400, range(100, 141), 120, (), ()),  # both sides open
    (400, range(50, 52), 50, (), ()),  # one chunk
    (700, range(0, 513), 0, (), ()),  # to exactly RUN_MAX
    (600, range(0, 300), 0, (), range(41, 600)),  # unknown past the span
])
def test_the_wide_run_search_returns_what_the_four_wide_one_did(n, dead, idx, skip, down):
    rd = RunReader(n, dead, down=down)
    assert rd.run(idx, skip=skip) == _old_dead_run(rd, ["/r/a"], idx, n, set(skip), 0, n * KIB, KIB, rd.digests, {})


def test_a_failed_read_does_not_end_a_side_with_wrong_chunks_further_out():
    rd = RunReader(600, range(0, 300), down={16})
    assert rd.run(0) == set(range(1, 300)) - {16}  # it is not counted, what lies past it is


@pytest.mark.parametrize("n,dead,idx", [
    (1500, range(0, 702), 0),  # smoke 3798f: 702 lost chunks, the first one found; the RUN_MAX cap left B inside it
    (1500, range(300, 1250), 300),  # 949 past it, nothing before
    (3000, range(100, 2600), 1500),  # both sides far past RUN_MAX
    (700, range(0, 700), 0),  # to the file's edge
])
def test_a_run_past_run_max_is_followed_to_its_end(n, dead, idx):
    rd = RunReader(n, dead)
    assert rd.run(idx) == set(dead) - {idx}


def test_a_local_chunk_past_run_max_still_ends_the_run():
    assert RunReader(1500, range(0, 1400)).run(0, skip=(601,)) == set(range(1, 601))


def test_the_lower_side_of_a_run_is_reported_once_and_only_after_a_chunk_that_read_right():
    told = []
    assert RunReader(40, range(10, 20)).run(15, lower=told.append) == set(range(10, 20)) - {15}
    assert told == [10]  # the lowest dead chunk, once
    told.clear()
    RunReader(40, range(10, 20), down={9}).run(15, lower=told.append)  # an unknown read below: the start may lie lower
    assert told == []
    RunReader(40, range(0, 20)).run(15, lower=told.append)  # the file's edge ends it: no chunk read right
    assert told == []


def test_a_failing_report_of_the_lower_side_does_not_stop_the_run_search():
    def boom(k):
        raise RuntimeError("no")
    assert RunReader(40, range(10, 20)).run(15, lower=boom) == set(range(10, 20)) - {15}


def test_the_search_hands_over_a_and_the_fit_starts_before_the_stretch_is_taken(stub, monkeypatch):
    gate, starts = threading.Event(), []
    monkeypatch.setattr(sx, "early_fit", lambda src, url, cA, A, pre=None: starts.append(A) or gate.wait(10))
    r = _rescue(stub, [])
    try:
        r.fit_ahead(4)  # nothing is taken: no job, nothing held
        with r._cv:
            assert r._jobs == []
        r.seen({0, 1, 2, 3})
        _early_started(r, starts)
        assert starts == [5 * KIB]
        with r._cv:
            fit = r._ahead[5 * KIB]["fit_pre"]
        assert r.take(4)  # the same A: the stretch adopts the fit, no second one
        with r._cv:
            assert r._jobs[0]["fit_pre"] is fit
        r._early()
        time.sleep(0.1)
        assert starts == [5 * KIB]
    finally:
        gate.set()
        r.close()


def test_a_stretch_taken_at_another_a_than_the_one_handed_over_is_fitted_afresh(stub, monkeypatch):
    gate, starts = threading.Event(), []
    monkeypatch.setattr(sx, "early_fit", lambda src, url, cA, A, pre=None: starts.append(A) or gate.wait(10))
    r = _rescue(stub, [])
    try:
        r.fit_ahead(4)
        r.seen({0, 1, 2, 3})
        _early_started(r, starts)
        assert r.take(8)
        with r._cv:
            assert r._jobs[0]["A"] == 9 * KIB and "fit_pre" not in r._jobs[0]
        gate.set()
        r.seen(set(range(8)))  # the chunks before the new A: its own fit starts
        t = time.monotonic() + 10
        while starts != [5 * KIB, 9 * KIB] and time.monotonic() < t:
            time.sleep(0.02)
        assert starts == [5 * KIB, 9 * KIB]
    finally:
        gate.set()
        r.close()


def test_a_start_handed_over_with_no_fit_started_is_dropped_when_a_stretch_is_taken_elsewhere(stub):
    r = _rescue(stub, [])
    try:
        r.fit_ahead(4)
        assert r.take(8)
        with r._cv:
            assert r._ahead == {}  # no fit of the old A can hold up the one of the new
    finally:
        r.close()


def test_the_run_search_ticks_in_rounds_that_finish_at_once():
    rd, ticks = RunReader(1500, range(0, 1400)), []
    ops._dead_run(rd, ["/r/a"], 0, rd.n, set(), 0, rd.n * KIB, KIB, rd.digests, {}, tick=lambda: ticks.append(1))
    assert len(ticks) >= 4


def test_a_run_past_run_max_keeps_what_it_knows_at_its_time_cap(monkeypatch):
    monkeypatch.setattr(ops, "RUN_S", 0.3)
    monkeypatch.setattr(ops, "RUN_MAX", 16)
    rd = RunReader(400, range(400), hang=set(range(33, 400)))  # reads past 32 never come back
    # the time cap passes when a read hangs: a loaded machine may take longer than the cap over the ones that answer
    monkeypatch.setattr(ops, "_mono", lambda: ops.PROBE_S * ops.PROBE_BLIND_X if max(rd.calls, default=0) > 32 else 0.0)
    try:
        run = rd.run(0)
        assert set(range(1, 17)) <= run and max(run) < 33
    finally:
        rd.go.set()


def test_a_run_search_still_moving_its_ends_goes_on_past_run_s(monkeypatch):
    clock, wait = [0.0], ops._wait_futures

    def slow_round(*a, **kw):
        out = wait(*a, **kw)
        clock[0] += 5.0  # a round of wrong reads takes seconds
        return out
    monkeypatch.setattr(ops, "_mono", lambda: clock[0])
    monkeypatch.setattr(ops, "_wait_futures", slow_round)
    rd = RunReader(3000, range(0, 2600))
    assert rd.run(0) == set(range(1, 2600))  # one take with the whole run, not a cut one and a second search
    assert clock[0] > ops.RUN_S


def test_a_gone_release_does_not_wait_for_its_run_search(monkeypatch):
    monkeypatch.setattr(ops, "_probe_gone", lambda *a, **kw: True)
    rd = RunReader(40, range(40), hang=set(range(14, 40)))  # the run's reads past 4 never come back
    try:
        t0 = time.monotonic()
        out = ops._search(rd, ["/r/a"], 10, rd.n, set(), 0, rd.n * KIB, KIB, rd.digests, {})
        assert out == (True, set()) and time.monotonic() - t0 < 2
    finally:
        rd.go.set()


def test_what_the_fill_and_the_probe_read_wrong_meanwhile_is_taken_with_the_run(monkeypatch):
    # 12-31 f3e: all eight lost chunks were known, two were taken, and a second search read the other six again
    monkeypatch.setattr(ops, "RUN_S", 0.3)
    rd, seen = RunReader(40, range(10, 18), hang=set(range(12, 40))), {}

    def probe(reader, paths, picks, start, end, chunk_size, digests, tick, told):
        time.sleep(0.6)  # the run's time is up, its reads from 12 on are still out
        seen.update({12: "wrong", 13: "wrong", 19: "wrong"})  # the fill's
        told.update({14: "wrong", 15: "wrong", 16: "wrong", 17: "wrong", 18: "right"})
        return False
    monkeypatch.setattr(ops, "_probe_gone", probe)
    try:
        assert ops._search(rd, ["/r/a"], 10, rd.n, set(range(10)), 0, rd.n * KIB, KIB, rd.digests, seen) == (False, set(range(11, 18)))
    finally:
        rd.go.set()


def test_the_run_search_does_not_wait_for_a_read_the_fill_has_answered(monkeypatch):
    monkeypatch.setattr(ops, "RUN_S", 4.0)
    rd, seen = RunReader(14, range(10, 13), hang={11, 12}), {}
    monkeypatch.setattr(ops, "_probe_gone", lambda *a, **kw: False)
    threading.Timer(0.2, lambda: seen.update({11: "wrong", 12: "wrong"})).start()
    try:
        t0 = time.monotonic()
        assert ops._search(rd, ["/r/a"], 10, rd.n, set(range(10)), 0, rd.n * KIB, KIB, rd.digests, seen) == (False, {11, 12})
        assert time.monotonic() - t0 < 3
    finally:
        rd.go.set()


def test_run_steps_read_run_max_when_called_without_a_cap(monkeypatch):
    monkeypatch.setattr(ops, "RUN_MAX", 16)
    assert ops._run_steps(8, None)[-1] == 16


def test_a_245_chunk_run_with_one_side_closed_takes_at_most_four_rounds():
    rd, seen, rounds = RunReader(600, range(0, 246)), {}, set()
    read, gate = rd.read_range, threading.Barrier(len(ops._run_steps(0, None, 4 * ops.PROBE_FETCHES)))

    def counted(path, off, n):
        if not seen:
            gate.wait(10)  # the first round's reads are all out at once: a narrower pool takes each round in turns
        rounds.add(len(seen))  # verdicts go in between rounds: every read of a round sees the same count
        return read(path, off, n)
    rd.read_range = counted
    assert rd.run(0, seen=seen) == set(range(1, 246))
    assert 1 < len(rounds) <= 4


def test_the_lost_run_around_a_gone_chunk_is_found_each_way_in_a_few_reads():
    rd = RunReader(600, range(170, 197))  # 12-21 f3: 27 chunks lost, one in the middle found first
    assert rd.run(183) == set(range(170, 197)) - {183}
    assert len(rd.calls) <= 40 and len(set(rd.calls)) == len(rd.calls)  # each chunk read once


def test_a_run_ends_at_a_local_chunk_the_file_edge_a_failed_read_or_a_probed_right_one():
    rd = RunReader(40, set(range(15)) | {19, 20, 21}, down={14})  # nothing wrong past the failed read
    assert rd.run(10, skip={5}) == {6, 7, 8, 9, 11, 12, 13}
    assert 5 not in rd.calls
    assert rd.run(1, skip={5}) == {0, 2, 3, 4}
    rd.calls.clear()
    assert rd.run(20, skip={18}, seen={22: "right"}) == {19, 21}
    assert sorted(rd.calls) == [19, 21]


def test_a_lone_gone_chunk_has_no_run_and_costs_one_round_of_reads():
    rd = RunReader(40, {10})
    assert rd.run(10) == set() and len(rd.calls) <= 4 * ops.PROBE_FETCHES  # both sides read at once
    rd.calls.clear()
    assert rd.run(10, seen={9: "right", 11: "right"}) == set() and rd.calls == []  # the probe's reads count


def test_the_run_search_keeps_what_it_knows_at_its_time_cap(monkeypatch):
    monkeypatch.setattr(ops, "RUN_S", 0.3)
    rd = RunReader(40, range(40), hang=set(range(40)) - {9, 11, 12})
    try:
        assert rd.run(10) == {9, 11, 12}
    finally:
        rd.go.set()


def test_a_copy_the_hedge_read_wrong_is_not_read_again():
    reads = []

    class R:
        def read_range(self, path, off, n):
            reads.append(path)
            return bytes(n)

        def read_articles(self, path, off, n):
            return bytes(n)
    src = ops._Sources(["/r/a", "/r/b"])
    src.wrong.add(("/r/b", 0))  # the hedge, started on the twin, found it wrong
    with pytest.raises(ops.ChunkMismatch):
        ops._fetch_chunk(R(), src, 0, KIB, b"x" * 32, 5.0)
    assert reads == ["/r/a"] and src.all_wrong(0) and not src.all_wrong(KIB)


@pytest.mark.parametrize("wrong,rest,gone", [({1, 2, 4}, "down", True), ({1, 2}, "down", False),
                                             ({1, 2, 4}, "short", True), ({1, 2, 4, 5}, "right", True),
                                             ({1, 2, 4}, "right", False)])
def test_a_probe_read_that_fails_or_comes_short_says_nothing_about_the_release(wrong, rest, gone):
    assert ProbeReader(lambda path, k: "wrong" if k in wrong else rest).gone() is gone


def test_fewer_than_three_chunks_to_probe_are_not_read():
    rd = ProbeReader(lambda path, k: "wrong")
    assert not rd.gone([6, 7]) and rd.calls == []


def test_a_probe_read_that_hangs_counts_as_unknown_and_players_are_kept_waiting(monkeypatch):
    monkeypatch.setattr(ops, "PROBE_S", 0.3)
    hang, ticks = threading.Event(), []

    def how(path, k):
        hang.wait(10)
        return "wrong"
    try:
        assert not ProbeReader(how).gone(tick=lambda: ticks.append(1))
    finally:
        hang.set()
    assert ticks


def test_a_probe_whose_reads_all_queue_waits_past_probe_s_and_one_that_told_nothing_is_not_still_there(monkeypatch):
    monkeypatch.setattr(ops, "PROBE_S", 0.2)
    t, late = iter([0.0]), threading.Event()
    # after the start it is 0.3: past PROBE_S, inside PROBE_S * PROBE_BLIND_X, however long a loaded machine takes
    monkeypatch.setattr(ops, "_mono", lambda: next(t, 0.3))

    def how(path, k):  # the reads sit behind the fill's own, then answer
        late.wait(10)
        return "wrong"
    # the first tick comes after PROBE_S was seen to be out: told then, inside PROBE_S * PROBE_BLIND_X
    assert ProbeReader(how).gone(PICKS[:4], tick=late.set) is True
    assert ProbeReader(lambda path, k: "down").gone() is None  # nothing told: asked again at the next gone chunk


@pytest.fixture
def big(tmp_path, monkeypatch):
    """a file with 8 chunks in its middle, fetched one at a time"""
    if not _punch_supported():
        pytest.skip("no PUNCH_HOLE")
    monkeypatch.setattr(ops, "_sleep", lambda s: None)
    monkeypatch.setenv("TIERING_PROMOTE_STREAM_FETCHES", "1")
    e = Env(tmp_path, size=80 * MIB)
    assert e.offload().ok
    yield e
    e.db.close()


class GoneReader(FakeReader):
    """every read answers with zeros: the release is gone"""

    def read_range(self, remote_path, offset, length):
        self.calls.append((offset, length))
        return bytes(length)


class RestRescue(FakeRescue):
    """A FakeRescue that keeps the takes it is given and, told the release is gone, takes every chunk
    from the dead one to the end of the middle. `short`: it leaves the last chunk to the fill and
    writes nothing until the fill hands that one over as well."""

    def __init__(self, short=False):
        super().__init__()
        self.takes, self.short = [], short

    def __call__(self, row, stub, fpath, cs, n, want):
        self.n = n
        return super().__call__(row, stub, fpath, cs, n, want)

    def _waits(self):
        return self.short and len(self.takes) < 2

    def _mine(self):
        if self.taken is None:
            return set()
        if not self.takes[0][1]:
            return {self.taken}
        return set(range(self.taken, self.n - 1 if self._waits() else self.n))

    def take(self, idx, rest=False, more=()):
        self.takes.append((idx, rest))
        return True if len(self.takes) > 1 else super().take(idx)

    def span(self):
        lo, hi = super().span()
        return lo, (self.row["size"] - self.row["tail_len"] if self.takes[0][1] else hi)

    def owned(self):
        return set() if self.wrote else self._mine()

    def finished(self):
        if self._waits():
            return set()
        super().finished()
        return self._mine() if self.wrote else set()


def _probes(fake):
    """the offsets of the chunks a probe after chunk 0 reads"""
    lo = fake.row["head_len"]
    return [lo + k * fake.cs for k in PICKS]


def test_a_gone_release_is_told_by_one_read_of_a_few_chunks_and_rebuilt_as_one_stretch(big):
    reader, fake = GoneReader(big.data), RestRescue()
    r = big.promote(reader, urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole", r
    assert fake.n == 8 and fake.takes == [(0, True)]
    lo, hi = fake.span()
    assert hi == fake.row["size"] - fake.row["tail_len"]
    assert big.read_lib() == big.data[:lo] + b"\x5a" * (hi - lo) + big.data[hi:]
    # chunk 0 went through its re-reads; the chunks after it were read once each, by the probe alone
    assert set(o for o, _n in reader.calls if lo < o < hi) == set(_probes(fake))  # the run reads some of them too
    assert max(Counter(o for o, _n in reader.calls if lo < o < hi).values()) <= 2  # no chunk read more than twice


def test_one_gone_chunk_of_a_release_that_is_still_there_is_rebuilt_alone(big):
    reader, _row = _dead_reader(big)
    fake = RestRescue()
    r = big.promote(reader, urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole", r
    assert fake.takes == [(0, False)]
    lo, hi = fake.span()
    assert hi == lo + fake.cs
    assert big.read_lib() == big.data[:lo] + b"\x5a" * (hi - lo) + big.data[hi:]
    # the probe's reads, then the fill's own of every chunk after the dead one
    end = fake.row["size"] - fake.row["tail_len"]
    assert set(o for o, _n in reader.calls if lo < o < end) == set(_probes(fake)) | {lo + k * fake.cs for k in range(1, 8)}
    assert max(Counter(o for o, _n in reader.calls if lo < o < end).values()) <= 3  # probe, run and fill read a chunk once each


def test_a_gone_release_found_by_another_chunks_search_is_taken_without_a_probe_of_its_own(big, monkeypatch):
    monkeypatch.setenv("TIERING_PROMOTE_STREAM_FETCHES", "2")
    monkeypatch.setattr(ops, "MISMATCH_PAUSES", (0.0, 0.0, 0.0))
    probed = []
    monkeypatch.setattr(ops, "_probe_gone", lambda *a, **kw: probed.append(1) or True)
    monkeypatch.setattr(ops, "_search", lambda *a, **kw: (True, set()))
    row = st.get(big.db, ID)
    seen = []

    class TwoChunks(FakeReader):
        def read_range(self, remote_path, offset, length):
            self.calls.append((offset, length))
            k = (offset - row["head_len"]) // (4 * MIB)
            if k == 1 and k not in seen:
                seen.append(k)  # chunk 1 reads wrong first, so the search starts at it, then its re-reads are slow
                return bytes(length)
            if k in (0, 1):
                time.sleep(0.2 if k == 0 else 0.6)
                return bytes(length)
            return super().read_range(remote_path, offset, length)

    reader = TwoChunks(big.data)
    fake = RestRescue()
    r = big.promote(reader, urgent=lambda: True, rescue=fake)
    assert r.ok, r
    assert not probed  # chunk 0's handler took the search of chunk 1: no 15 to 45 s probe of its own


class TwoChunksReader(FakeReader):
    """chunk 1 reads wrong first (the search starts at it), then chunks 0 and 1 read wrong, 0 sooner"""

    def __init__(self, data, row):
        super().__init__(data)
        self.row, self.first = row, True

    def read_range(self, remote_path, offset, length):
        self.calls.append((offset, length))
        k = (offset - self.row["head_len"]) // (4 * MIB)
        if k == 1 and self.first:
            self.first = False
            return bytes(length)
        if k in (0, 1):
            time.sleep(0.2 if k == 0 else 0.6)
            return bytes(length)
        return super().read_range(remote_path, offset, length)


class GrowRescue(RestRescue):
    """A RestRescue that owns every chunk it is given, each take's run too, in one stretch written again at
    the next tick: the live stitch's take never answers yes for a chunk it then neither owns nor lists (a
    RestRescue's second take does, and the fill fetches that chunk again and again)"""

    def take(self, idx, rest=False, more=()):
        self.takes.append((idx, rest))
        self.chunks = getattr(self, "chunks", set()) | (set(range(idx, self.n)) if rest else {idx, *more})
        self.taken, self.wrote = min(self.chunks), False
        return True

    def _mine(self):
        return set(getattr(self, "chunks", ()))

    def span(self):
        lo = self.row["head_len"] + min(self.chunks) * self.cs
        return lo, min(self.row["head_len"] + (max(self.chunks) + 1) * self.cs, self.row["size"] - self.row["tail_len"])


def _neighbour_run(big, monkeypatch, searching, run_max=None):
    """chunk 0's handler runs while the search of chunk 1 is out; returns (_search idxs, probes, run reads, takes)"""
    monkeypatch.setenv("TIERING_PROMOTE_STREAM_FETCHES", "2")
    monkeypatch.setattr(ops, "MISMATCH_PAUSES", (0.0, 0.0, 0.0))
    if run_max is not None:
        monkeypatch.setattr(ops, "RUN_MAX", run_max)
    searched, probed, runs = [], [], []
    monkeypatch.setattr(ops, "_probe_gone", lambda *a, **kw: probed.append(1) or False)
    monkeypatch.setattr(ops, "_dead_run", lambda *a, **kw: runs.append(a[2]) or set())

    def search(reader, paths, idx, *a, **kw):
        searched.append(idx)
        if len(searched) == 1:
            searching()
        return False, ({0} if len(searched) == 1 and idx == 1 else set())
    monkeypatch.setattr(ops, "_search", search)
    fake = GrowRescue()
    r = big.promote(TwoChunksReader(big.data, st.get(big.db, ID)), urgent=lambda: True, rescue=fake)
    assert r.ok, r
    return searched, probed, runs, fake.takes


def test_a_neighbours_wrong_read_waits_for_the_search_that_is_out_and_takes_its_run(big, monkeypatch):
    searched, probed, runs, takes = _neighbour_run(big, monkeypatch, lambda: time.sleep(1.0))
    assert takes[0] == (0, False)  # chunk 1's search held chunk 0
    assert searched.count(0) == 0 and not probed and 0 not in runs  # no search, probe or run read of its own


def test_a_chunk_past_run_max_from_the_search_still_waits_for_it(big, monkeypatch):
    # a run can reach past RUN_MAX, so no distance check: it waits and takes the run, not a second search
    searched, _probed, _runs, takes = _neighbour_run(big, monkeypatch, lambda: time.sleep(1.0), run_max=0)
    assert 0 not in searched and takes[0] == (0, False)


def test_a_search_that_found_the_release_there_without_the_chunk_leaves_a_run_read_and_no_probe(big, monkeypatch):
    monkeypatch.setenv("TIERING_PROMOTE_STREAM_FETCHES", "2")
    monkeypatch.setattr(ops, "MISMATCH_PAUSES", (0.0, 0.0, 0.0))
    searched, probed, runs = [], [], []
    monkeypatch.setattr(ops, "_probe_gone", lambda *a, **kw: probed.append(1) or False)
    monkeypatch.setattr(ops, "_dead_run", lambda *a, **kw: runs.append(a[2]) or set())
    monkeypatch.setattr(ops, "_search", lambda r, p, idx, *a, **kw: searched.append(idx) or (False, set()))
    r = big.promote(TwoChunksReader(big.data, st.get(big.db, ID)), urgent=lambda: True, rescue=GrowRescue())
    assert r.ok, r
    assert searched == [1] and not probed and 0 in runs  # chunk 0: its own run read, the probe was just made


def test_the_search_ticks_in_the_calling_thread_while_the_run_read_is_out_after_the_probe():
    rd = RunReader(40, range(10, 15), hang={9})  # the run's first read on the left: the probe (chunks after 10) never asks it
    ticks = []

    def tick():
        ticks.append(threading.current_thread())
        if len(ticks) >= 2:
            rd.go.set()
    (gone, run) = ops._search(rd, ["/r/a"], 10, rd.n, set(), 0, rd.n * KIB, KIB, rd.digests, {}, tick=tick)
    assert not gone and run == {11, 12, 13, 14}
    assert len(ticks) >= 2 and set(ticks) == {threading.current_thread()}


def test_the_fills_own_search_reads_the_probe_and_the_run_at_the_same_time(big):
    spans = []

    class Slow(FakeReader):
        def read_range(self, remote_path, offset, length):
            t0 = time.monotonic()
            time.sleep(0.05)
            try:
                return super().read_range(remote_path, offset, length)
            finally:
                spans.append((threading.current_thread().name, t0, time.monotonic()))
    row = st.get(big.db, ID)
    calls = []

    def urgent():  # not at the first wrong read (no search starts), yes when its ChunkMismatch is handled
        calls.append(1)
        return len(calls) > 1
    r = big.promote(Slow(big.data, corrupt_at=row["head_len"] + 10), urgent=urgent, rescue=RestRescue())
    assert r.ok, r
    probe = [(a, b) for n, a, b in spans if n.startswith("promote-probe")]
    runs = [(a, b) for n, a, b in spans if n.startswith("promote-run")]
    assert probe and runs
    assert any(a < b2 and a2 < b for a, b in probe for a2, b2 in runs)


class SpanReader(FakeReader):
    """the chunks over [lo, hi) read wrong from every copy, articles too"""

    def __init__(self, data, lo, hi):
        super().__init__(data)
        self.lo, self.hi = lo, hi

    def read_range(self, remote_path, offset, length):
        b = super().read_range(remote_path, offset, length)
        return bytes(length) if offset < self.hi and self.lo < offset + length else b


class RunRescue(RestRescue):
    """a RestRescue that also takes the run the fill found with the chunk (the chunks after it)"""

    more: set = set()

    def take(self, idx, rest=False, more=()):
        if not self.takes:
            self.more = set(more)
        return super().take(idx, rest)

    def _mine(self):
        return super()._mine() | (self.more if self.taken is not None else set())

    def span(self):
        lo, hi = super().span()
        return lo, hi + len(self.more) * self.cs


def test_a_lost_run_of_a_release_that_is_still_there_is_taken_as_one_stretch(big):
    row, cs = st.get(big.db, ID), 4 * MIB
    lo = row["head_len"] + 2 * cs
    reader = SpanReader(big.data, lo, lo + 3 * cs)  # chunks 2, 3 and 4 of 8
    fake = RunRescue()
    r = big.promote(reader, urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole", r
    assert fake.takes == [(2, False)] and fake.more == {3, 4}  # one take, no chunk-by-chunk growth
    assert fake.span() == (lo, lo + 3 * cs)
    assert big.read_lib() == big.data[:lo] + b"\x5a" * (3 * cs) + big.data[lo + 3 * cs:]


def test_a_release_found_gone_is_not_probed_again(big, monkeypatch):
    probes, real = [], ops._probe_gone

    def probe(*a):
        probes.append(1)
        return real(*a)
    monkeypatch.setattr(ops, "_probe_gone", probe)
    fake = RestRescue(short=True)
    r = big.promote(GoneReader(big.data), urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole", r
    assert fake.takes == [(0, True), (7, True)] and len(probes) == 1


def test_a_gone_release_gets_one_stretch_for_all_that_is_not_local_yet(stub):
    r = _rescue(stub, [])
    try:
        r.seen({0, 1, 2})  # the fill got this far before chunk 5 came back wrong
        assert r.take(5, rest=True)
        # from the cue at or before the first chunk that is not local to the last cue: [3, 13) x 4 KiB
        assert len(r._jobs) == 1 and r.owned() == set(range(2, 12)) and r.needed() == [12, 13]
        r.seen({0, 1, 2, 12, 13})
        _wait(r)
    finally:
        r.close()
    got = open(stub.path, "rb").read()
    A, B = 3 * KIB, 13 * KIB
    assert ls.applied(stub.path, ID) == [(A, B)]
    assert got[A:B] == b"\xaa" * (B - A)
    assert got[:A] == stub.data[:A] and got[B:PATCH_AT] == stub.data[B:PATCH_AT] and got[PATCH_AT] == 0x77
    listed, held = _net(stub.fpath)
    assert listed == {KIB + k * KIB for k in range(2, 12)} and held == set()


def test_with_cue_aligned_seams_the_rest_stretch_runs_to_the_tail_seam_and_waits_for_no_chunk(stub):
    stub.row = dict(stub.row, punch_lo=3 * KIB, punch_hi=13 * KIB)  # the seams beside the head and tail are local
    r = _rescue(stub, [])
    try:
        assert r.take(6, rest=True)
        assert r.owned() == set(range(2, 12)) and r.needed() == []
        _wait(r)  # no chunk was ever local: what the plan reads around the stretch, and patches, is seam
    finally:
        r.close()
    assert ls.applied(stub.path, ID) == [(3 * KIB, 13 * KIB)]
    assert open(stub.path, "rb").read()[3 * KIB:13 * KIB] == b"\xaa" * (10 * KIB)


def test_the_rest_stretch_takes_in_a_stretch_that_still_waits(stub):
    r = _rescue(stub, [])
    try:
        assert r.take(4)  # [5, 7) x 4 KiB, waiting for the chunks around it
        assert r.take(8, rest=True)  # nothing is local: all of the middle up to the last cue
        assert len(r._jobs) == 1 and r.owned() == set(range(12)) and r.needed() == [12, 13]
        r.seen({12, 13})
        _wait(r)
    finally:
        r.close()
    assert ls.applied(stub.path, ID) == [(KIB, 13 * KIB)]
    assert _net(stub.fpath)[1] == set()


def test_a_run_found_around_a_gone_chunk_is_one_stretch(stub):
    r = _rescue(stub, [])
    try:
        assert r.take(4, more={5, 6, 13})  # 13 lies past the last cue: no stretch can hold it
        assert len(r._jobs) == 1 and r.owned() == {4, 5, 6, 7}
        r.seen(set(range(14)) - {4, 5, 6, 7})
        _wait(r)
    finally:
        r.close()
    assert ls.applied(stub.path, ID) == [(5 * KIB, 9 * KIB)]


def test_a_stretch_born_from_the_whole_run_waits_for_no_chunk_of_it(stub):
    r = _rescue(stub, [])
    try:
        assert r.take(4, more={5, 6})  # the run found in full: the stretch ends past it, so what it waits for is readable
        assert len(r._jobs) == 1 and r._jobs[0]["dead"] == {4, 5, 6}
        assert not r._jobs[0]["need"] & r._jobs[0]["dead"] and not r._jobs[0]["need"] & r._jobs[0]["chunks"]
    finally:
        r.close()


def _held_build():
    """(a build that waits in its first piece, entered, go)"""
    entered, go = threading.Event(), threading.Event()

    def build(S, c):
        entered.set()
        go.wait(5)
        return _build(S, c)
    return build, entered, go


def test_the_rest_stretch_keeps_to_its_side_of_a_stretch_whose_rebuild_has_begun(stub, monkeypatch):
    cues = [(100 * k, KIB + 2 * KIB * k) for k in range(7)]  # 100 s apart
    monkeypatch.setattr(sx, "open_layout", lambda path: SimpleNamespace(vcues=lambda: cues, scale=1e9))
    build, entered, go = _held_build()
    r = _rescue(stub, [], build=build)
    try:
        assert r.take(2)  # [3, 5) x 4 KiB; its plan read chunks 0, 1, 4 and 5 around it
        r.seen({0, 1, 4, 5})
        assert entered.wait(5)
        assert r.take(9, rest=True)  # the release is gone: all that is left after what the first one read
        assert len(r._jobs) == 2 and r.owned() == {2, 3} | set(range(6, 12))
        go.set()
        r.seen({0, 1, 4, 5, 12, 13})
        _wait(r)
    finally:
        go.set()
        r.close()
    assert ls.applied(stub.path, ID) == [(3 * KIB, 5 * KIB), (7 * KIB, 13 * KIB)]


def test_a_chunk_beside_a_begun_stretch_is_refused_when_the_release_is_gone_too(stub):
    build, entered, go = _held_build()
    r = _rescue(stub, [], build=build)
    try:
        assert r.take(4)  # [5, 7) x 4 KiB; cues 10 s apart: its plan read every chunk up to the last cue
        r.seen(set(range(14)) - {4})
        assert entered.wait(5)
        assert not r.take(6, rest=True)  # [7, 9) touches it, and nothing else is left to take
        assert len(r._jobs) == 1
    finally:
        go.set()
        r.close()


def test_a_stretch_has_no_longest_length(stub, monkeypatch):
    cues = [(1000 * k, KIB + 2 * KIB * k) for k in range(7)]  # 1000 s from one cue to the next
    monkeypatch.setattr(sx, "open_layout", lambda path: SimpleNamespace(vcues=lambda: cues, scale=1e9))
    r = _rescue(stub, [])
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    assert not hasattr(ls, "MAX_GAP_S")
    assert ls.applied(stub.path, ID) == [(5 * KIB, 7 * KIB)]


def test_a_long_stretch_is_built_from_the_viewer_on_and_the_pieces_behind_them_last(stub, monkeypatch):
    monkeypatch.setattr(sx, "chunk_span", lambda S, c: S.chunks[c])
    order, wish = [], [8 * KIB + 100]  # in the third of the four pieces of [3, 13) x 4 KiB

    def plan(a, rep, work):
        q = (a.to - a.at) // 4
        return SimpleNamespace(chunks=[(a.at + q * i, a.at + q * (i + 1)) for i in range(4)], gap_s=10.0, strat={},
                               orig=SimpleNamespace(cues_crc=None))

    def build(S, c):
        order.append(c)
        wish[0] = None  # they read on and wait no more
        return _build(S, c)

    def pick(remote=None):
        return BytesReader(os.urandom(SIZE)), "/r/other.mkv"
    r = ls.Rescue(dict(stub.row, punch_lo=3 * KIB, punch_hi=13 * KIB), stub.path, stub.fpath, KIB, 14, pick,
                  encoder=("libx264", "veryfast"), plan=plan, build=build, want=lambda: wish[0])
    try:
        assert r.take(6, rest=True)
        _wait(r)
    finally:
        r.close()
    assert order == [2, 3, 0, 1]  # ahead of the viewer in order, then what lies behind them
    assert ls.applied(stub.path, ID) == [(3 * KIB, 13 * KIB)]


def test_a_slow_rebuild_says_how_many_pieces_are_built(stub, caplog):
    # 12-22 F3 (an mp4 of UHD HDR10): 40 minutes of pieces with no line looked like a hang
    caplog.set_level("INFO", logger="tiering.livestitch")
    with pytest.MonkeyPatch.context() as m:
        m.setattr(ls, "PROGRESS_S", 0.0)
        r = _rescue(stub, [])
        try:
            assert r.take(4)
            r.seen(set(range(14)) - {4})
            _wait(r)
        finally:
            r.close()
    assert any("pieces built" in x.getMessage() for x in caplog.records)


def test_the_rebuild_logs_plan_laps_the_need_wait_and_each_piece(stub, caplog):
    caplog.set_level("INFO", logger="tiering.livestitch")

    def plan(a, rep, work):
        rep["plan_laps"] = {"layout": 0.1, "audio": 2.5}
        rep["align"] = {"path": "quick", "confidence": 0.934, "reads": [("orig", 1.0, 20.0, 0.8), ("donor", 1.0, 50.0, 1.1)]}
        return _plan(a, rep, work)
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, lambda remote=None, skip=(): (BytesReader(os.urandom(SIZE)), "/r/o.mkv"),
                  encoder=("libx264", "veryfast"), plan=plan, build=_build)
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    msgs = [x.getMessage() for x in caplog.records]
    assert any("planned in" in m and "audio 2.5 layout 0.1" in m
               and "pre: source " in m and " subs " in m and "align quick conf 0.93 reads o0.8/d1.1" in m for m in msgs)
    assert any("stretch ready: need" in m and "missing when taken" in m for m in msgs)
    assert any("piece 0: build" in m and "bytes" in m for m in msgs)
    assert any("piece 0:" in m and "lock " in m and "pwrite " in m and "fdatasync " in m for m in msgs)
    assert any("stretch ready" in m and "waited" in m and "on syncs" in m for m in msgs)


def _synced_threads(stub, monkeypatch, fail_helper=False):
    """the thread names of every fdatasync of the stub's rebuild; the helper's can fail"""
    real, calls = os.fdatasync, []

    def sync(fd):
        name = threading.current_thread().name
        calls.append(name)
        if fail_helper and name.startswith("presync"):
            raise OSError(5, "disk")
        return real(fd)
    monkeypatch.setattr(ls.os, "fdatasync", sync)
    r = _rescue(stub, [])
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    return calls


def test_the_first_piece_starts_one_helper_sync_of_the_stub(stub, monkeypatch):
    calls = _synced_threads(stub, monkeypatch)
    assert _until(lambda: any(c.startswith("presync") for c in calls))  # a daemon thread: wait for it, with a limit
    assert len([c for c in calls if c.startswith("presync")]) == 1


def test_a_failed_helper_sync_lists_nothing_and_the_pieces_own_sync_still_runs(stub, monkeypatch, caplog):
    caplog.set_level("INFO", logger="tiering.livestitch")
    calls = _synced_threads(stub, monkeypatch, fail_helper=True)
    assert _until(lambda: any(c.startswith("presync") for c in calls) and any(not c.startswith("presync") for c in calls))
    assert any("piece 0:" in x.getMessage() and "aux " in x.getMessage() for x in caplog.records)
    assert _until(lambda: any("before the first piece failed" in x.getMessage() for x in caplog.records))


# ---- the early pick (warm): at the second wrong read of a watched chunk, before any stretch

def _until(cond, s=5.0):
    t = time.monotonic() + s
    while not cond() and time.monotonic() < t:
        time.sleep(0.01)
    return cond()


def test_an_early_pick_is_the_one_the_stretch_taken_after_uses(stub):
    # 12-13 L smoke: the pick took 74 s after the re-reads and the probe, and tierfs held a read
    # 62 s; picked at the second wrong read, the stretch is planned as soon as it is taken
    picks, told = [], []
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, _picker(picks), encoder=("libx264", "veryfast"),
                  plan=_plan, build=_build, on_take=lambda: told.append(1))
    try:
        r.warm()
        assert _until(lambda: r._src is not None)
        r.warm()  # a second warm does nothing: the release is there
        assert not r.pending() and ls.applied(stub.path, ID) == [] and told == []  # no stretch, no alert
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
        assert _until(lambda: told == [1])  # the alert, in a thread of its own, at the first take
    finally:
        r.close()
    assert len(picks) == 1 and ls.applied(stub.path, ID) == [(5 * KIB, 7 * KIB)]


def test_answers_says_whether_the_replacement_reads_now_and_starts_the_pick_when_there_is_none(stub):
    reader = BytesReader(b"\x01" * SIZE)
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, lambda **kw: (reader, "/r/ok.mkv"),
                  encoder=("libx264", "veryfast"), plan=_plan, build=_build)
    try:
        assert not r.answers()  # none picked yet: this starts it
        assert _until(lambda: r._src is not None) and r.answers()
        reader.data = bytes(SIZE)  # AltMount's zeros for articles it did not get
        assert not r.answers()
        reader.data = b"\x01" * SIZE
        reader.read_range = lambda remote, off, n: b"\x01" * (n - 1)
        assert not r.answers()
        reader.read_range = lambda remote, off, n: 1 / 0
        assert not r.answers()
    finally:
        r.close()


def test_an_early_pick_that_finds_nothing_leaves_the_stretch_to_pick_again(stub, monkeypatch):
    # the chunk may read right after all: an early pick that fails is no failure of the rebuild
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.01, 0.01))
    monkeypatch.setattr(ls, "PICK_TRIES", 1)
    picks, told = [], []

    def pick(remote=None, skip=()):
        picks.append(list(skip))
        if len(picks) <= 3:
            raise OSError("the indexer did not answer")
        return BytesReader(os.urandom(SIZE)), "/r/ok.mkv"
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=("libx264", "veryfast"),
                  plan=_plan, build=_build, on_error=told.append)
    try:
        r.warm()
        assert _until(lambda: len(picks) == 3 and r._thread is None)
        assert r.error() is None and told == [] and r._src is None
        assert r.take(4)  # picks again, and this one is found
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    assert len(picks) == 4 and told == [] and ls.applied(stub.path, ID) == [(5 * KIB, 7 * KIB)]


def test_a_stretch_taken_during_a_failing_early_pick_gets_the_error(stub, monkeypatch):
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.01, 0.01))
    monkeypatch.setattr(ls, "PICK_TRIES", 1)
    gate, told = threading.Event(), []

    def pick(remote=None, skip=()):
        gate.wait(5)
        raise OSError("the indexer did not answer")
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=("libx264", "veryfast"),
                  plan=_plan, build=_build, on_error=told.append)
    try:
        r.warm()
        assert r.take(4)  # while the early pick still runs
        gate.set()
        assert _until(lambda: r.error() is not None)
    finally:
        r.close()
    assert isinstance(r.error(), OSError) and told == [r.error()]


def test_close_during_an_early_pick_writes_nothing(stub):
    gate = threading.Event()

    def pick(remote=None, skip=()):
        gate.wait(5)
        return BytesReader(os.urandom(SIZE)), "/r/ok.mkv"
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=("libx264", "veryfast"),
                  plan=_plan, build=_build)
    r.warm()
    r.close()
    gate.set()
    r.warm()  # closed: no new pick
    assert r.error() is None and not r.pending() and ls.applied(stub.path, ID) == []
    assert open(stub.path, "rb").read() == stub.data
    r._thread.join(5)
    assert not os.path.exists(ls.work_dir(stub.path, ID))  # the promote's drop() may be over: the folder would stay


def test_the_taken_alert_is_told_once_for_two_stretches(stub, monkeypatch):
    cues = [(100 * k, KIB + 2 * KIB * k) for k in range(7)]  # 100 s apart
    monkeypatch.setattr(sx, "open_layout", lambda path: SimpleNamespace(vcues=lambda: cues, scale=1e9))
    told = []
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, _picker([]), encoder=("libx264", "veryfast"),
                  plan=_plan, build=_build, on_take=lambda: told.append(1))
    try:
        assert r.take(2) and r.take(10) and len(r._jobs) == 2
        r.seen(set(range(14)) - {2, 10})
        _wait(r)
    finally:
        r.close()
    assert told == [1]


class WarmRescue(FakeRescue):
    """counts warm() and when it came (the wrong reads of the dead chunk before it)"""

    def __init__(self, reader, **kw):
        super().__init__(**kw)
        self.reader, self.warmed = reader, []

    def warm(self):
        self.warmed.append(sum(1 for o, n in self.reader.calls if o <= self.reader.corrupt_at < o + n))


def test_the_release_is_picked_at_the_first_wrong_read_of_a_watched_chunk(env):
    reader, row = _dead_reader(env)
    fake = WarmRescue(reader)
    r = env.promote(reader, urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole", r
    assert fake.warmed == [1]  # once, at the first wrong read, long before the take


def test_no_early_pick_when_nobody_watches(env):
    reader, row = _dead_reader(env)
    fake = WarmRescue(reader)
    env.promote(reader, urgent=lambda: False, rescue=fake)
    assert fake.warmed == []


def test_articles_a_check_found_gone_cut_the_re_reads_and_pick_the_release_at_once(env, monkeypatch):
    monkeypatch.setattr(ops, "MISMATCH_PAUSES", (0.0, 0.0, 0.0))  # the ladder: four reads of a wrong chunk
    st.log_event(env.db, ID, "articles_gone", {"articles": 3})
    reader, row = _dead_reader(env)
    fake = WarmRescue(reader)
    r = env.promote(reader, urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole", r
    assert fake.warmed == [0]  # at the promote's start, before the chunk is read
    assert sum(1 for o, n in reader.calls if o <= reader.corrupt_at < o + n) == 2  # one re-read, not three


def test_articles_gone_before_the_last_complete_stat_do_not_count(env):
    st.log_event(env.db, ID, "articles_gone", {"articles": 3})
    assert ops._articles_gone(env.db, ID, st.get(env.db, ID))
    st.update_if(env.db, ID, st.get(env.db, ID)["state"], last_stat_ok_ts=time.time() + 1)
    assert not ops._articles_gone(env.db, ID, st.get(env.db, ID))


def test_articles_gone_before_the_copy_was_uploaded_again_do_not_count(env):
    st.log_event(env.db, ID, "articles_gone", {"articles": 3})
    st.log_event(env.db, ID, "offloaded", {"stub": "again"})
    assert not ops._articles_gone(env.db, ID, st.get(env.db, ID))


def test_every_gpu_that_opens_is_listed(monkeypatch):
    def look(qsv):
        monkeypatch.setattr(ls, "_ENC_CACHE", {})
        monkeypatch.delenv("TIERING_QSV", raising=False)
        if qsv:
            monkeypatch.setenv("TIERING_QSV", "1")
        got = ls.pick_encoder("V_MPEGH/ISO/HEVC", run=lambda cmd, **kw: SimpleNamespace(returncode=0), now=lambda: 0.0)
        return got, ls.open_gpus("V_MPEGH/ISO/HEVC")
    assert look(True) == (("hevc_qsv", None), ("hevc_qsv",))
    assert look(False) == (("libx265", ls.X265_LIVE_PRESET), ())


# ---- TIERING_CPU_ENCODE=0: no video encode on the CPU

def _gpu_probe(ok):
    def run(cmd, **kw):
        return SimpleNamespace(returncode=0 if cmd[cmd.index("-c:v") + 1] in ok else 1)
    return run


def test_with_cpu_encodes_off_only_a_gpu_encoder_is_picked(monkeypatch):
    monkeypatch.setenv("TIERING_CPU_ENCODE", "0")
    monkeypatch.setenv("TIERING_QSV", "1")
    monkeypatch.setattr(ls, "_ENC_CACHE", {})
    hevc = "V_MPEGH/ISO/HEVC"
    pick = lambda ok: (lambda c: ls.pick_encoder(c, run=_gpu_probe(ok), now=lambda: 0.0))  # noqa: E731
    # a GPU opens: it is the main encoder even for a small HEVC picture (its own SPS, no libx265 first)
    assert ls.live_encoder(hevc, 1920, 1080, pick=pick(("hevc_qsv",))) == ("hevc_qsv", None, None)
    # none opens: the rebuild is refused through RescueError, which Rescue reports to its on_error
    monkeypatch.setattr(ls, "_ENC_CACHE", {})
    for codec in (hevc, "V_AV1", "V_MPEG4/ISO/AVC"):
        with pytest.raises(ls.RescueError, match="TIERING_CPU_ENCODE"):
            ls.live_encoder(codec, 1920, 1080, pick=pick(()))


def _hevc_layout(monkeypatch):
    cues = [(10 * k, KIB + 2 * KIB * k) for k in range(7)]
    monkeypatch.setattr(sx, "open_layout", lambda path: SimpleNamespace(
        vcues=lambda: cues, scale=1e9, vtrack=1, tracks={1: {"codec": "V_MPEGH/ISO/HEVC", "w": 1920, "h": 1080}},
        f=SimpleNamespace(close=lambda: None)))


def test_with_cpu_encodes_off_one_failed_gpu_probe_does_not_end_the_rebuild(stub, monkeypatch):
    monkeypatch.setenv("TIERING_QSV", "1")
    # The GPU is shared with Plex. One probe encode that failed was final for the file (and kept 60 s
    # for every other rebuild): the viewer's read failed although the GPU opened again a moment later.
    monkeypatch.setenv("TIERING_CPU_ENCODE", "0")
    monkeypatch.setattr(ls, "_ENC_CACHE", {})
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.01, 0.01))
    monkeypatch.setattr(ls, "HOLD_PAUSES", (0.01,))
    monkeypatch.setattr(ls, "GPU_WAIT_S", 0.0)
    _hevc_layout(monkeypatch)
    real, looks, errs = ls.pick_encoder, [], []

    def pick(codec):
        looks.append(codec)
        return real(codec, run=_gpu_probe(() if len(looks) == 1 else ("hevc_qsv",)))
    monkeypatch.setattr(ls, "pick_encoder", pick)
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, _picker([]), plan=_plan, build=_build,
                  on_error=errs.append)
    _run(r)
    assert r.error() is None and errs == [] and len(looks) == 2
    assert r.report[0]["encoder"] == "hevc_qsv"


def test_with_cpu_encodes_off_a_gpu_that_never_opens_ends_the_rebuild_after_the_time_limit(stub, monkeypatch):
    monkeypatch.setenv("TIERING_CPU_ENCODE", "0")
    monkeypatch.setattr(ls, "_ENC_CACHE", {})
    monkeypatch.setattr(ls, "GIVE_UP_S", 3600.0)
    monkeypatch.setattr(ls, "HOLD_PAUSES", (0.01,))
    monkeypatch.setattr(ls, "GPU_WAIT_S", 0.0)
    _hevc_layout(monkeypatch)
    real, looks, errs = ls.pick_encoder, [], []

    def look(c):
        looks.append(c)
        if len(looks) == 5:  # the time limit passes at the fifth look, however slow the machine is
            ls.GIVE_UP_S = 0.0
        return real(c, run=_gpu_probe(()))
    monkeypatch.setattr(ls, "pick_encoder", look)
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, _picker([]), plan=_plan, build=_build,
                  on_error=errs.append)
    _run(r, 60.0)
    assert len(looks) > 3 and len(errs) == 1
    assert isinstance(r.error(), ls.RescueError) and "TIERING_CPU_ENCODE" in str(r.error())
    assert open(stub.path, "rb").read() == stub.data  # nothing was patched


def test_a_failed_gpu_look_is_asked_again_sooner_than_a_good_one(monkeypatch):
    monkeypatch.setenv("TIERING_CPU_ENCODE", "0")
    monkeypatch.setenv("TIERING_QSV", "1")
    monkeypatch.setattr(ls, "_ENC_CACHE", {})
    hevc, probes = "V_MPEGH/ISO/HEVC", []

    def look(t, ok):
        def run(cmd, **kw):
            probes.append(t)
            return SimpleNamespace(returncode=0 if ok else 1)
        return ls.pick_encoder(hevc, run=run, now=lambda: t)
    with pytest.raises(ls.RescueError):
        look(0.0, False)
    with pytest.raises(ls.RescueError):
        look(ls.GPU_WAIT_S - 1, True)  # the answer of the last look
    assert look(ls.GPU_WAIT_S, True) == ("hevc_qsv", None)
    n = len(probes)
    assert look(ls.GPU_WAIT_S + ls.ENC_RECHECK_S - 1, False) == ("hevc_qsv", None) and len(probes) == n


def test_with_cpu_encodes_off_a_gpu_failure_does_not_fall_back_to_the_cpu(monkeypatch):
    monkeypatch.setenv("TIERING_CPU_ENCODE", "0")
    monkeypatch.setattr(ls, "GIVE_UP_S", 0.2)
    monkeypatch.setattr(ls, "HOLD_PAUSES", (0.01,))
    r = object.__new__(ls.Rescue)
    errs = []
    r.__dict__.update(
        _stop=threading.Event(), _cv=threading.Condition(), _local=set(), _want=None, _enc=None, _err=None,
        _thread=None, id="abcdefgh", _on_error=errs.append, _first_source=lambda: None, failures=[], _bad_enc=set(),
        _on_hold=None, _src=None, _src_remote=None, _serve=None, stub="x", sync_wait_s=0.0,
        _jobs=[{"state": "wait", "need": set(), "A": 0, "B": 1, "undo": [], "seq": 0}])

    def one(job):
        raise ls._GpuGaveUp(r._enc[0] if r._enc else "hevc_qsv", "Impossible to convert between the formats")
    r._one = one
    r._main()
    assert r._enc is None and len(errs) == 1 and isinstance(errs[0], ls.RescueError)
    assert "TIERING_CPU_ENCODE" in str(errs[0])
    assert "Impossible to convert" in str(errs[0])


def test_an_encode_error_for_a_log_has_no_url_or_address_or_token():
    e = sx.ToolError("ffmpeg failed: http://10.0.0.5:8080/x?token=abc Error at 192.168.1.2 token=zzz /state/a.mkv: bad")
    t = ls._why(e)
    assert "10.0.0" not in t and "192.168" not in t and "abc" not in t and "zzz" not in t
    assert "/state/a.mkv: bad" in t and len(ls._why("x" * 999, tail=True)) == 400


def _open_gop_plan(bad):
    """a plan that cannot join the picture at the end of any stretch whose B is in `bad`"""
    def plan(a, rep, work):
        if a.to in bad:
            raise sx.JoinRefuse("the picture at the end of the gap is not an IDR")
        return _plan(a, rep, work)
    return plan


def test_a_stretch_whose_end_picture_cannot_be_joined_ends_at_the_next_cue(stub):
    r = _rescue(stub, [])
    r._plan = _open_gop_plan({7 * KIB})
    try:
        assert r.take(4)  # [5, 7) x 4 KiB: its B is an open-GOP picture
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    assert ls.applied(stub.path, ID) == [(5 * KIB, 9 * KIB)]  # the next cue, 10 s on: its frames are rebuilt too
    assert open(stub.path, "rb").read()[5 * KIB:9 * KIB] == b"\xaa" * (4 * KIB)


def test_ends_whose_picture_is_local_and_cannot_be_joined_are_passed_without_a_plan_each(stub, monkeypatch):
    """each refused end was a whole plan while a viewer waited (12-31: 15 of them, 197 s)"""
    layout, read, planned = sx.open_layout(stub.path), [], []
    monkeypatch.setattr(sx, "open_layout", lambda path: SimpleNamespace(
        vcues=layout.vcues, scale=layout.scale, f=SimpleNamespace(close=lambda: None)))
    monkeypatch.setattr(sx, "join_why", lambda m, B, og=False: read.append(B // KIB) or ("not an IDR" if B < 11 * KIB else None))
    r = _rescue(stub, [])
    refuse = _open_gop_plan({7 * KIB, 9 * KIB})
    r._plan = lambda a, rep, work: planned.append(a.to // KIB) or refuse(a, rep, work)
    try:
        assert r.take(4)  # [5, 7) x 4 KiB; the ends after it are at 9, 11 and 13
        r.seen(set(range(9)) - {4})
        assert r._next_end(r._jobs[0])[0] == 9 * KIB and read == []  # its bytes are not here: not judged by them
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    assert planned == [7, 11] and read == [9, 11]


def test_a_widened_stretch_takes_in_the_waiting_one_it_now_touches(stub):
    r = _rescue(stub, [])
    r._plan = _open_gop_plan({7 * KIB})
    try:
        assert r.take(4) and r.take(10)  # [5, 7) and [11, 13) x 4 KiB, 4 KiB between them
        r.seen(set(range(14)) - {4, 10})
        _wait(r)
    finally:
        r.close()
    assert len(ls.applied(stub.path, ID)) == 1 and ls.applied(stub.path, ID)[0][0] == 5 * KIB


def test_a_stretch_whose_end_cannot_be_joined_within_the_cap_is_refused_as_before(stub, monkeypatch):
    monkeypatch.setattr(ls, "GIVE_UP_S", 0.3)
    r = _rescue(stub, [])
    r._plan = _open_gop_plan({k * KIB for k in range(0, 20)})
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        t = time.monotonic() + 10
        while r.error() is None and time.monotonic() < t:
            time.sleep(0.02)
    finally:
        r.close()
    assert isinstance(r.error(), sx.JoinRefuse)
    assert max(j["B"] for j in r._jobs) <= 7 * KIB + 3 * 2 * KIB  # 30 s on at most (cues 10 s apart)


def test_a_whole_loss_stretch_whose_tail_seam_cannot_be_joined_ends_at_a_cue_in_the_local_tail(stub, monkeypatch):
    tail_cue = 15 * KIB + 512  # in the local tail [15, 16) KiB, 10 s after the tail seam
    cues = [(10 * k, KIB + 2 * KIB * k) for k in range(7)] + [(70, tail_cue)]
    monkeypatch.setattr(sx, "open_layout", lambda path: SimpleNamespace(vcues=lambda: cues, scale=1e9))
    monkeypatch.setattr(sx, "end_patches", lambda S, index: ([(tail_cue + 7, 0x77)], [], {"ok": 1}))  # the picture at B
    stub.row = dict(stub.row, punch_lo=3 * KIB, punch_hi=13 * KIB)
    r = _rescue(stub, [])
    r._plan = _open_gop_plan({13 * KIB})  # the tail seam is an open-GOP picture
    try:
        assert r.take(6, rest=True)
        _wait(r)
    finally:
        r.close()
    assert ls.applied(stub.path, ID) == [(3 * KIB, tail_cue)]
    got = open(stub.path, "rb").read()
    assert got[3 * KIB:tail_cue] == b"\xaa" * (tail_cue - 3 * KIB) and got[tail_cue + 7] == 0x77
    assert got[tail_cue:tail_cue + 7] == stub.data[tail_cue:tail_cue + 7] and got[tail_cue + 8:] == stub.data[tail_cue + 8:]
    assert _net(stub.fpath)[1] == set()


def test_the_sound_frames_after_a_stretch_are_voided_before_its_first_piece(stub, monkeypatch):
    # held until the last patches, their chunk would keep a viewer who jumps there waiting for the whole build
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.01, 0.01))
    monkeypatch.setattr(sx, "lead_voids", lambda buf, base, n, ticks: [(base + t, 0xEC) for t in ticks])
    at, now, plans, builds = 7 * KIB + 5, lambda: open(stub.path, "rb").read()[7 * KIB + 5], [], []  # beside the stretch [3, 7) KiB
    with open(stub.fpath, "w") as f:
        f.write(f"{_off(6)}\n")  # the fill listed the chunk before the rebuild

    def plan(a, rep, work):
        plans.append((a.to, now()))
        S = _plan(a, rep, work)
        S.nxt, S.aud_drop = (a.to, a.to + 60), {2: ({at - a.to}, a.to + 60)}
        S.orig._read = lambda pos, n: b"x" * n
        S.copy_video, S.orig.cue_refs, S.orig.seg = True, [], 0
        return S

    def build(S, c):
        builds.append((now(), ls.undo(stub.path, ID), _avail(stub.fpath, _off(6))))
        if len(builds) == 1:
            raise OSError("a read of the replacement failed")
        return _build(S, c)
    r = _rescue(stub, [], build=build)
    r._plan = plan
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    was = stub.data[at]
    assert plans == [(7 * KIB, was)] * 2  # the second try plans on the original's bytes
    assert len(builds) == 3 and builds[-1] == (0xEC, [(at, was)], True)  # the tries' piece 0 is built beside the record
    assert ls.undo(stub.path, ID) == [(at, was), (PATCH_AT, stub.data[PATCH_AT])] and now() == 0xEC


def test_piece_zero_is_built_beside_the_record_and_written_after_it(stub, monkeypatch):
    save, builds, seen = ls.Rescue._save, [], []

    def slow_save(self, remote):
        if builds and not seen:  # the record of the stretch: the build is under way and the stub still holds the original's bytes
            seen.append(open(stub.path, "rb").read() == stub.data)
            time.sleep(0.2)
        return save(self, remote)

    def build(S, c):
        builds.append(c)
        time.sleep(0.05)
        return _build(S, c)
    monkeypatch.setattr(ls.Rescue, "_save", slow_save)
    r = _rescue(stub, [], build=build)
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    assert seen == [True] and sorted(builds) == [0, 1]  # each piece built once, the first beside the record
    assert open(stub.path, "rb").read()[5 * KIB:7 * KIB] == b"\xaa" * (2 * KIB)


def test_a_record_that_fails_joins_the_piece_built_beside_it_and_writes_nothing(stub, monkeypatch):
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.01, 0.01))
    save, calls, builds, seen = ls.Rescue._save, [], [], []

    def failing_save(self, remote):
        calls.append(1)
        if len(calls) == 1:
            time.sleep(0.2)
            raise OSError("disk full")
        seen.append((open(stub.path, "rb").read() == stub.data, [x.name for x in threading.enumerate() if x.name.startswith("first-")]))
        return save(self, remote)

    def build(S, c):
        builds.append(c)
        return _build(S, c)
    monkeypatch.setattr(ls.Rescue, "_save", failing_save)
    r = _rescue(stub, [], build=build)
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    # the first try's piece was built beside the failing record, then joined: the retry writes nothing before its own record
    assert builds.count(0) == 2 and seen[0] == (True, [])
    assert open(stub.path, "rb").read()[5 * KIB:7 * KIB] == b"\xaa" * (2 * KIB)


def test_the_piece_built_beside_a_slow_record_logs_its_own_build_seconds(stub, monkeypatch, caplog):
    caplog.set_level("INFO", logger="tiering.livestitch")
    save = ls.Rescue._save

    def slow_save(self, *a):
        time.sleep(0.6)  # the record outlasts the build: the loop reaches the piece when it is done
        return save(self, *a)

    def build(S, c):
        if c == 0:
            time.sleep(0.5)
        return _build(S, c)
    monkeypatch.setattr(ls.Rescue, "_save", slow_save)
    r = _rescue(stub, [], build=build)
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    line = next(x.getMessage() for x in caplog.records if "piece 0: build" in x.getMessage())
    assert float(line.split("piece 0: build ")[1].split(" s")[0]) >= 0.4 and "waited" in line


def test_a_viewer_elsewhere_gets_his_piece_first_and_the_one_built_beside_the_record_keeps_its_turn(stub, monkeypatch):
    nxt, builds, order = ls.Rescue._next, [], []

    def pick(self, S, job, todo):  # the record's build names piece 1, the loop's first look names piece 0
        order.append(len(todo))
        return {1: 1, 2: 0}.get(len(order), nxt(self, S, job, todo))

    now, peak, lock, at_save = [0], [0], threading.Lock(), []

    def build(S, c):
        builds.append(c)
        with lock:
            now[0] += 1
            peak[0] = max(peak[0], now[0])
        try:
            if c == 1:
                time.sleep(0.6)  # still building when the loop reaches piece 0
            return _build(S, c)
        finally:
            with lock:
                now[0] -= 1
    save = ls.Rescue._save

    def save_(self, *a):
        time.sleep(0.2)
        at_save.append(list(builds))
        return save(self, *a)
    monkeypatch.setattr(ls.Rescue, "_save", save_)
    monkeypatch.setattr(ls.Rescue, "_next", pick)
    r = _rescue(stub, [], build=build)
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    assert sorted(builds) == [0, 1] and builds.count(1) == 1  # nothing built twice
    assert peak[0] == 1  # one build at a time: nothing on the plan is locked
    assert at_save and at_save[0] == [1]  # piece 1 was started before the record was saved
    assert open(stub.path, "rb").read()[5 * KIB:7 * KIB] == b"\xaa" * (2 * KIB)


def test_a_patch_in_the_tail_of_a_stretch_widened_into_it_holds_the_last_middle_chunk(stub):
    stub.row = dict(stub.row, punch_lo=3 * KIB, punch_hi=13 * KIB)
    r = _rescue(stub, [])
    try:
        job = {"A": 3 * KIB, "B": 15 * KIB + 512}
        orig = SimpleNamespace(cue_refs=[], cues_crc=None, seg=0, _read=lambda pos, n: b"x" * n)
        S = SimpleNamespace(copy_video=False, bpatch=[(0, 1)], nxt=(15 * KIB + 512, 15 * KIB + 600),
                            after_v=[(0, b"x")], orig=orig)
        assert r._late(S, job) == {11}  # chunk [12, 13) KiB, the last one before the tail seam
    finally:
        r.close()


def _dead_reads(reader):
    return sum(1 for o, n in reader.calls if o <= reader.corrupt_at < o + n)


def test_a_watched_first_gone_chunk_gets_one_re_read_then_the_full_probe_and_run(env, monkeypatch):
    monkeypatch.setattr(ops, "MISMATCH_PAUSES", (0.0, 0.0, 0.0))
    called = []
    for name in ("_probe_gone", "_dead_run"):
        monkeypatch.setattr(ops, name, lambda *a, _n=name, _real=getattr(ops, name), **kw: called.append(_n) or _real(*a, **kw))
    reader, row = _dead_reader(env)
    r = env.promote(reader, urgent=lambda: True, rescue=FakeRescue())
    assert r.ok and r.state == "whole", r
    assert _dead_reads(reader) == 2  # the read and one re-read, not the ladder
    assert sorted(called) == ["_dead_run", "_probe_gone"]  # neither cut short: a cut probe calls a short stretch a gone release


def test_with_nobody_watching_the_first_gone_chunk_still_gets_the_ladder(env, monkeypatch):
    monkeypatch.setattr(ops, "MISMATCH_PAUSES", (0.0, 0.0, 0.0))
    reader, row = _dead_reader(env)
    r = env.promote(reader, urgent=lambda: False, rescue=FakeRescue())
    assert not r.ok  # no one waits: no rebuild, the chunk fails after the whole ladder
    assert _dead_reads(reader) == 4  # the read and three re-reads


class SlowRunReader(RunReader):
    """a RunReader whose reads take a moment and are logged with the thread kind that made them"""

    spans: list = []

    def read_range(self, path, off, n):
        t0 = time.monotonic()
        time.sleep(0.05)
        try:
            return super().read_range(path, off, n)
        finally:
            with self.lock:
                self.spans.append((threading.current_thread().name, t0, time.monotonic()))


def _search_of(rd, idx, skip=()):
    rd.spans, seen = [], {}
    out = ops._search(rd, ["/r/a"], idx, rd.n, set(skip), 0, rd.n * KIB, KIB, rd.digests, seen)
    return out, seen


_search_of_plain = _search_of


def test_the_extent_search_reads_the_probe_and_the_run_at_the_same_time():
    rd = SlowRunReader(40, range(10, 15))
    (gone, run), seen = _search_of(rd, 10)
    assert run == {11, 12, 13, 14} and not gone
    kinds = {}
    for name, a, b in rd.spans:
        kinds.setdefault(name.rsplit("_", 1)[0], []).append((a, b))
    probe, runs = kinds.get("promote-probe"), kinds.get("promote-run")
    assert probe and runs, kinds
    assert any(a < b2 and a2 < b for a, b in probe for a2, b2 in runs)  # not one after the other
    assert seen  # both searches' verdicts are kept


def test_the_extent_search_probe_counts_only_its_own_picks():
    rd = RunReader(40, range(10, 15))  # the run reads 11-14 wrong; the probe picks 11, 12, 14 and five right ones
    (gone, run), _seen = _search_of_plain(rd, 10)
    assert gone is False and run == {11, 12, 13, 14}  # 3 wrong of 8: not gone, though the run read 4 wrong


def test_a_gone_release_found_by_the_search_has_no_run():
    (gone, run), _seen = _search_of_plain(RunReader(40, range(40)), 10)
    assert gone is True and run == set()


def test_a_wrong_read_that_reads_right_again_takes_nothing_and_leaves_no_search_thread(env, monkeypatch):
    monkeypatch.setattr(ops, "MISMATCH_PAUSES", (0.0, 0.0, 0.0))
    searched = []
    monkeypatch.setattr(ops, "_search", lambda *a, _real=ops._search, **kw: searched.append(1) or _real(*a, **kw))
    row = st.get(env.db, ID)

    class Flaky(FakeReader):
        def read_range(self, remote_path, offset, length):
            b = super().read_range(remote_path, offset, length)
            if offset <= row["head_len"] + 10 < offset + length and not getattr(self, "hit", False):
                self.hit = True
                return bytes(length)
            return b
    fake = FakeRescue()
    r = env.promote(Flaky(env.data), urgent=lambda: True, rescue=fake)
    assert r.ok and r.state == "whole", r
    assert searched == [1] and fake.taken is None  # the search ran at the first wrong read; nothing consumed it
    t = time.monotonic() + 5
    while time.monotonic() < t and any(x.name.startswith(("promote-search", "promote-probe", "promote-run"))
                                       for x in threading.enumerate()):
        time.sleep(0.05)
    assert not [x for x in threading.enumerate() if x.name.startswith(("promote-search", "promote-probe", "promote-run"))]


class NeedRescue(FakeRescue):
    """a rescue that waits for every chunk the fill has not got yet"""

    def __call__(self, row, stub, fpath, cs, n, want):
        self.n = n
        return super().__call__(row, stub, fpath, cs, n, want)

    def needed(self):
        return [k for k in range(self.n) if k not in self.done]


class WidthReader(FakeReader):
    """counts the reads out at once; each stays 0.15 s, then until `meet` have been out at once"""

    def __init__(self, data, meet=1):
        super().__init__(data)
        self.now = self.peak = 0
        self.lock, self.meet = threading.Condition(), meet

    def read_range(self, remote_path, offset, length):
        with self.lock:
            self.now += 1
            self.peak = max(self.peak, self.now)
            self.lock.notify_all()
        time.sleep(0.15)
        with self.lock:  # a loaded machine starts the next read later than any fixed hold
            if not self.lock.wait_for(lambda: self.peak >= self.meet, 30):
                self.meet = 0  # it never comes: the reads after this one do not wait for it again
        try:
            return super().read_range(remote_path, offset, length)
        finally:
            with self.lock:
                self.now -= 1


@pytest.fixture
def wide_env(tmp_path, monkeypatch):
    if not _punch_supported():
        pytest.skip("no PUNCH_HOLE")
    monkeypatch.setattr(ops, "_sleep", lambda s: None)
    monkeypatch.delenv("TIERING_PROMOTE_STREAM_FETCHES", raising=False)
    monkeypatch.delenv("TIERING_PROMOTE_NEED_FETCHES", raising=False)
    e = Env(tmp_path, size=120 * MIB)
    assert e.offload().ok
    yield e
    e.db.close()


def test_the_place_a_viewer_jumped_to_is_fetched_wider_until_it_is_listed(wide_env, tmp_path):
    (tmp_path / "long").mkdir()
    env = Env(tmp_path / "long", size=300 * MIB)  # 50 chunks: more than are fetched until the first is listed
    assert env.offload().ok
    wide, log = ops.DEFAULT_STREAM_FETCHES, []

    class Log(WidthReader):
        def read_range(self, *a):
            with self.lock:
                log.append((a[1], self.now + 1))
            return super().read_range(*a)
    at = json.load(open(env.manifest))["head_len"] + 5 * 4 * MIB
    reader = Log(env.data, wide + 1)
    r = env.promote(reader, urgent=lambda: True, rescue=FakeRescue(), want=lambda: at)
    assert r.ok and r.state == "whole", r
    assert min(o for o, _ in log[:wide]) == at and wide < reader.peak <= ops.NEED_FETCHES
    env.db.close()
    assert max(n for _, n in log[-6:]) <= wide


@pytest.mark.parametrize("hot,rescue,peak", [(True, NeedRescue, "need"), (True, FakeRescue, "wide"),
                                             (False, NeedRescue, "one")])
def test_chunks_the_rebuild_waits_for_are_fetched_wider_only_while_watched(wide_env, hot, rescue, peak):
    wide = ops.DEFAULT_STREAM_FETCHES
    reader = WidthReader(wide_env.data, {"need": wide + 1, "wide": wide, "one": 1}[peak])
    r = wide_env.promote(reader, urgent=lambda: hot, rescue=rescue(), pause=lambda: None)
    assert r.ok and r.state == "whole", r
    if peak == "need":
        assert ops.DEFAULT_STREAM_FETCHES < reader.peak <= ops.NEED_FETCHES
    elif peak == "wide":
        assert reader.peak == ops.DEFAULT_STREAM_FETCHES
    else:
        assert reader.peak == 1


def test_the_need_width_is_clamped_and_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("TIERING_PROMOTE_NEED_FETCHES", "999")
    assert ops._need_fetches() == ops.MAX_STREAM_FETCHES
    monkeypatch.setenv("TIERING_PROMOTE_NEED_FETCHES", "x")
    assert ops._need_fetches() == ops.NEED_FETCHES


def _lead_run(stub, monkeypatch, wish, fail_piece=None):
    """rebuild a 4-piece stretch (pieces play 4, 8, 16, 24 s) on a fake clock, each build taking 2 s;
    returns [(piece, clock at its start, S.refill_deadline)]"""
    clock, seen = [1000.0], []
    plays = [4.0, 8.0, 16.0, 24.0]
    monkeypatch.setattr(ls.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ls, "GPU_WAIT_S", 0.0)
    monkeypatch.setattr(sx, "chunk_span", lambda S, c: S.chunks[c])
    monkeypatch.setattr(sx, "chunk_play_s", lambda S, c: plays[c])

    def plan(a, rep, work):
        q = (a.to - a.at) // 4
        return SimpleNamespace(chunks=[(a.at + k * q, a.to if k == 3 else a.at + (k + 1) * q) for k in range(4)],
                               gap_s=10.0, strat={}, orig=SimpleNamespace(cues_crc=None))
    failed = []

    def build(S, c):
        seen.append((c, clock[0], S.refill_deadline))
        clock[0] += 2.0
        wish[0] = wish[1].get(c, wish[0])
        if c == fail_piece and not failed:
            failed.append(1)
            raise sx.ToolError("busy")
        return _build(S, c)

    def pick(remote=None):
        return BytesReader(os.urandom(SIZE)), "/r/other.mkv"
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=("libx264", "veryfast"),
                  plan=plan, build=build, want=lambda: wish[0])
    _run(r, 1e6)  # the patched clock is global: a 10 s wait would end after five builds
    return seen


def test_a_live_rebuild_spends_only_the_lead_it_has_built_over_the_viewer(stub, monkeypatch):
    seen = _lead_run(stub, monkeypatch, [None, {}])
    # t0 = 1000; before piece c: t0 + (play of the pieces built) + play of c - LIVE_LEAD_S
    assert [(c, d) for c, _t, d in seen] == [(0, 1000 + 4 - 30), (1, 1000 + 12 - 30), (2, 1000 + 28 - 30), (3, 1000 + 52 - 30)]


def test_a_new_wait_or_seek_starts_the_lead_again(stub, monkeypatch):
    # after piece 1 the viewer waits in piece 3's span: piece 3 is next, its lead counts from the clock then (1004)
    wish = [None, {1: 5 * KIB + 3 * (KIB // 2) + 10}]
    seen = _lead_run(stub, monkeypatch, wish)
    assert [c for c, _t, _d in seen][:3] == [0, 1, 3]
    assert seen[2][2] == 1004 + 24 - 30


def test_a_retry_of_a_piece_keeps_its_deadline(stub, monkeypatch):
    seen = _lead_run(stub, monkeypatch, [None, {}], fail_piece=1)
    tries = [d for c, _t, d in seen if c == 1]
    assert len(tries) == 2 and tries[0] == tries[1] == 1000 + 12 - 30


def test_a_stretch_reaching_applied_logs_it(stub, caplog):
    caplog.set_level("INFO", logger="tiering.livestitch")
    r = _rescue(stub, [])
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    assert any("applied in" in x.getMessage() and ID[:8] in x.getMessage() for x in caplog.records)


def test_wait_local_logs_the_missing_chunks_after_30_s(stub, caplog, monkeypatch):
    caplog.set_level("INFO", logger="tiering.livestitch")
    r = _rescue(stub, [])
    job = {"interior": set(), "need": set()}
    r._jobs = [job]
    t = [0.0]
    monkeypatch.setattr(ls.time, "monotonic", lambda: t[0])
    waits = []

    def cv_wait(s):
        waits.append(t[0])
        t[0] += 20.0
        if len(waits) == 6:
            r._stop.set()
    monkeypatch.setattr(r._cv, "wait", cv_wait, raising=False)
    with pytest.raises(Exception):
        r._wait_local(job, {3, 4})
    lines = [x.getMessage() for x in caplog.records if "to be local before the patches" in x.getMessage()]
    assert len(lines) == 2 and "[3, 4]" in lines[0] and "waiting 40 s" in lines[0] and "waiting 100 s" in lines[1]


def test_a_patch_waits_for_the_sync_of_its_chunk_not_only_for_its_bytes(stub):
    r = _rescue(stub, [])
    job = {"interior": set(), "need": set()}
    r._jobs = [job]
    r.seen({3, 4}, {3})  # 4 is in the page cache, not on disk
    out = []
    th = threading.Thread(target=lambda: (r._wait_local(job, {3, 4}), out.append(1)))
    th.start()
    time.sleep(0.3)
    assert not out
    r.seen({3, 4}, {3, 4})
    th.join(5)
    assert out


@pytest.mark.parametrize("fail", [False, True])
def test_a_rebuild_closes_the_replacement_its_plan_opened_for_nal_however_it_ends(fail):
    f = io.BytesIO()
    r = object.__new__(ls.Rescue)

    def run(job):
        r._S = SimpleNamespace(nal=SimpleNamespace(lay=SimpleNamespace(f=f)))  # what _one_run sets once the plan is made
        if fail:
            raise ls.RescueError("a piece failed")
    r._one_run = run
    if fail:
        with pytest.raises(ls.RescueError):
            r._one({})
    else:
        r._one({})
    assert f.closed and r._S is None
    sx.release(SimpleNamespace(nal=None))  # a plan with no nal= source, and none at all, hold nothing
    sx.release(None)


def test_a_real_rebuild_closes_the_replacement_its_plan_opened_for_nal(stub):
    # through the real _one_run: it is what assigns self._S after the plan, so the release has the nal= layout to close
    f = io.BytesIO()

    def plan(a, rep, work):
        S = _plan(a, rep, work)
        S.nal = SimpleNamespace(lay=SimpleNamespace(f=f))
        return S
    r = _rescue(stub, [])
    r._plan = plan
    _run(r)
    assert f.closed and r._S is None


def test_a_piece_much_slower_than_usual_logs_where_its_time_went(stub, caplog, monkeypatch):
    caplog.set_level("INFO", logger="tiering.livestitch")
    monkeypatch.setattr(ls, "SLOW_PIECE_S", 0.05)
    n = []

    def build(S, c):
        n.append(c)
        S.piece_times = dict(pilot=0.0, runs=0.2, audio=0.1, join=0.0, shm=1, disk=2,
                             slowest=dict(gop=3, frames=48, passes=2, frozen=0, dropped=0, dec_s=1.0, enc_s=2.0, wall_s=3.0))
        S.steps = [(5.0, "sound"), (7.5, "pack")]
        time.sleep(0.3 if len(n) == 2 else 0)
        return _build(S, c)
    r = _rescue(stub, [], build=build)
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    slow = [x.getMessage() for x in caplog.records if " slow:" in x.getMessage()]
    assert len(slow) == 1 and "piece %d slow:" % n[1] in slow[0] and "spools shm 1 disk 2" in slow[0] and "slowest GOP 3: 48 frames" in slow[0]
    assert slow[0].endswith("steps: +0.0 sound, +2.5 pack")


def test_a_normal_piece_logs_no_slow_line(stub, caplog):
    caplog.set_level("INFO", logger="tiering.livestitch")
    r = _rescue(stub, [])
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    assert not any(" slow:" in x.getMessage() for x in caplog.records)


def test_pieces_count_slow_reads_and_waits_across_threads(tmp_path, monkeypatch):
    monkeypatch.setattr(ls, "SERVE_PIECE", 64 * 1024)
    monkeypatch.setattr(ls, "SLOW_READ_S", 0.05)
    data = os.urandom(8 * 64 * 1024)

    class Slow(CountingReader):
        def read_range(self, remote, off, n):
            time.sleep(0.1 if off == 0 else 0)
            return super().read_range(remote, off, n)
    p = ls._Pieces(Slow(data), "r", len(data), str(tmp_path / "part"))
    try:
        ts = [threading.Thread(target=p.piece, args=(k,)) for k in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        p.pool.shutdown(wait=True)
        wait, slow, longest = p.stats()
        assert slow == 1 and longest >= 0.1 and wait >= 0.1
        p.piece(0)  # on disk now: no wait added
        assert p.stats()[0] == wait
    finally:
        p.close()


# ---- who a failure is the fault of, and what the rebuild does about it

@pytest.mark.parametrize("e,who", [
    (sx.OrigRefuse("the frames around the gap do not follow one constant rate"), "orig"),
    (sx.OrigRefuse(sx.CPU_OFF), "orig"),  # a software encode or nothing: no wait changes it
    (sx.OrigRefuse(sx.CPU_OFF + ": no GPU encoder is open"), "machine"),
    (sx.OrigRefuse("no GPU encoder opens hevc yuv420p10le (%s)" % sx.CPU_OFF), "machine"),
    (sx.Refuse("interval 3 needs 900 bytes, has 800"), "donor"),
    (sx.JoinRefuse("not an IDR"), "donor"),
    (sx.ToolError("Error initializing the MFX session: device failed (-17)"), "machine"),
    (sx.ToolError("Invalid data found when processing input"), "donor"),
    (sx.ToolError("4 frames still bigger than their slots after 9 encodes: P58:22>26@51f"), "donor"),  # held an hour at one release
    (sx.ToolError("ffmpeg failed"), ""),
    (ls._NoGpu("no GPU encoder opens"), "machine"),
    (ls._GpuGaveUp("hevc_qsv", "x"), "machine"),
    (OSError("a read failed"), ""),
])
def test_blame_names_the_original_the_donor_or_the_machine(e, who):
    assert ls._blame(e) == who


def test_a_failed_gpu_device_is_not_tried_three_times_with_the_same_command(stub, monkeypatch):
    calls = []

    def build(S, c):
        calls.append(c)
        raise sx.ToolError("Error: device failed (-17)")
    r = _rescue(stub, [], build=build)
    with pytest.raises(ls._GpuGaveUp):
        r._build_piece(None, 0, "hevc_qsv")
    assert calls == [0]


@pytest.mark.parametrize("why, fails, tries", [
    ("Connection reset by peer", 1, 2),  # a read that failed once: the same release again
    ("Connection reset by peer", 9, ls.GPU_TRIES),
    ("Invalid data found when processing input", 9, 1),
])
def test_a_block_of_sound_that_fails_is_made_again_before_the_release_is_blamed(stub, monkeypatch, why, fails, tries):
    monkeypatch.setattr(ls, "GPU_WAIT_S", 0.0)
    calls = []

    def build(S, c):
        calls.append(c)
        if len(calls) <= fails:
            raise sx.ToolError("the donor's track 2 fails in its block: " + why)
        return "built"
    r = _rescue(stub, [], build=build)
    if fails == 1:
        assert r._build_piece(None, 0, "hevc_qsv") == "built"
    else:
        with pytest.raises(sx.ToolError) as ei:
            r._build_piece(None, 0, "hevc_qsv")
        assert ls._blame(ei.value) == "donor"  # not the GPU's
    assert len(calls) == tries


def test_an_encode_that_failed_while_a_read_of_the_release_came_back_cut_is_not_the_gpus_fault(stub, monkeypatch):
    # Whatever the encoder says about an input that ends early, on a GPU encoder the third failure
    # was the GPU's: the stretch held at the same release (_machine) until the time limit, and the
    # next release was never tried.
    monkeypatch.setattr(ls, "GPU_WAIT_S", 0.0)
    bad = {}

    def build(S, c):
        if cut:
            bad[3] = time.monotonic()
        raise sx.ToolError("encoder produced 10 frames, expected 48")
    r = _rescue(stub, [], build=build)
    r._serve = SimpleNamespace(pieces=SimpleNamespace(lock=threading.Lock(), bad=bad, holed={}))
    cut = True
    with pytest.raises(sx.ToolError) as ei:
        r._build_piece(None, 0, "hevc_qsv")
    assert not isinstance(ei.value, ls._GpuGaveUp) and ls._blame(ei.value) == ""  # _again: retried, then the next release
    cut = False  # the cut read was before this piece's tries: the GPU's fault as before
    with pytest.raises(ls._GpuGaveUp):
        r._build_piece(None, 0, "hevc_qsv")


def test_missing_data_seen_before_a_try_does_not_blame_the_release_for_a_later_encode_fault(stub, monkeypatch):
    # the read-ahead may have met the hole minutes ago, in a part this piece never reads
    monkeypatch.setattr(ls, "GPU_WAIT_S", 0.0)
    calls, holed = [], {3: time.monotonic()}

    def build(S, c):
        calls.append(c)
        if now:
            holed[4] = time.monotonic()
        raise sx.ToolError("encoder produced 10 frames, expected 48")
    r = _rescue(stub, [], build=build)
    r._serve = SimpleNamespace(pieces=SimpleNamespace(lock=threading.Lock(), bad={}, holed=holed))
    now = False
    with pytest.raises(ls._GpuGaveUp):
        r._build_piece(None, 0, "hevc_qsv")
    assert len(calls) == ls.GPU_TRIES and not r._holed()
    now = True  # met during this try: the same release would only hand the same hole again
    with pytest.raises(sx.ToolError):
        r._build_piece(None, 0, "hevc_qsv")
    assert len(calls) == ls.GPU_TRIES + 1 and r._holed()


def test_a_piece_that_reads_whole_later_no_longer_counts_as_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(ls, "FETCH_PAUSES", (0.0, 0.0))
    data, short = os.urandom(1000), [3]

    class Reader:
        def read_range(self, remote, off, n):
            short[0] -= 1
            return data[off:off + n - (short[0] >= 0)]
    p = ls._Pieces(Reader(), "/r/x.mkv", len(data), str(tmp_path / "c"), None)
    assert p.piece(0) is None and list(p.holed) == [0]
    assert p.piece(0) == data and not p.holed and not p.bad


def test_a_donor_that_hands_bad_data_goes_to_the_next_release_without_a_retry_on_it(stub, monkeypatch):
    monkeypatch.setattr(ls, "RETRY_PAUSES", (30.0, 30.0))  # a retry on the same release would wait this long
    picks, n = [], [0]

    def build(S, c):
        n[0] += 1
        if n[0] == 1:
            raise sx.ToolError("Invalid data found when processing input")
        return _build(S, c)
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, _picker(picks), encoder=("libx264", "veryfast"),
                  plan=_plan, build=build)
    _run(r, s=5.0)
    assert r.error() is None and picks == [[], ["/r/other1.mkv"]]


def test_a_quick_sync_that_gave_up_leaves_no_other_encoder_and_never_the_cpu_or_a_card(stub, monkeypatch):
    monkeypatch.setitem(ls._GPUS, "hevc", ("hevc_qsv",))
    monkeypatch.setattr(ls, "HOLD_PAUSES", (0.01,))
    r = _rescue(stub, [], encoder=("hevc_qsv", None))
    job = {"state": "planning", "need": set(), "A": 0, "B": 1, "undo": [], "seq": 0}
    r._jobs = [job]
    r._machine(job, ls._GpuGaveUp("hevc_qsv", "device failed"))
    assert r._enc is None


def test_a_file_with_a_piece_built_keeps_its_encoder_and_the_stretch_holds(stub, monkeypatch):
    monkeypatch.setitem(ls._GPUS, "hevc", ("hevc_qsv",))
    monkeypatch.setattr(ls, "HOLD_PAUSES", (0.01,))
    r = _rescue(stub, [], encoder=("hevc_qsv", None))
    job = {"state": "planning", "need": set(), "A": 0, "B": 1, "undo": [], "seq": 0, "built": {0: (1, 2)}}
    r._jobs = [job]
    r._machine(job, ls._GpuGaveUp("hevc_qsv", "device failed"))  # holds 0.01 s, then returns: no error
    assert r._enc is None and job["holds"] == 1  # looked at again, never the CPU


def test_a_held_stretch_is_told_at_its_first_hold_once_per_hold_and_the_error_stands_only_after_the_limit(stub, monkeypatch):
    monkeypatch.setattr(ls, "HOLD_PAUSES", (0.01,))
    monkeypatch.setattr(ls, "GIVE_UP_S", 3600.0)
    told = []
    r = _rescue(stub, [])
    r._on_hold = told.append
    r.failures.append("Refuse: another cut")
    job = {"state": "planning", "need": set(), "A": 0, "B": 1, "undo": [], "seq": 0}
    r._jobs = [job]
    e = ls._NoGpu("no GPU encoder opens")
    r._machine(job, e)
    assert len(told) == 1  # at the first hold: the viewer is stuck at the stretch from then on
    assert "NoGpu" in told[0] and "another cut" in told[0]  # what failed before it is told too
    with pytest.raises(ls._NoGpu):
        while True:
            r._machine(job, e)
            if job["holds"] == 2:  # the time limit passes after the second hold, however slow the machine is
                ls.GIVE_UP_S = 0.0
    assert len(told) == 1 and job["holds"] >= 2
    job.pop("held_since")
    job["holds"] = 0  # as when a piece is written: the stretch moved, so the next hold is a new one
    ls.GIVE_UP_S = 3600.0
    r._machine(job, e)
    assert len(told) == 2


def test_when_no_release_is_left_the_releases_tried_are_asked_again_after_a_pause(stub, monkeypatch):
    monkeypatch.setattr(ls, "HOLD_PAUSES", (0.01,))
    r = _rescue(stub, [])
    r._tried = ["/r/a.mkv", "/r/b.mkv"]
    r._src = r._src_remote = None
    job = {"state": "wait", "need": set(), "A": 0, "B": 1, "undo": [], "seq": 0, "tries": 2}
    r._jobs = [job]
    r._again(job, OSError("no release left"))
    assert r._tried == [] and job["holds"] == 1


def test_a_pick_that_finds_only_the_releases_given_up_on_is_no_error_they_are_asked_again(stub, monkeypatch):
    # the runner's pick raises RescueError when nothing but the releases tried is left: the whole loop, not _again alone
    monkeypatch.setattr(ls, "HOLD_PAUSES", (0.01,))
    monkeypatch.setattr(ls, "RETRY_PAUSES", (30.0, 30.0))  # the pick is not asked again as "the same release"
    picks, told, n = [], [], [0]

    def pick(remote=None, skip=()):
        picks.append(list(skip))
        if skip:
            raise ls.RescueError("the only release left to rebuild from already failed")
        if len(picks) == 3:  # asked again, and it cannot be checked yet: asked once more, no error
            raise ls.RescueError("no release to rebuild from after 0 s: could not be checked")
        return BytesReader(os.urandom(SIZE)), "/r/only.mkv"

    def plan(a, rep, work):
        n[0] += 1
        if n[0] == 1:
            raise sx.Refuse("interval 3 has no room for its other tracks")
        return _plan(a, rep, work)
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=("libx264", "veryfast"),
                  plan=plan, build=_build, on_error=told.append)
    _run(r, s=5.0)
    assert r.error() is None and not told and picks == [[], ["/r/only.mkv"], [], []]
    assert ls.applied(stub.path, ID) == [(5 * KIB, 7 * KIB)]


def test_a_pick_that_finds_no_release_at_all_is_still_the_error(stub, monkeypatch):
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.01, 0.01))
    told = []

    def pick(remote=None, skip=()):
        raise ls.RescueError("no release to rebuild from after 3 s: none")
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=("libx264", "veryfast"),
                  plan=_plan, build=_build, on_error=told.append)
    assert r.take(4)
    r.seen(set(range(14)) - {4})
    t = time.monotonic() + 5.0
    while r.error() is None and time.monotonic() < t:
        time.sleep(0.02)
    r.close()
    assert isinstance(r.error(), ls._NoRelease) and told == [r.error()]


def test_the_time_limit_counts_from_a_failure_after_the_last_progress_not_from_the_first_failure_ever(stub, monkeypatch):
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.01, 0.01))
    monkeypatch.setattr(ls, "GIVE_UP_S", 0.3)
    calls = [0]

    def build(S, c):
        calls[0] += 1
        if calls[0] in (1, 3):
            raise OSError("a read failed")  # a fault that may pass
        if calls[0] == 2:
            time.sleep(0.4)  # a long piece: longer than the limit since the first failure
        return _build(S, c)
    r = _rescue(stub, [], build=build)
    _run(r)
    assert r.error() is None and calls[0] >= 4


def _ramp_ats(stub, wish, monkeypatch, refuse_first=False, join_b=None, build=_build):
    """the ramp_at each plan call sees; the viewer is at wish[0] when the call is made"""
    seen = []
    monkeypatch.setattr(sx, "chunk_span", lambda S, c: S.chunks[c])
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.01, 0.01))

    def plan(a, rep, work):
        seen.append((a.to, a.ramp_at))
        wish[0] = 5 * KIB + 100  # the viewer moves on after the first look
        if refuse_first and len(seen) == 1:
            raise sx.Refuse("replacement does not line up after the gap (900 ms, confidence 0.80): other cut or speed")
        if a.to == join_b:
            raise sx.JoinRefuse("the picture at the end of the gap is not an IDR")
        return _plan(a, rep, work)
    r = _rescue(stub, [], build=build)
    r._plan, r._want = plan, lambda: wish[0]
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        _wait(r)
    finally:
        r.close()
    return seen


def test_without_a_viewer_the_ramp_stays_at_the_stretch_start(stub, monkeypatch):
    assert _ramp_ats(stub, [None], monkeypatch) == [(7 * KIB, None)]


def test_a_viewer_at_the_first_byte_of_the_stretch_counts_as_inside(stub, monkeypatch):
    assert _ramp_ats(stub, [5 * KIB], monkeypatch) == [(7 * KIB, 5 * KIB)]


def test_a_retry_with_nothing_written_starts_the_ramp_where_the_viewer_is_now(stub, monkeypatch):
    assert _ramp_ats(stub, [6 * KIB], monkeypatch, refuse_first=True) == [(7 * KIB, 6 * KIB), (7 * KIB, 5 * KIB + 100)]


def test_a_retry_over_written_pieces_keeps_their_cut(stub, monkeypatch):
    order = []

    def build(S, c):
        order.append(c)
        if len(order) == 2:
            raise OSError("a read of the replacement failed")
        return _build(S, c)
    assert _ramp_ats(stub, [6 * KIB], monkeypatch, build=build) == [(7 * KIB, 6 * KIB)] * 2
    assert len(order) == 3  # the written piece was not built again


def test_a_widened_stretch_does_not_inherit_the_ramp_start(stub, monkeypatch):
    # the viewer moved before the widened plan: it has its own ramp_at, not the first job's
    assert _ramp_ats(stub, [6 * KIB], monkeypatch, join_b=7 * KIB) == [(7 * KIB, 6 * KIB), (9 * KIB, 5 * KIB + 100)]


def _hold_in_thread(r, job, e):
    """runs _machine (a hold) on a thread; returns (thread, errors it ended with) once it sits"""
    import threading
    import time
    got = []

    def hold():
        try:
            r._machine(job, e)
        except BaseException as x:  # noqa: BLE001
            got.append(x)
    t = threading.Thread(target=hold, daemon=True)
    t.start()
    until = time.time() + 5
    while not r.holding() and time.time() < until:
        time.sleep(0.01)
    assert r.holding()
    return t, got


def test_a_hold_told_to_give_way_ends_with_its_error_and_outside_a_hold_does_nothing(stub, monkeypatch):
    monkeypatch.setattr(ls, "HOLD_PAUSES", (30.0,))
    r = _rescue(stub, [])
    job = {"state": "planning", "need": set(), "A": 0, "B": 1, "undo": [], "seq": 0}
    r._jobs = [job]
    r.give_way()  # not in a hold: nothing
    assert not r.holding() and not r._give
    e = ls._NoGpu("no GPU encoder opens")
    t, got = _hold_in_thread(r, job, e)
    r.give_way()
    t.join(5)
    assert got == [e] and not r.holding()
    r.give_way()
    assert r._give  # told again after the hold: the first word stands


def test_a_short_retry_pause_is_no_hold(stub, monkeypatch):
    """Giving way costs every rebuilt piece: a rebuild that goes on by itself in seconds is not asked to."""
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.5, 0.5))
    r, seen = _rescue(stub, []), []
    job = {"state": "building", "need": set(), "A": 0, "B": 1, "undo": [], "seq": 0, "built": {0: (0, 1)}}
    r._jobs.append(job)
    t = threading.Thread(target=lambda: seen.append(r._again(job, OSError(5, "one read of the replacement failed"))))
    t.start()
    while t.is_alive():
        assert not r.holding()
        r.give_way()
        time.sleep(0.01)
    assert seen == [None]  # it goes on


def test_a_retry_pause_with_nothing_rebuilt_yet_gives_way(stub, monkeypatch):
    monkeypatch.setattr(ls, "RETRY_PAUSES", (30.0, 30.0))
    r, e, got = _rescue(stub, []), OSError(5, "one read of the replacement failed"), []
    job = {"state": "building", "need": set(), "A": 0, "B": 1, "undo": [], "seq": 0}
    r._jobs.append(job)

    def again():
        try:
            r._again(job, e)
        except OSError as x:
            got.append(x)
    t = threading.Thread(target=again)
    t.start()
    until = time.monotonic() + 10
    while not r.holding() and time.monotonic() < until:
        time.sleep(0.01)
    r.give_way()
    t.join(10)
    assert got == [e]


def test_a_first_pick_that_waits_gives_way_too_and_sends_no_alert(stub, monkeypatch):
    monkeypatch.setattr(ls, "RETRY_PAUSES", (30.0, 30.0))
    told = []

    def pick(remote=None, skip=()):
        raise OSError("the indexer did not answer")
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, pick, encoder=("libx264", "veryfast"),
                  plan=_plan, build=_build, on_error=told.append)
    try:
        assert r.take(4)
        r.seen(set(range(14)) - {4})
        until = time.monotonic() + 5
        while not r.holding() and time.monotonic() < until:
            time.sleep(0.01)
        r.give_way()
        while r.error() is None and time.monotonic() < until:
            time.sleep(0.01)
        r._thread.join(5)  # an alert would come after the error
        assert isinstance(r.error(), OSError) and told == []
    finally:
        r.close()


def test_close_ends_a_hold_at_once_without_an_error(stub, monkeypatch):
    monkeypatch.setattr(ls, "HOLD_PAUSES", (30.0,))
    r = _rescue(stub, [])
    job = {"state": "planning", "need": set(), "A": 0, "B": 1, "undo": [], "seq": 0}
    r._jobs = [job]
    t, got = _hold_in_thread(r, job, ls._NoGpu("x"))
    r.close()
    t.join(5)
    assert not t.is_alive() and r.error() is None and [type(x) for x in got] == [ls._Stopped]


@pytest.fixture
def ssd(tmp_path, monkeypatch):
    (tmp_path / "ssd").mkdir()
    monkeypatch.setenv("TIERING_DB", str(tmp_path / "ssd" / "state.db"))
    monkeypatch.setattr(ls.shutil, "disk_usage", lambda p: SimpleNamespace(free=1 << 50))  # the sandbox disk is small
    return str(tmp_path / "ssd" / "stitch-work" / ID)


def test_the_rebuild_folder_lies_on_the_state_ssd_and_without_it_beside_the_stub(stub, ssd, monkeypatch):
    assert ls.work_dir(stub.path, ID) == ssd
    r = _rescue(stub, [])
    assert r.work == ssd
    monkeypatch.delenv("TIERING_DB")
    assert ls.work_dir(stub.path, ID) == os.path.join(os.path.dirname(stub.path), f".stitch-{ID}")


def test_a_record_beside_the_stub_is_found_where_it_lies_whatever_the_room(stub, ssd, monkeypatch):
    old = os.path.join(os.path.dirname(stub.path), f".stitch-{ID}")
    os.makedirs(old)
    with open(os.path.join(old, ls.STATE), "w") as f:
        json.dump({"id": ID, "jobs": []}, f)
    assert ls.work_dir(stub.path, ID) == old and ls.load_state(stub.path, ID) == {"id": ID, "jobs": []}
    os.makedirs(ssd)
    with open(os.path.join(ssd, ls.STATE), "w") as f:  # a newer one on the SSD wins
        json.dump({"id": ID, "jobs": [], "new": 1}, f)
    os.utime(os.path.join(old, ls.STATE), (1, 1))
    assert ls.work_dir(stub.path, ID) == ssd


def test_too_little_room_on_the_ssd_puts_the_folder_beside_the_stub(stub, ssd, monkeypatch):
    free = [ls.SSD_RESERVE + ls.WORK_MARGIN + ls.SERVE_KEEP - 1]  # room for the cache too
    monkeypatch.setattr(ls.shutil, "disk_usage", lambda p: SimpleNamespace(free=free[0]))
    assert ls.work_dir(stub.path, ID).endswith(f".stitch-{ID}")
    free[0] += 1
    assert ls.work_dir(stub.path, ID) == ssd


def test_drop_removes_both_places(stub, ssd):
    old = os.path.join(os.path.dirname(stub.path), f".stitch-{ID}")
    for d in (old, ssd):
        os.makedirs(d)
    ls.drop(stub.path, ID)
    assert not os.path.exists(old) and not os.path.exists(ssd)


def test_the_cache_leaves_the_ssd_reserve_free_and_the_fills_room_on_the_stubs_disk(stub, ssd, monkeypatch):
    r = _rescue(stub, [])
    os.makedirs(r.work)
    (ssd_dir, ssd_floor), (stub_dir, stub_floor) = r._floor()
    assert ssd_dir == r.work and ssd_floor >= ls.SSD_RESERVE and stub_dir == os.path.dirname(stub.path)
    free = {ssd_dir: ssd_floor + 10, stub_dir: stub_floor + 10}
    monkeypatch.setattr(ls.shutil, "disk_usage", lambda p: SimpleNamespace(free=free[p]))
    pc = ls._Pieces(None, "/r/x", 100, os.path.join(r.work, "x.part"), r._floor)
    assert pc._room(10) and not pc._room(11)
    free[stub_dir] = stub_floor - 1
    assert not pc._room(1)


def test_a_slow_piece_names_its_longest_steps_wherever_they_are(caplog):
    now = time.time()
    steps = [(now - 30 + i * 0.01, "quick") for i in range(80)] + [(now - 20, "encode"), (now - 2, "join")]
    me = SimpleNamespace(id=ID, _src_stats=lambda: None)
    with caplog.at_level("INFO"):
        ls.Rescue._slow_piece(me, SimpleNamespace(steps=steps), 2, 40.0, [3.0], None)
    assert "longest: 18.0 s encode (+10.0), 10.0 s before the first step (+-10.0), 9.2 s quick" in caplog.text


def test_a_long_tool_error_is_logged_at_both_ends():
    # Dr. No: the log kept only ffmpeg's first (harmless) warning and never the line that said why
    t = ls._why_ends(Exception("[matroska] Could not find codec parameters " + "x" * 900 + " the real cause: bad"))
    assert t.startswith("[matroska] Could not find") and t.endswith("the real cause: bad") and " ... " in t
    assert ls._why_ends(Exception("short")) == "short"


def test_a_live_rebuild_reads_the_release_as_a_viewer(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(ls.pacing, "ask", lambda n, watched=False: asked.append((n, watched)))
    data = os.urandom(3 * sx.HttpFile.BLOCK + 12345)
    s = ls._Serve(BytesReader(data), "/remote/Some Name.mkv", len(data), str(tmp_path))
    try:
        with sx.HttpFile(s.url) as f:
            assert f.read(5000) == data[:5000]
    finally:
        s.close()
    assert asked and all(w is True for _, w in asked)


# ---- a stretch filled with the other release's own pictures (copied.py)

def _pictures_run(stub, monkeypatch, plan, alone=lambda: True, build=_build, encoder=("libx264", "veryfast"), on="1"):
    """(rescue, what each plan was asked: (A, B in KiB, may the release's pictures be taken, may the ends move)) of a run"""
    monkeypatch.setenv("TIERING_COPY_PICTURES", on)
    asked = []

    def planned(a, rep, work):
        asked.append((a.at // KIB, a.to // KIB, a.pictures, a.may_move is not None))
        S = plan(a, rep, work)
        S.enc, S.copy_video = (copied.ENC, True) if a.pictures and getattr(S, "enc", 1) else ("h264_qsv", False)
        return S
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, _picker([]), encoder=encoder, plan=planned, build=build, alone=alone)
    with open(stub.fpath, "w") as f:
        f.writelines("%d\n" % _off(k) for k in range(14) if k != 4)
    _run(r)
    assert r.error() is None and _net(stub.fpath)[1] == set()
    return r, asked


def _further_out(a, rep, work):
    if a.may_move:
        assert a.may_move == (KIB, 15 * KIB)
        raise copied.MoveEnds(3 * KIB, 9 * KIB)
    return _plan(a, rep, work)


def test_the_ends_move_out_to_where_both_files_have_a_jump_point_while_nobody_reads(stub, monkeypatch):
    r, asked = _pictures_run(stub, monkeypatch, _further_out)
    assert asked == [(5, 7, True, True), (3, 9, True, False)]
    assert ls.applied(stub.path, ID) == [(3 * KIB, 9 * KIB)] and r.report[0]["encoder"] == "copied pictures"


@pytest.mark.parametrize("answers", [[False], [True, False]])  # a reader from the start, one who came during the plan
def test_the_ends_stay_while_somebody_has_the_file_open(stub, monkeypatch, answers):
    left = list(answers)
    r, asked = _pictures_run(stub, monkeypatch, _further_out, alone=lambda: left.pop(0) if left else False)
    assert asked == [(5, 7, True, x) for x in answers if x] + [(5, 7, True, False)]
    assert ls.applied(stub.path, ID) == [(5 * KIB, 7 * KIB)]


def test_ends_moved_for_pictures_go_back_for_one_who_comes_then(stub, monkeypatch):
    left = [True, True]  # at the first plan and at the move; then somebody opens the file
    _r, asked = _pictures_run(stub, monkeypatch, _further_out, alone=lambda: left.pop(0) if left else False)
    assert asked == [(5, 7, True, True), (5, 7, False, False)]  # no plan of the longer stretch
    assert ls.applied(stub.path, ID) == [(5 * KIB, 7 * KIB)]


def test_ends_moved_for_pictures_that_do_not_fit_go_back(stub, monkeypatch):
    def plan(a, rep, work):
        S = _further_out(a, rep, work)
        S.enc = None  # an encode after all
        return S
    _r, asked = _pictures_run(stub, monkeypatch, plan)
    assert [x[:2] for x in asked] == [(5, 7), (3, 9), (5, 7)] and asked[2][3] is False
    assert ls.applied(stub.path, ID) == [(5 * KIB, 7 * KIB)]
    got = open(stub.path, "rb").read()
    assert got[3 * KIB:5 * KIB] == stub.data[3 * KIB:5 * KIB] and got[7 * KIB:9 * KIB] == stub.data[7 * KIB:9 * KIB]


def test_pictures_that_do_not_fit_beside_the_sound_give_way_to_an_encode(stub, monkeypatch):
    def plan(a, rep, work):
        if a.pictures:
            raise copied.NotCopied("its pictures and the sound do not fit")
        return _plan(a, rep, work)
    r, asked = _pictures_run(stub, monkeypatch, plan)
    assert [x[2] for x in asked] == [True, False] and r.report[0]["encoder"] == "h264_qsv" and not r.failures


def test_refused_pictures_are_not_read_again_by_a_retry(stub, monkeypatch):
    def plan(a, rep, work):
        if a.pictures:
            a.refused = "they take more room"
            raise OSError("a read that may pass")
        return _plan(a, rep, work)
    monkeypatch.setattr(ls, "RETRY_PAUSES", (0.0,))
    _r, asked = _pictures_run(stub, monkeypatch, plan)
    assert [x[2] for x in asked] == [True, False]


def test_pieces_of_copied_pictures_are_all_made_by_one_try(stub, monkeypatch):
    calls = []
    r, asked = _pictures_run(stub, monkeypatch, _plan, build=_fails_second_piece(calls))
    assert calls == [0, 1, 0, 1]
    # the next release's own pictures never stand behind those of the first, which a viewer may have read
    assert [x[2] for x in asked] == [True, False] and r.report[0]["encoder"] == "h264_qsv"


def test_the_plan_is_told_who_waits_in_the_stretch(stub, monkeypatch):
    _half_chunk_cues(monkeypatch)  # the stretch is [4.5, 6.5): a reader waits at the start of a chunk, and the first one starts before it
    told, at = [], [None]

    def plan(a, rep, work):
        for at[0] in (None, 3 * KIB, 4 * KIB, 5 * KIB, 6 * KIB, 7 * KIB):
            told.append(a.waits())
        return _plan(a, rep, work)
    prev = ls.Rescue
    monkeypatch.setattr(ls, "Rescue", lambda *a, **k: prev(*a, want=lambda: at[0], **k))
    _pictures_run(stub, monkeypatch, plan)
    assert told == [False, False, True, True, True, False]


@pytest.mark.parametrize("how, may", [
    ({}, False),  # a record from before these were kept: the pieces may be encoded ones
    ({"built_copy": False, "built_by": "/r/kept.mkv"}, False),
    ({"built_copy": copied.ENC, "built_by": "/r/gone.mkv"}, False),
    ({"built_copy": copied.ENC, "built_by": "/r/kept.mkv"}, True),
    ({"built_copy": copied.ENC, "built_by": "/r/kept.mkv", "encode": "/r/kept.mkv"}, False),  # they did not fit
])
def test_after_a_restart_pictures_stand_only_behind_their_own(stub, how, may):
    rec = {**_record(stub, 5 * KIB, 7 * KIB, "building"), **how}
    _write_record(stub, "/r/kept.mkv", [rec])
    assert {k: v for k, v in ls._job_record(ls._job_from(rec)).items() if k in how} == how
    asked, kept = [], []

    def plan(a, rep, work):
        asked.append(a.pictures)
        S = _plan(a, rep, work)
        S.enc, S.copy_video = (copied.ENC, True) if a.pictures else ("h264_qsv", False)
        return S

    def build(S, c):  # no piece is written before the record tells how it is made
        kept.append([j.get("built_copy") for j in json.load(open(os.path.join(ls.work_dir(stub.path, ID), ls.STATE)))["jobs"]])
        return _build(S, c)
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, lambda remote=None, skip=(): (BytesReader(os.urandom(SIZE)), remote),
                  encoder=("libx264", "veryfast"), plan=plan, build=build, pictures=lambda: True)
    _run(r)
    assert r.error() is None and asked == [may] and kept[-1] == [copied.ENC if may else False]


def _no_chip(monkeypatch):
    prev = sx.open_layout

    def lay(path):
        m = prev(path)
        m.tracks, m.vtrack, m.f = {1: {"codec": "V_MPEG4/ISO/AVC"}}, 1, SimpleNamespace(close=lambda: None)
        return m

    def none(codec):
        raise ls._NoChip("no video rebuild is possible")
    monkeypatch.setattr(sx, "open_layout", lay)
    monkeypatch.setattr(ls, "pick_encoder", none)


def test_copied_pictures_need_no_chip(stub, monkeypatch):
    _no_chip(monkeypatch)
    r, asked = _pictures_run(stub, monkeypatch, _plan, encoder=None)
    assert len(asked) == 1 and r.report[0]["encoder"] == "copied pictures"


def test_refused_pictures_without_a_chip_leave_the_hosts_fault_standing(stub, monkeypatch):
    _no_chip(monkeypatch)
    monkeypatch.setenv("TIERING_COPY_PICTURES", "1")
    asked = []

    def refused(a, rep, work):
        asked.append(a.waits)  # None: no viewer's encode is held up, so the whole stretch may be read
        a.refused = "they take more room"
        raise sx.OrigRefuse("no GPU encoder is open")
    r = ls.Rescue(stub.row, stub.path, stub.fpath, KIB, 14, _picker([]), plan=refused, build=_build)
    _run(r)
    assert isinstance(r.error(), ls._NoChip) and asked == [None]


def test_copied_pictures_are_off_unless_asked_for(stub, monkeypatch):
    _r, asked = _pictures_run(stub, monkeypatch, _further_out, on="0")
    assert asked == [(5, 7, False, False)]


def test_a_films_rebuild_asks_the_setting_or_its_own_test_entry_and_who_has_it_open(stub, monkeypatch, tmp_path):
    from tiering.offload import runner as R
    monkeypatch.delenv("TIERING_COPY_PICTURES", raising=False)
    monkeypatch.setattr(R, "TEST_COPY_FILE", str(tmp_path / "copy.json"))
    holders, asked = [[]], []
    monkeypatch.setattr(ops, "scan_open_holders", lambda p, ignore_comm: asked.append((p, ignore_comm)) or holders[0])
    r = R.LiveStitch(SimpleNamespace(db="unused", alerts="", alert_channel=None)).make(stub.row, stub.path, stub.fpath, KIB, 14, None)
    try:
        assert not r._pictures() and r._quiet()
        assert asked == [(stub.path, ("ffmpeg", "ffprobe"))]  # a player's reads hold it through tierfs: counted
        holders[0] = [4711]
        assert not r._quiet()
        (tmp_path / "copy.json").write_text(json.dumps({ID: True}))
        assert r._pictures()
        (tmp_path / "copy.json").write_text("{}")
        monkeypatch.setenv("TIERING_COPY_PICTURES", "1")
        assert r._pictures()
        monkeypatch.setattr(R, "_test_holdcopy", lambda id: id == ID)
        assert not r._pictures()  # a class test's row: the encode is what it proves
        (tmp_path / "copy.json").write_text(json.dumps({ID: True}))
        assert r._pictures()
    finally:
        r.close()
