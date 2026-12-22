"""A chunk that reads wrong twice in a row (AltMount zero-fills a segment it did not fetch
in time) is read again after a pause; only wrong reads after every pause are a mismatch."""
import os
import sys
import threading
import time
import types

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import blake3  # noqa: E402

GOOD = bytes(range(64))


class Reader:
    def __init__(self, bad_reads):
        self.bad, self.reads = bad_reads, 0

    def read_range(self, path, off, n):
        self.reads += 1
        return bytes(n) if self.reads <= self.bad else GOOD


def test_transient_zero_fill_is_read_again_after_a_pause(monkeypatch):
    from tiering.offload import ops  # lazily: test_runner swaps offload.ops in sys.modules
    sleeps = []
    monkeypatch.setattr(ops, "_sleep", sleeps.append)
    monkeypatch.setattr(ops, "MISMATCH_PAUSES", (2.0, 10.0, 30.0))
    r = Reader(2)
    assert ops._fetch_chunk(r, "/x", 0, 64, blake3.blake3(GOOD).digest(), 30.0) == GOOD
    assert r.reads == 3 and len(sleeps) == 2 and all(s > 0 for s in sleeps)


def test_wrong_after_every_pause_is_a_mismatch(monkeypatch):
    from tiering.offload import ops
    sleeps = []
    monkeypatch.setattr(ops, "_sleep", sleeps.append)
    monkeypatch.setattr(ops, "MISMATCH_PAUSES", (2.0, 10.0, 30.0))
    r = Reader(99)
    with pytest.raises(ops.ChunkMismatch):
        ops._fetch_chunk(r, "/x", 0, 64, blake3.blake3(GOOD).digest(), 30.0)
    assert r.reads == len(ops.MISMATCH_PAUSES) + 1 and sleeps == pytest.approx(list(ops.MISMATCH_PAUSES), abs=0.5)


class ArticleReader(Reader):
    """The copy reads wrong every time; its articles (read_articles) give `arts`."""

    def __init__(self, arts):
        super().__init__(99)
        self.arts, self.asked = arts, 0

    def read_articles(self, path, off, n):
        self.asked += 1
        if isinstance(self.arts, Exception):
            raise self.arts
        return self.arts


def test_a_wrong_read_whose_articles_are_right_takes_them_at_once(monkeypatch):
    from tiering.offload import ops
    sleeps = []
    monkeypatch.setattr(ops, "_sleep", sleeps.append)
    r = ArticleReader(GOOD)
    assert ops._fetch_chunk(r, "/x", 0, 64, blake3.blake3(GOOD).digest(), 30.0) == GOOD
    assert r.reads == 1 and r.asked == 1 and sleeps == []


def test_a_wrong_read_whose_articles_are_gone_is_a_mismatch_at_once(monkeypatch):
    from tiering.offload import ops
    sleeps = []
    monkeypatch.setattr(ops, "_sleep", sleeps.append)
    r = ArticleReader(bytes(64))  # no provider has them: zeros, as AltMount serves them
    with pytest.raises(ops.ChunkMismatch):
        ops._fetch_chunk(r, "/x", 0, 64, blake3.blake3(GOOD).digest(), 30.0)
    assert r.reads == 1 and r.asked == 1 and sleeps == []


@pytest.mark.parametrize("arts", [None, b"short", RuntimeError("link down")])
def test_articles_that_cannot_tell_leave_the_re_reads(monkeypatch, arts):
    from tiering.offload import ops
    sleeps = []
    monkeypatch.setattr(ops, "_sleep", sleeps.append)
    monkeypatch.setattr(ops, "MISMATCH_PAUSES", (2.0, 10.0, 30.0))
    r = ArticleReader(arts)
    with pytest.raises(ops.ChunkMismatch):
        ops._fetch_chunk(r, "/x", 0, 64, blake3.blake3(GOOD).digest(), 30.0)
    assert r.asked == 1 and r.reads == len(ops.MISMATCH_PAUSES) + 1 and len(sleeps) == 3


class SlowArticles(Reader):
    """The copy reads wrong every time; its articles answer `arts` once `go` is set."""

    def __init__(self, arts):
        super().__init__(99)
        self.arts, self.asked, self.go, self.asked_ev = arts, 0, threading.Event(), threading.Event()

    def read_articles(self, path, off, n):
        self.asked += 1
        self.asked_ev.set()
        self.go.wait(10)
        return self.arts


