"""A swap's whole-file proof read keeps a checkpoint, so a rollback does not restart it at byte 0."""
import hashlib
import os
import sys
import threading

import pytest  # noqa: F401

from test_substitute import DATA, MIB, NEW_REMOTE, _forget_lazy_imports, man, new_row, world  # noqa: F401


def _ready(tmp_path, monkeypatch, sub, **kw):
    d = tmp_path / sub
    d.mkdir()
    w = world(d, monkeypatch, **kw)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    monkeypatch.setattr(w.sub, "HASH_RECHECK_CHUNKS", 2)
    return w, new_row(w)


def _stop_after(w, n):
    """Set a stop event once n chunks have been read; returns the event."""
    ev, real = threading.Event(), w.deps.reader.read_range

    def rr(remote, off, k):
        if len(w.deps.reader.reads) >= n:
            ev.set()
        return real(remote, off, k)
    w.deps.reader.read_range = rr
    return ev


def _result(w, row):
    r = w.st.get(w.db, row["id"])
    return r["sha256"], open(os.path.join(str(w.tmp / "man"), f"{row['id']}.chunks"), "rb").read()


def _cks(w):
    return w.st.kv_list(w.db, w.sub.HASHCK)


def test_a_stopped_build_resumes_to_the_same_proof(tmp_path, monkeypatch):
    a, ra = _ready(tmp_path, monkeypatch, "a")
    assert a.sub.hash_build(a.db, ra["id"], a.deps) is True
    want = _result(a, ra)
    assert want[0] == hashlib.sha256(DATA).hexdigest()
    b, rb = _ready(tmp_path, monkeypatch, "b")
    ev, out = _stop_after(b, 7), {}
    assert b.sub.hash_build(b.db, rb["id"], b.deps, stop=ev, out=out) is False
    assert out["kind"] == "stop" and len(_cks(b)) == 1
    b.deps.reader.reads.clear()
    del b.deps.reader.read_range  # the real one again
    assert b.sub.hash_build(b.db, rb["id"], b.deps) is True
    assert min(off for _, off, _ in b.deps.reader.reads) > rb["head_len"]  # not from byte 0
    assert _result(b, rb) == want and _cks(b) == {}


def _stopped(tmp_path, monkeypatch, n=7):
    w, row = _ready(tmp_path, monkeypatch, "w")
    assert w.sub.hash_build(w.db, row["id"], w.deps, stop=_stop_after(w, n)) is False
    del w.deps.reader.read_range
    w.deps.reader.reads.clear()
    (k, ck), = _cks(w).items()
    return w, row, k, ck


@pytest.mark.parametrize("field,val", [("size", 1), ("remote", "/x"), ("head_b3", "00"), ("tail_b3", "00")])
def test_a_checkpoint_for_another_release_is_ignored(tmp_path, monkeypatch, field, val):
    w, row, k, ck = _stopped(tmp_path, monkeypatch)
    w.st.kv_set(w.db, w.sub.HASHCK + k, {**ck, field: val})
    assert w.sub.hash_build(w.db, row["id"], w.deps) is True
    assert w.deps.reader.reads[0][1] == row["head_len"]  # read again from the start
    assert _result(w, row)[0] == hashlib.sha256(DATA).hexdigest()


def test_a_proof_failure_drops_the_checkpoint_busy_and_stop_keep_it(tmp_path, monkeypatch):
    w, row, k, ck = _stopped(tmp_path, monkeypatch)
    w.deps.plex_idle = lambda: False
    out = {}
    assert w.sub.hash_build(w.db, row["id"], w.deps, out=out) is None and out["kind"] == "busy"
    assert k in _cks(w)
    w.deps.plex_idle = None
    real = w.deps.reader.read_range
    w.deps.reader.read_range = lambda r, off, n: b"\0" * n if off > ck["off"] else real(r, off, n)
    out = {}
    assert w.sub.hash_build(w.db, row["id"], w.deps, out=out) is False and out["kind"] == "proof"
    assert _cks(w) == {}


