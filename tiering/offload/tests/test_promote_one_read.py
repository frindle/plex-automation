"""Step 2 of a stitched promote reads the stub once: the same pass gives the whole-file sha256
and the per-chunk check, with the answers the two passes gave."""
import hashlib
import io
import json
import os

import blake3
import pytest

from tiering.offload import ops
from tiering.offload.tests.test_livestitch import FakeRescue, _dead_reader, _no_fetch_pauses, env  # noqa: F401

CS, HL, TL, N = 1024, 2048, 1500, 6


def test_step_2_of_a_stitched_promote_reads_the_stub_once(env, monkeypatch):  # noqa: F811
    reader, row = _dead_reader(env)
    read, on = [0], [False]
    real_record = ops._record

    def record(db, id, step, *a):
        on[0] = step == 1  # from the fill's end to the recorded hash: step 2 alone
        return real_record(db, id, step, *a)

    class Counting(io.BufferedReader):
        def read(self, n=-1):
            b = super().read(n)
            read[0] += len(b) if on[0] else 0
            return b

    def counting_open(path, mode="r", *a, **kw):
        if mode == "rb" and os.path.realpath(path) == os.path.realpath(env.stub):
            return Counting(io.FileIO(path))
        return open(path, mode, *a, **kw)
    monkeypatch.setattr(ops, "_record", record)
    monkeypatch.setattr(ops, "open", counting_open, raising=False)
    r = env.promote(reader, urgent=lambda: True, rescue=FakeRescue(straddle=True))
    assert r.ok and r.state == "whole", r
    assert read[0] == row["size"]


class Stub:
    """A stitched stub on disk: its manifest, chunk list, one stretch over chunk 2 and the first
    half of chunk 3, and the hash the rebuild kept for the other half."""

    def __init__(self, tmp):
        self.orig = os.urandom(HL + N * CS + TL)
        self.size = len(self.orig)
        self.a, self.b = HL + 2 * CS, HL + 3 * CS + CS // 2
        self.path, self.mpath, self.cpath = (str(tmp / n) for n in ("s.mkv", "m.json", "c.chunks"))
        blob = b"".join(blake3.blake3(self.orig[HL + k * CS:HL + (k + 1) * CS]).digest() for k in range(N))
        with open(self.cpath, "wb") as f:
            f.write(blob)
        with open(self.mpath, "w") as f:
            json.dump({"chunk_size": CS, "chunks_b3": blake3.blake3(blob).hexdigest(),
                       "head_b3": blake3.blake3(self.orig[:HL]).hexdigest(),
                       "tail_b3": blake3.blake3(self.orig[-TL:]).hexdigest()}, f)
        self.edges = {(self.b, HL + 4 * CS): blake3.blake3(self.orig[self.b:HL + 4 * CS]).hexdigest()}
        self.row = {"size": self.size, "head_len": HL, "tail_len": TL, "sha256": hashlib.sha256(self.orig).hexdigest()}
        self.data = bytearray(self.orig[:self.a] + b"\x5a" * (self.b - self.a) + self.orig[self.b:])

    def check(self, undo=(), stop=None, spans=None):
        with open(self.path, "wb") as f:
            f.write(self.data)
        got, why = ops._sha256_stitched(self.path, self.row, self.mpath, self.cpath,
                                        spans or [(self.a, self.b)], undo, self.edges, stop)
        assert got == hashlib.sha256(self.data).hexdigest()  # always the file as it is
        return why

    def flip(self, pos):
        self.data[pos] ^= 0xFF


@pytest.fixture
def stub(tmp_path):
    return Stub(tmp_path)


def test_a_stitched_stub_with_every_other_byte_original_passes(stub):
    assert stub.check() == ""


def test_a_patch_with_its_original_byte_kept_passes_and_the_hash_is_the_patched_file(stub):
    stub.flip(HL + 5)
    assert stub.check(undo=[(HL + 5, stub.orig[HL + 5])]) == ""


@pytest.mark.parametrize("pos, why", [
    (7, "head differs from the original"),
    (-7, "tail differs from the original"),
    (HL + 5 * CS + 1, f"chunk at {HL + 5 * CS} differs from the original"),
    (HL + 3 * CS + CS // 2 + 1, f"bytes at {HL + 3 * CS + CS // 2} beside a stretch differ from the original"),
])
def test_a_changed_byte_is_named_as_before(stub, pos, why):
    stub.flip(pos)
    assert stub.check() == why


def test_the_order_of_the_answers_is_the_old_one_ends_first_then_the_lowest_chunk(stub):
    for pos in (HL + 5 * CS, HL + 1, -1):
        stub.flip(pos)
    assert stub.check() == "tail differs from the original"
    stub.flip(-1)
    assert stub.check() == f"chunk at {HL} differs from the original"
    stub.flip(3)
    assert stub.check() == "head differs from the original"


def test_two_stretches_in_one_chunk_and_an_unrecorded_edge_are_refused(stub):
    two = [(stub.a, stub.a + 10), (stub.a + 20, stub.b)]
    assert stub.check(spans=two) == f"chunk at {stub.a} holds bytes of two stretches"
    stub.edges.clear()
    assert stub.check() == f"bytes at {stub.b} beside a stretch differ from the original"


def test_a_short_stub_raises_at_an_end_and_a_short_chunk_differs(stub):
    del stub.data[-10:]
    with pytest.raises(ops.OpsError, match="short read hashing range"):
        stub.check()
    with open(stub.mpath) as f:
        man = json.load(f)
    with open(stub.mpath, "w") as f:  # no tail to hash: the last chunk is the short one
        json.dump({**man, "tail_b3": blake3.blake3(b"").hexdigest()}, f)
    stub.row["tail_len"], stub.data = 0, stub.data[:HL + 5 * CS + 3]
    assert stub.check() == f"chunk at {HL + 5 * CS} differs from the original"


def test_the_row_s_own_hash_is_not_judged_and_a_stop_ends_the_read(stub):
    stub.flip(7)
    stub.row["sha256"] = hashlib.sha256(stub.data).hexdigest()  # a resumed step 2: the stitched hash was kept
    assert stub.check() == ""
    with pytest.raises(ops.Stopping):
        stub.check(stop=lambda: True)


def test_an_unreadable_manifest_still_gives_the_hash(stub):
    os.unlink(stub.mpath)
    assert stub.check().startswith("manifest or chunk list unreadable")