def test_a_watched_wrong_read_does_not_wait_on_its_articles_and_asks_one_at_a_time(monkeypatch):
    from tiering.offload import ops
    monkeypatch.setattr(ops, "QUICK_PAUSES", (0.2,))
    monkeypatch.setattr(ops, "_sleep", lambda s: None)
    r, d = SlowArticles(GOOD), blake3.blake3(GOOD).digest()
    t0 = time.monotonic()
    try:
        with pytest.raises(ops.ChunkMismatch):
            ops._fetch_chunk(r, "/x", 0, 64, d, 30.0, quick=lambda: True)
        assert time.monotonic() - t0 < 2 and r.reads == 2
        assert r.asked_ev.wait(5) and r.asked == 1
        with pytest.raises(ops.ChunkMismatch):  # the first one's read is still out: not asked again
            ops._fetch_chunk(r, "/x", 64, 64, d, 30.0, quick=lambda: True)
        assert r.asked == 1
    finally:
        r.go.set()


def test_a_watched_wrong_read_takes_right_articles_back_within_the_pause(monkeypatch):
    from tiering.offload import ops
    monkeypatch.setattr(ops, "QUICK_PAUSES", (5.0,))
    sleeps = []
    monkeypatch.setattr(ops, "_sleep", sleeps.append)
    r = SlowArticles(GOOD)
    r.go.set()
    assert ops._fetch_chunk(r, "/x", 0, 64, blake3.blake3(GOOD).digest(), 30.0, quick=lambda: True) == GOOD
    assert r.reads == 1 and r.asked == 1 and sleeps == []


def test_articles_back_after_the_pause_still_settle_the_last_wrong_read(monkeypatch):
    from tiering.offload import ops
    monkeypatch.setattr(ops, "QUICK_PAUSES", (0.1,))
    r = SlowArticles(GOOD)

    def answered(_s):  # in the pause the articles answer, after the wait for them ended
        r.go.set()
        for _ in range(500):
            if (id(r), "/x") not in ops._ARTS_OUT:  # dropped after the answer is set
                break
            time.sleep(0.01)
    monkeypatch.setattr(ops, "_sleep", answered)
    assert ops._fetch_chunk(r, "/x", 0, 64, blake3.blake3(GOOD).digest(), 30.0, quick=lambda: True) == GOOD
    assert r.reads == 2 and r.asked == 1


def test_a_cancelled_promote_is_not_held_by_the_wait_for_its_articles(monkeypatch):
    from tiering.offload import ops
    monkeypatch.setattr(ops, "QUICK_PAUSES", (5.0,))
    r, abort = SlowArticles(GOOD), threading.Event()
    threading.Timer(0.2, abort.set).start()
    t0 = time.monotonic()
    try:
        with pytest.raises(ops._Aborted):
            ops._fetch_chunk(r, "/x", 0, 64, blake3.blake3(GOOD).digest(), 30.0, abort=abort, quick=lambda: True)
        assert time.monotonic() - t0 < 2
    finally:
        r.go.set()


def test_no_thread_for_the_articles_leaves_the_copy_unblocked(monkeypatch):
    from tiering.offload import ops

    class NoThread:
        def __init__(self, **kw):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")
    monkeypatch.setattr(ops, "threading", types.SimpleNamespace(Thread=NoThread))
    r = SlowArticles(GOOD)
    assert ops._articles_soon(r, "/x", 0, 64) is None
    assert (id(r), "/x") not in ops._ARTS_OUT


def test_a_watched_wrong_read_with_its_time_up_asks_its_articles_at_once(monkeypatch):
    from tiering.offload import ops
    monkeypatch.setattr(ops, "QUICK_PAUSES", (5.0,))
    monkeypatch.setattr(ops, "_sleep", lambda s: None)
    r = SlowArticles(GOOD)
    r.go.set()
    assert ops._fetch_chunk(r, "/x", 0, 64, blake3.blake3(GOOD).digest(), 1e-6, quick=lambda: True) == GOOD
    assert r.reads == 1 and r.asked == 1
