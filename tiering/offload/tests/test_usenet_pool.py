"""One posted file read through several provider connections at once.

Seen live: every read of a UsenetFile went through one lock and one connection, so six chunks
asked together were answered one after another (7.9 s for what one chunk does in 1.3 s)."""
import os
import threading
import time

import pytest

from fakes_intake import FakeNntp, LinkCount
from tiering.offload import nntp_stat as ns
from tiering.offload import usenet_read as ur
from test_usenet_read import nzb_of, post
from test_nntp_budget import until

P = 3000  # bytes per part


@pytest.fixture
def srv():
    s = FakeNntp([])
    yield s
    s.close()


def make(srv, parts, cfg=None, **kw):
    data = os.urandom(P * parts)
    ids = [f"m{i}@t" for i in range(parts)]
    post(srv, data, ids)
    return ur.UsenetFile(nzb_of(("x.mkv", ids, P)), cfg or srv.cfg(conns=8), len(data), **kw), data, ids


def together(fn, args):
    """fn(*a) for each a in args, started at once. Returns ([results], [errors])."""
    res, errs = [None] * len(args), [None] * len(args)

    def run(k):
        try:
            res[k] = fn(*args[k])
        except Exception as e:  # noqa: BLE001
            errs[k] = e
    ts = [threading.Thread(target=run, args=(k,)) for k in range(len(args))]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    return res, errs


def test_six_chunks_asked_at_once_are_not_served_one_after_another(srv, monkeypatch):
    srv.delay = 0.2
    chunk = 3 * P
    asks = [(k * chunk, chunk) for k in range(6)]
    times = {}
    for conns in (1, 4):  # one connection is how a read went before
        monkeypatch.setattr(ur, "FILE_CONNS", conns)
        u, data, _ = make(srv, 18, srv.cfg(conns=8))
        u.read(0, 1)  # found, one connection open
        t0 = time.monotonic()
        res, errs = together(u.read, asks)
        times[conns] = time.monotonic() - t0
        u.close()
        assert errs == [None] * 6 and res == [data[o:o + n] for o, n in asks]
    print(f"six chunks: one connection {times[1]:.2f} s, pooled {times[4]:.2f} s")
    assert times[4] < times[1] / 2


def test_the_parts_of_one_read_are_fetched_together_and_come_back_in_order(srv):
    srv.delay = 0.3
    lc = LinkCount()
    u, data, _ = make(srv, 8, conn_factory=lc.factory())
    u.read(0, 1)
    t0 = time.monotonic()
    assert u.read(100, 7 * P) == data[100:100 + 7 * P]
    assert time.monotonic() - t0 < 1.2  # 8 parts one by one would take 2.4 s
    assert 1 < lc.peak <= ur.FILE_CONNS
    u.close()


def test_a_file_never_holds_more_than_its_share(srv, monkeypatch):
    monkeypatch.setattr(ur, "FILE_CONNS", 3)
    srv.delay = 0.02
    lc = LinkCount()
    u, data, _ = make(srv, 12, srv.cfg(conns=8), conn_factory=lc.factory())
    res, errs = together(u.read, [(k * P, 2 * P) for k in range(10)])
    assert errs == [None] * 10 and res == [data[k * P:(k + 2) * P] for k in range(10)]
    assert 2 <= lc.peak <= 3
    u.close()


def test_files_together_never_hold_more_than_the_providers_connections(srv):
    srv.delay = 0.02
    cfg = srv.cfg(conns=3)
    lc = LinkCount()
    fac = lc.factory()
    files = [make(srv, 8, cfg, conn_factory=fac)[0] for _ in range(3)]
    together(lambda f, k: f.read(k * P, 3 * P), [(f, k) for f in files for k in range(4)])
    assert lc.peak <= 3
    for f in files:
        f.close()
    b = ns._B[ns._bkey(cfg)]
    assert b.nonprio == 0 and b.used == len(b.idle) <= 3  # idle links stay counted: the provider counts them


def test_readers_without_priority_leave_two_connections_to_a_player(srv):
    srv.delay = 0.05
    cfg = srv.cfg(conns=4)
    lc = LinkCount()
    fac = lc.factory()
    a, _, _ = make(srv, 12, cfg, conn_factory=fac)
    together(a.read, [(k * P, 2 * P) for k in range(6)])
    assert lc.peak == 2  # 4 - 2, though the file's own share is 4
    a.close()
    srv.delay = 0.3
    a, _, _ = make(srv, 12, cfg, conn_factory=fac)
    b, bdata, _ = make(srv, 12, cfg, priority=True, conn_factory=fac)
    ta = [threading.Thread(target=a.read, args=(k * P, 2 * P)) for k in range(6)]
    for t in ta:
        t.start()
    until(lambda: ns._B[ns._bkey(cfg)].nonprio == 2, "a to hold all it may")
    t0 = time.monotonic()
    assert b.read(0, 4 * P) == bdata[:4 * P]
    assert time.monotonic() - t0 < 1.5  # b is not queued behind a's six reads
    for t in ta:
        t.join(30)
    assert lc.peak <= 4
    a.close()
    b.close()


