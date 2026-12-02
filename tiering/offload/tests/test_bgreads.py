"""The whole-file read budget (bgreads): the limit, the window, and a counter that cannot be used."""
import sqlite3

from tiering.offload import bgreads
from tiering.offload.bgreads import ReadCounter


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _db(tmp_path):
    p = tmp_path / "s.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT)")
    c.commit()
    c.close()
    return p


def test_background_reads_stop_at_the_limit_and_viewers_never_do(tmp_path):
    rc = ReadCounter(_db(tmp_path), limit=2, clock=Clock())
    assert rc.take() and rc.take()
    assert not rc.take()  # the window is full
    assert not rc.available()
    rc.note()  # a viewer-driven read is counted and never refused
    assert rc.used() == 3
    assert not rc.take()


def test_reads_leave_the_window(tmp_path):
    clock = Clock()
    rc = ReadCounter(_db(tmp_path), limit=2, window_s=100.0, clock=clock)
    assert rc.take()
    clock.t += 60
    assert rc.take()
    assert not rc.take()
    clock.t += 50  # the first one is 110 s old now
    assert rc.used() == 1
    assert rc.available() and rc.take()
    clock.t += 1000
    assert rc.used() == 0


def test_an_unusable_counter_refuses_background_reads_only(tmp_path):
    bad = tmp_path / "missing_dir" / "s.db"
    rc = ReadCounter(bad, limit=5)
    assert rc.take() is False
    assert rc.available() is False
    assert rc.used() is None
    rc.note()  # never raises


def test_a_corrupt_counter_value_refuses(tmp_path):
    p = _db(tmp_path)
    c = sqlite3.connect(p)
    c.execute("INSERT INTO kv VALUES (?, ?)", (bgreads.KEY, "not json"))
    c.commit()
    c.close()
    rc = ReadCounter(p, limit=5)
    assert rc.take() is False


def test_limit_from_env():
    assert bgreads.max_from_env({}) == bgreads.DEFAULT_MAX
    assert bgreads.max_from_env({"TIERING_MAX_BG_READS": "7"}) == 7
    assert bgreads.max_from_env({"TIERING_MAX_BG_READS": "0"}) == 0
    assert bgreads.max_from_env({"TIERING_MAX_BG_READS": "-3"}) == 0