def test_a_fault_that_is_not_the_releases_keeps_the_checkpoint(tmp_path, monkeypatch):
    # the state db failing midway says nothing of the release: no proof, the progress stays
    import sqlite3
    w, row, k, ck = _stopped(tmp_path, monkeypatch)
    monkeypatch.setattr(w.sub, "HASH_RECHECK_CHUNKS", 1)
    real, calls = w.st.get, []

    def get(db, id):
        calls.append(id)
        if len(calls) > 1:
            raise sqlite3.OperationalError("database is locked")
        return real(db, id)
    monkeypatch.setattr(w.st, "get", get)
    out = {}
    assert w.sub.hash_build(w.db, row["id"], w.deps, out=out) is False and out["kind"] == "fault"
    assert _cks(w)[k]["off"] > ck["off"]
    ev = [e for e in w.st.events(w.db, row["id"]) if e["kind"] == "substitute_hash_failed"]
    assert ev[-1]["detail"]["cause"] == "fault"
    # the runner alerts with _once(kind, id, **detail): a detail key of one of those names raises there
    assert not {"kind", "id", "ts"} & set(ev[-1]["detail"])


def test_a_stub_tail_that_changed_is_a_fault_and_the_checkpoint_stays_usable(tmp_path, monkeypatch):
    # the stub's own bytes are not the release: no proof; and no checkpoint with tail bytes in its SHA state
    w, row, k, ck = _stopped(tmp_path, monkeypatch)
    with open(row["stub_path"], "r+b") as f:
        f.seek(row["size"] - 1)
        keep = f.read(1)
        f.seek(row["size"] - 1)
        f.write(bytes([keep[0] ^ 1]))
    out = {}
    assert w.sub.hash_build(w.db, row["id"], w.deps, out=out) is False and out["kind"] == "fault"
    with open(row["stub_path"], "r+b") as f:
        f.seek(row["size"] - 1)
        f.write(keep)
    assert w.sub.hash_build(w.db, row["id"], w.deps) is True
    assert _result(w, row)[0] == hashlib.sha256(DATA).hexdigest()


def test_old_checkpoints_are_removed_when_one_is_written(tmp_path, monkeypatch):
    w, row, k, ck = _stopped(tmp_path, monkeypatch, 3)
    w.st.kv_set(w.db, w.sub.HASHCK + "old", {**ck, "ts": 1.0})
    assert w.sub.hash_build(w.db, row["id"], w.deps, stop=_stop_after(w, 2)) is False
    assert "old" not in _cks(w)


def test_without_libcrypto_it_still_hashes_and_keeps_no_checkpoint(tmp_path, monkeypatch):
    from offload import sha256resume
    monkeypatch.setattr(sha256resume, "_L", None)
    w, row = _ready(tmp_path, monkeypatch, "n")
    assert w.sub.hash_build(w.db, row["id"], w.deps, stop=_stop_after(w, 7)) is False
    assert _cks(w) == {}
    del w.deps.reader.read_range
    assert w.sub.hash_build(w.db, row["id"], w.deps) is True
    assert _result(w, row)[0] == hashlib.sha256(DATA).hexdigest()


def test_the_ctypes_sha_matches_hashlib_and_restores():
    from offload import sha256resume as s
    if s._L is None:
        pytest.skip("no usable libcrypto here")
    a = s.new()
    a.update(b"x" * 1000)
    b = s.new(a.state())
    b.update(b"y" * 77)
    assert b.hexdigest() == hashlib.sha256(b"x" * 1000 + b"y" * 77).hexdigest()
    assert a.hexdigest() == hashlib.sha256(b"x" * 1000).hexdigest()
    assert s.new(b"short") is None


def test_a_saved_state_whose_block_count_is_out_of_range_is_not_restored():
    from offload import sha256resume as s
    if s._L is None:
        pytest.skip("no usable libcrypto here")
    a = s.new()
    a.update(b"x" * 1000)
    bad = bytearray(a.state())
    bad[104:108] = (200).to_bytes(4, sys.byteorder)  # a damaged checkpoint: the next update would copy out of bounds
    assert s.new(bytes(bad)) is None  # no checkpoint: the callers hash again from the start
    assert s.new(a.state()).hexdigest() == hashlib.sha256(b"x" * 1000).hexdigest()