def test_a_waiting_player_takes_the_idle_connection_of_another_file(srv):
    cfg = srv.cfg(conns=2, timeout=5)
    lc = LinkCount()
    fac = lc.factory()
    a, _, _ = make(srv, 4, cfg, priority=True, conn_factory=fac)
    together(a.read, [(0, 2 * P), (2 * P, 2 * P)])  # a ends with both connections idle
    b, bdata, _ = make(srv, 4, cfg, priority=True, conn_factory=fac)
    t0 = time.monotonic()
    assert b.read(0, 100) == bdata[:100]
    assert time.monotonic() - t0 < 2
    assert lc.peak <= 2
    a.close()
    b.close()


def test_a_wait_for_a_connection_ends_at_the_providers_timeout_and_is_not_remembered(srv):
    srv.delay = 0.6
    a, _, _ = make(srv, 2, srv.cfg(conns=1), priority=True)
    b, bdata, _ = make(srv, 2, srv.cfg(conns=1, timeout=0.3), priority=True)  # same provider, shorter patience
    ta = threading.Thread(target=a.read, args=(0, 10))  # holds the only connection for 0.6 s
    ta.start()
    until(lambda: srv.bodies_served, "a's fetch to start")
    t0 = time.monotonic()
    with pytest.raises(ur.NoConnection):
        b.read(0, 10)
    assert 0.2 < time.monotonic() - t0 < 0.5
    assert not b.failed  # busy is not "no file to read"
    ta.join(30)
    srv.delay = 0
    assert b.read(0, 10) == bdata[:10]
    a.close()
    b.close()


def test_a_part_that_arrived_gives_the_parts_started_after_it_a_fresh_wait(srv, monkeypatch):
    """A fetch of many parts side by side outlives the deadline of its start (a recovery volume):
    each part that arrived moves it on, as in a one-by-one read, or every later wait is 0 s."""
    monkeypatch.setattr(ur, "FILE_CONNS", 2)
    u, _data, _ids = make(srv, 2)
    seen = {}

    def part(m):
        seen[m] = u.tl.dl  # the deadline this part's wait for a link has
        u.tl.dl = time.monotonic() + 100  # what a body that arrived does
        return m
    monkeypatch.setattr(u, "_part", part)
    with u._deadline(time.monotonic() - 1):  # the call's own deadline is long past
        assert u._parts(["p0", "p1", "p2"]) == ["p0", "p1", "p2"]
    assert seen["p2"] > time.monotonic()  # third of two workers: started after one had arrived
    u.close()


def test_close_during_a_fetch_gives_the_connection_up_when_it_returns(srv):
    u, data, _ = make(srv, 3)
    u.read(0, 10)
    srv.delay = 0.5
    out = []
    t = threading.Thread(target=lambda: out.append(u.read(P, 10)))
    t.start()
    until(lambda: ns._B[ns._bkey(u.cfgs[0])].nonprio == 1, "the fetch to hold its link")
    u.close()
    with pytest.raises(ur.CannotTell):
        u.read(0, 10)
    t.join(30)
    assert out == [data[P:P + 10]]
    b = ns._B[ns._bkey(u.cfgs[0])]
    assert b.used == 0 and not b.idle and srv.connections == 1
    deadline = time.monotonic() + 3
    while srv.live and time.monotonic() < deadline:
        time.sleep(0.01)
    assert srv.live == 0


# ------------------------------------------------------------------ the error paths, with parts fetched together

def test_a_part_out_of_place_in_a_multi_part_read(srv):
    u, data, ids = make(srv, 5)
    srv.bodies[ids[2]], srv.bodies[ids[3]] = srv.bodies[ids[3]], srv.bodies[ids[2]]
    with pytest.raises(ur.CannotTell, match="part out of place"):
        u.read(P, 4 * P)
    assert not u.failed
    assert u.read(0, P) == data[:P]
    u.close()


def test_the_first_failure_in_order_is_the_one_raised(srv):
    u, data, ids = make(srv, 5)
    del srv.bodies[ids[1]]
    bad = list(srv.bodies[ids[3]])
    bad[2] = b"x" + bad[2][1:]
    srv.bodies[ids[3]] = bad
    with pytest.raises(ur.ArticleMissing):
        u.read(0, 5 * P)
    u.close()


def test_a_missing_article_on_one_provider_is_served_by_the_other_in_a_multi_part_read(srv):
    two = FakeNntp([])
    try:
        u, data, ids = make(srv, 6, alts=(two.cfg(),))
        post(two, data, ids)
        del srv.bodies[ids[1]], srv.bodies[ids[4]]
        assert u.read(0, 6 * P) == data
        u.close()
    finally:
        two.close()


def test_every_provider_down_fails_a_multi_part_read(srv):
    def factory(cfg):
        c = ur._Conn(cfg)

        def op():
            raise ur.NntpUnavailable("network", "down")
        c.open = op
        return c
    u = ur.UsenetFile(nzb_of(("x.mkv", [f"m{i}@t" for i in range(6)], P)), srv.cfg(), 6 * P, conn_factory=factory)
    with pytest.raises(ur.CannotTell):
        u.read(0, 6 * P)
    assert not u.failed and u.down[0][0] > time.monotonic()  # held for a while, not ended for good
    u.close()
