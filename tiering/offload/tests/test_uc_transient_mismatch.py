"""A chunk that reads wrong twice in a row (AltMount zero-fills a segment it did not fetch
in time) is read again after a pause; only wrong reads after every pause are a mismatch."""
import os
import sys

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
