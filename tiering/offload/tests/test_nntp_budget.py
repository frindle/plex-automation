"""One process-wide connection budget per provider: STAT pools, BODY readers and the restore's header
fix all draw from it, so the provider never sees more than cfg.conns links, idle ones included."""
import os
import threading
import time
import types

import pytest

from fakes_intake import FakeNntp, LinkCount, make_nzb
from tiering.offload.tests.test_nzb_order import restore
from tiering.offload.tests.test_nzb_order import e  # noqa: F401
from tiering.offload.tests.test_restore import Importer
from test_usenet_read import nzb_of, post
from tiering.offload import nntp_stat as ns
from tiering.offload import nzb_order
from tiering.offload import qualify as q
from tiering.offload import usenet_read as ur
from test_weekly import DAY15, Env

P = 2000
WAIT = 10  # no wait in a test is longer


def cfg_of(conns=4, timeout=1.0, port=1):
    return ns.ProviderCfg(host="127.0.0.1", port=port, tls=False, conns=conns, timeout=timeout)


class FakeConn:
    def __init__(self, cfg):
        self.cfg, self.closed = cfg, False

    def open(self):
        pass

    def close(self):
        self.closed = True


class BadOpen(FakeConn):
    def open(self):
        raise ns.NntpUnavailable("network", "refused")


def budget(cfg):
    return ns._B[ns._bkey(cfg)]


def until(cond, what="condition"):
    end = time.monotonic() + WAIT
    while not cond():
        assert time.monotonic() < end, f"timed out waiting for {what}"
        time.sleep(0.005)


def hold(cfg, n, priority=True):
    return [ns.take(cfg, priority=priority, factory=FakeConn) for _ in range(n)]


class Spy:
    def __init__(self):
        self.lock = threading.Lock()
        self.takes = self.gives = 0
        self.out: set = set()
        self.errors: list = []

    def check(self):
        assert self.errors == [] and self.takes == self.gives and not self.out, (
            self.errors, self.takes, self.gives, len(self.out))


@pytest.fixture
def spy(monkeypatch):
    s = Spy()
    real_take, real_give = ns.take, ns.give

    def take(cfg, **k):
        c = real_take(cfg, **k)
        with s.lock:
            if id(c) in s.out:
                s.errors.append("taken twice")
            s.out.add(id(c))
            s.takes += 1
        return c

    def give(cfg, conn, **k):
        with s.lock:
            if id(conn) not in s.out:
                s.errors.append("given twice or never taken")
            s.out.discard(id(conn))
            s.gives += 1
        return real_give(cfg, conn, **k)

    monkeypatch.setattr(ns, "take", take)
    monkeypatch.setattr(ns, "give", give)
    return s


@pytest.fixture
def srv():
    s = FakeNntp([])
    yield s
    s.close()


def run_threads(targets, timeout=WAIT * 3):
    errs = []

    def wrap(f):
        def go():
            try:
                f()
            except BaseException as ex:  # noqa: BLE001
                errs.append(ex)
        return go
    ts = [threading.Thread(target=wrap(f), daemon=True) for f in targets]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout)
        assert not t.is_alive(), "a thread hung"
    return errs


# ------------------------------------------------------------------ the limit

def test_total_open_never_passes_conns_under_mixed_load(srv, spy, monkeypatch):
    lc = LinkCount()
    C = lc.factory()
    monkeypatch.setattr(ns, "_Conn", C)  # NntpPool and provider_fix open through this
    monkeypatch.setattr(ns, "STAT_WAIT_S", WAIT)
    cfg = srv.cfg(conns=4, timeout=WAIT)
    ids = [f"s{i}@t" for i in range(20)]
    srv.ids.update(ids)
    srv.delay = 0.003
    files = []
    for prio in (True, False):
        data = os.urandom(P * 6)
        mids = [f"b{prio}{i}@t" for i in range(6)]
        post(srv, data, mids)
        files.append((ur.UsenetFile(nzb_of(("x.mkv", mids, P)), cfg, len(data), conn_factory=C, priority=prio), data))
    nzb = make_nzb(["a@t"])

    def stat():
        pool = ns.NntpPool(cfg)
        for _ in range(12):
            assert pool.stat_batch(ids) == [True] * len(ids)

    def read(f, data):
        for k in range(8):
            try:
                assert f.read(k % 3 * P, 3 * P) == data[k % 3 * P:k % 3 * P + 3 * P]
            except ur.NoConnection:
                pass  # busy is allowed, over the limit is not

    def fix():
        for _ in range(10):
            nzb_order.provider_fix(cfg)(nzb)

    work = [stat] * 5 + [lambda f=f, d=d: read(f, d) for f, d in files for _ in range(3)] + [fix] * 3
    assert run_threads(work) == []
    for f, _ in files:
        f.close()
    assert lc.peak <= 4 and lc.peak >= 2, lc.peak
    b = budget(cfg)
    assert b.nonprio == 0 and b.used == len(b.idle) <= 4
    spy.check()


def test_background_never_holds_more_than_share_and_priority_is_served_first():
    cfg = cfg_of(conns=4)  # share 2
    bg = hold(cfg, 2, priority=False)
    with pytest.raises(ns.NoConnection):  # two links stay for the player
        ns.take(cfg, deadline=time.monotonic() + 0.1, factory=FakeConn)
    p = hold(cfg, 2)  # the player takes them at once
    assert budget(cfg).used == 4
    with pytest.raises(ns.NoConnection):
        ns.take(cfg, priority=True, deadline=time.monotonic() + 0.1, factory=FakeConn)
    for c in bg:
        ns.give(cfg, c, ok=False, priority=False)
    for c in p:
        ns.give(cfg, c, ok=False, priority=True)
    b = budget(cfg)
    assert (b.used, b.nonprio, b.waitp) == (0, 0, 0)


def test_priority_gets_a_link_quickly_while_background_keeps_the_budget_busy():
    cfg = cfg_of(conns=4)
    stop = threading.Event()
    lock = threading.Lock()
    now = [0, 0]  # background links held now, the most at once

    def bg():
        while not stop.is_set():
            try:
                c = ns.take(cfg, deadline=time.monotonic() + 0.2, factory=FakeConn)
            except ns.NoConnection:
                continue
            with lock:
                now[0] += 1
                now[1] = max(now)
            time.sleep(0.03)
            with lock:
                now[0] -= 1
            ns.give(cfg, c, ok=True, priority=False, factory=FakeConn)

    ts = [threading.Thread(target=bg, daemon=True) for _ in range(6)]
    for t in ts:
        t.start()
    try:
        time.sleep(0.15)  # the background has the budget it may
        for _ in range(10):
            t0 = time.monotonic()
            c = ns.take(cfg, priority=True, deadline=t0 + 3, factory=FakeConn)
            assert time.monotonic() - t0 < 0.5
            time.sleep(0.01)
            ns.give(cfg, c, ok=True, priority=True, factory=FakeConn)
    finally:
        stop.set()
        for t in ts:
            t.join(WAIT)
            assert not t.is_alive()
    assert now[1] <= 2


def test_a_waiting_player_goes_before_a_waiting_background_taker():
    cfg = cfg_of(conns=2, timeout=WAIT)  # share 1
    a, b = hold(cfg, 2)
    got = {}
    ts = [threading.Thread(target=lambda: got.setdefault("p", ns.take(cfg, priority=True, factory=FakeConn)), daemon=True)]
    ts[0].start()
    until(lambda: budget(cfg).waitp == 1, "the player to wait")
    ts.append(threading.Thread(target=lambda: got.setdefault("g", ns.take(cfg, factory=FakeConn)), daemon=True))
    ts[1].start()
    time.sleep(0.1)  # let the background taker reach its wait
    ns.give(cfg, a, ok=True, priority=True, factory=FakeConn)
    ts[0].join(WAIT)
    assert got.get("p") is a and "g" not in got  # the player has it; the other still waits
    ns.give(cfg, b, ok=True, priority=True, factory=FakeConn)
    ts[1].join(WAIT)
    assert got.get("g") is b
    assert not any(t.is_alive() for t in ts)


# ------------------------------------------------------------------ idle links age out

def test_idle_links_older_than_the_limit_are_closed_on_the_next_take(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(ns, "time", types.SimpleNamespace(monotonic=lambda: clock[0], sleep=time.sleep))
    cfg = cfg_of(conns=2)
    a = ns.take(cfg, factory=FakeConn)
    ns.give(cfg, a, ok=True, priority=False, factory=FakeConn)
    clock[0] += ns.IDLE_MAX_S - 1
    c = ns.take(cfg, factory=FakeConn)
    assert c is a and not a.closed  # young enough: reused
    ns.give(cfg, c, ok=True, priority=False, factory=FakeConn)
    clock[0] += ns.IDLE_MAX_S + 1
    d = ns.take(cfg, factory=FakeConn)
    assert d is not a and a.closed and budget(cfg).used == 1  # the old one is closed and uncounted


def test_a_network_failure_closes_the_other_idle_links():
    cfg = cfg_of(conns=3)
    a, b = hold(cfg, 2)
    ns.give(cfg, a, ok=True, priority=True, factory=FakeConn)
    ns.give(cfg, b, ok=False, priority=True, network=True)
    assert a.closed and b.closed and budget(cfg).used == 0


# ------------------------------------------------------------------ slots come back

def test_a_failed_open_gives_its_slot_back():
    cfg = cfg_of(conns=1)
    for prio in (False, True):
        with pytest.raises(ns.NntpUnavailable) as ei:
            ns.take(cfg, priority=prio, factory=BadOpen)
        assert ei.value.kind == "network" and not isinstance(ei.value, ns.NoConnection)
        b = budget(cfg)
        assert (b.used, b.nonprio) == (0, 0)
    c = ns.take(cfg, deadline=time.monotonic() + 1, factory=FakeConn)  # the one slot is free
    ns.give(cfg, c, ok=False, priority=False)


def test_the_wait_ends_at_the_deadline_and_counts_nothing():
    cfg = cfg_of(conns=1)
    held = hold(cfg, 1)
    t0 = time.monotonic()
    with pytest.raises(ns.NoConnection) as ei:
        ns.take(cfg, priority=True, deadline=t0 + 0.2, factory=FakeConn)
    assert 0.15 < time.monotonic() - t0 < 2 and ei.value.kind == "busy"
    assert isinstance(ei.value, ns.NntpUnavailable)
    assert budget(cfg).waitp == 0
    ns.give(cfg, held[0], ok=False, priority=True)


def test_a_slot_that_is_free_is_taken_past_the_deadline():
    c = ns.take(cfg_of(), deadline=time.monotonic() - 5, factory=FakeConn)
    ns.give(cfg_of(), c, ok=False, priority=False)


def test_nntp_pool_hands_every_link_back_on_every_path(srv, spy):
    cfg = srv.cfg(conns=2)
    srv.ids.add("a@t")
    pool = ns.NntpPool(cfg)
    assert pool.stat_batch(["a@t"]) == [True]
    srv.refuse_auth = True  # a new link is refused: the slot is still given back
    ns.reset()
    with pytest.raises(ns.NntpUnavailable) as ei:
        pool.stat_batch(["a@t"])
    assert ei.value.kind == "auth"
    spy.check()


# ------------------------------------------------------------------ the retry opens a fresh link

def test_the_retry_after_a_network_failure_opens_a_fresh_link_and_the_file_lives(srv, monkeypatch):
    lc = LinkCount()
    base = lc.factory()
    gen = [0]

    class Stale(base):  # a link made before gen moved on was dropped by the provider
        def __init__(self, cfg):
            super().__init__(cfg)
            self.gen = gen[0]

        def body(self, mid):
            if self.gen < gen[0]:
                raise ns.NntpUnavailable("network", "reset")
            return super().body(mid)

    data = os.urandom(P * 5)
    mids = [f"r{i}@t" for i in range(5)]
    post(srv, data, mids)
    u = ur.UsenetFile(nzb_of(("x.mkv", mids, P)), srv.cfg(conns=6), len(data), conn_factory=Stale)
    assert u.read(0, 5 * P) == data  # idle links, one per part
    assert budget(u.cfgs[0]).idle
    made = lc.made
    gen[0] = 1  # they have all gone stale
    assert u.read(P, 4 * P) == data[P:]
    assert lc.made > made and not u.failed
    assert all(t == 0.0 for t, _ in u.down)  # no provider was held down for it
    u.close()


def test_idle_links_that_all_fail_still_do_not_kill_the_file_before_a_fresh_try(srv):
    lc = LinkCount()
    data = os.urandom(P * 2)
    mids = ["q0@t", "q1@t"]
    post(srv, data, mids)
    u = ur.UsenetFile(nzb_of(("x.mkv", mids, P)), srv.cfg(), len(data), conn_factory=lc.factory(body_fails=True))
    with pytest.raises(ur.CannotTell):  # fresh links fail too: the provider is down
        u.read(0, 10)
    assert not u.failed and u.down[0][0] > time.monotonic()  # held for a while, not ended for good
    u.close()


# ------------------------------------------------------------------ deadlines: busy is "cannot tell"

def test_stat_busy_is_unchecked_in_qualify(tmp_path, monkeypatch):
    monkeypatch.setattr(ns, "STAT_WAIT_S", 0.2)
    cfg = cfg_of(conns=1, port=2)
    path = tmp_path / "x.nzb"
    path.write_bytes(make_nzb(["a@t"]))
    held = hold(cfg, 1)
    dead: dict = {}
    pr = [("primary", ns.Checker(cfg))]
    assert q.stat_status(str(path), pr, dead) == "unchecked"
    assert q.stat_detail(str(path), pr, dead)["primary"]["status"] == "unchecked"
    assert q.stat_sample(path.read_bytes(), pr, str(tmp_path), dead) == "unchecked"
    assert dead == {}  # busy never marks a provider dead
    ns.give(cfg, held[0], ok=False, priority=True)


def test_stat_busy_is_unchecked_in_weekly_not_failed_and_no_streak(tmp_path, monkeypatch):
    monkeypatch.setattr(ns, "STAT_WAIT_S", 0.05)
    env = Env(tmp_path, ["Alpha", "Bravo", "Charlie", "Delta"], alts=["Alpha", "Bravo", "Charlie", "Delta"])
    alerts = []
    try:
        held = hold(env.prim.cfg(), 3) + hold(env.sec.cfg(), 3)
        for _ in range(3):  # a few nights
            promote = env.run(alert=alerts.append)
        t = env.text()
        assert "Files that failed to check: 0." in t
        assert "Files that could not be checked: 4." in t
        assert all(not r.get("last_stat_ok_ts") or r["last_stat_ok_ts"] < DAY15 for r in env.state.rows.values())
        assert not any("in a row failed" in a for a in alerts)
        assert promote == []
        for c in held[:3]:
            ns.give(env.prim.cfg(), c, ok=False, priority=True)
        for c in held[3:]:
            ns.give(env.sec.cfg(), c, ok=False, priority=True)
    finally:
        env.close()


def test_usenet_file_busy_is_cannot_tell_and_the_provider_is_not_marked_down(srv):
    data = os.urandom(P * 2)
    mids = ["w0@t", "w1@t"]
    post(srv, data, mids)
    cfg = srv.cfg(conns=1, timeout=0.2)
    u = ur.UsenetFile(nzb_of(("x.mkv", mids, P)), cfg, len(data), priority=True)
    held = hold(cfg, 1)  # the whole budget is out
    t0 = time.monotonic()
    with pytest.raises(ur.NoConnection):
        u.read(0, 10)
    assert time.monotonic() - t0 < 2  # one deadline for the read, not one per take
    assert not u.failed and all(t == 0.0 for t, _ in u.down)
    ns.give(cfg, held[0], ok=False, priority=True)
    assert u.read(0, 10) == data[:10]
    u.close()


def test_a_read_has_one_deadline_for_all_its_takes(srv):
    data = os.urandom(P * 3)
    mids = ["d0@t", "d1@t", "d2@t"]
    post(srv, data, mids)
    cfg = srv.cfg(conns=1, timeout=0.3)
    u = ur.UsenetFile(nzb_of(("x.mkv", mids, P)), cfg, len(data), priority=True)
    held = hold(cfg, 1)
    t0 = time.monotonic()
    with pytest.raises(ur.NoConnection):
        u.read(0, 3 * P)  # the first probe waits out the deadline; nothing after it waits again
    assert time.monotonic() - t0 < 0.3 * 1.8
    ns.give(cfg, held[0], ok=False, priority=True)
    u.close()


def test_provider_fix_busy_lets_the_restore_go_on(e, srv):  # noqa: F811
    cfg = srv.cfg(conns=1, timeout=0.2)
    held = hold(cfg, 1)
    with pytest.raises(ns.NntpUnavailable) as ei:
        nzb_order.provider_fix(cfg)(b"<nzb/>")
    assert ei.value.kind == "busy"
    imp = Importer()
    assert restore(e, importer=imp, fix_nzb=nzb_order.provider_fix(cfg)).ok
    assert [r for r, _ in imp.calls] == [b"<nzb/>"]  # the original goes in
    ns.give(cfg, held[0], ok=False, priority=True)
    assert nzb_order.provider_fix(cfg)(b"<nzb/>")[1]["why"] == "no rar set"  # and the slot was not lost


def test_a_victim_keeps_its_slot_counted_until_it_is_closed():
    cfg = cfg_of(conns=1, port=3)
    other = type("Other", (FakeConn,), {})
    a = ns.take(cfg, factory=FakeConn)
    ns.give(cfg, a, ok=True, factory=FakeConn)
    seen = []
    a.close = lambda: seen.append(budget(cfg).used)  # the count at the moment the old link closes
    c = ns.take(cfg, factory=other)  # a taker the idle link cannot serve evicts it
    assert seen == [1] and budget(cfg).used == 1 and c is not a


def test_peek_gives_a_link_that_answered_back_whole(srv):
    from tiering.offload import rar_peek
    cfg = srv.cfg(conns=2, timeout=30.0)
    nzb = make_nzb(["p@t"], name="&quot;a.rar&quot;")
    assert rar_peek.first_volume(nzb) == "p@t"
    assert rar_peek.peek(nzb, cfg) == "unknown"  # the provider has not got the article: an answer
    idle = budget(cfg).idle
    assert len(idle) == 1 and budget(cfg).used == 1  # the link is kept, not closed
    assert idle[0][0].sock.gettimeout() == 30.0  # and no longer has the peek's own short timeout


def test_an_expired_idle_link_is_closed_before_a_taker_waits_and_counted_until_then():
    """A background taker that had to wait held the expired links open and uncounted for its
    whole wait: other takers opened new ones beside them, past the provider's limit."""
    cfg = cfg_of(conns=3, port=4)  # the background share is 1
    busy = ns.take(cfg, factory=FakeConn)  # and it is out
    p = ns.take(cfg, priority=True, factory=FakeConn)
    ns.give(cfg, p, ok=True, priority=True, factory=FakeConn)
    b = budget(cfg)
    b.idle = [(c, f, t - ns.IDLE_MAX_S - 1) for c, f, t in b.idle]  # idle for too long
    seen, got = [], []
    p.close = lambda: seen.append(b.used)  # the count at the moment the old link closes
    t = threading.Thread(target=lambda: got.append(ns.take(cfg, deadline=time.monotonic() + WAIT, factory=FakeConn)))
    t.start()
    try:
        until(lambda: b.used == 1, "the expired link's slot to be given back")
        assert seen == [2] and not got  # closed while the taker still waits, and counted when it closed
    finally:
        ns.give(cfg, busy, ok=True, factory=FakeConn)
        t.join(WAIT)
    assert got == [busy]


def test_peek_takes_its_link_from_the_budget(srv):
    from tiering.offload import rar_peek
    cfg = srv.cfg(conns=1, timeout=0.2)
    held = hold(cfg, 1)
    assert rar_peek.peek(make_nzb(["p@t"]), cfg) == "unknown"  # no link free: unknown, no extra link
    assert budget(cfg).used == 1
    ns.give(cfg, held[0], ok=False, priority=True)


def test_a_read_that_made_progress_gets_a_fresh_wait_for_its_next_link(srv):
    data = os.urandom(P * 2)
    mids = ["g0@t", "g1@t"]
    post(srv, data, mids)
    cfg = srv.cfg(conns=2, timeout=0.5)
    u = ur.UsenetFile(nzb_of(("x.mkv", mids, P)), cfg, len(data), priority=True)
    with u._deadline():
        u.tl.dl = time.monotonic() - 1  # the read's deadline is long past
        u._body(0, mids[0])  # a free slot is taken past it
        assert u.tl.dl > time.monotonic()  # and the progress extends it
    u.close()


def test_a_checks_reader_gives_way_before_every_article_and_the_wait_is_not_a_wait_for_a_link(srv, monkeypatch):
    data = os.urandom(P * 5)
    mids = [f"w{i}@t" for i in range(5)]
    post(srv, data, mids)
    cfg = srv.cfg(conns=6, timeout=2)
    ways, left = [], []

    def way():
        ways.append(1)
        time.sleep(0.3)
    monkeypatch.setattr(ur.pacing, "give_way", way)
    real = ns.take
    monkeypatch.setattr(ns, "take", lambda *a, deadline, **k: left.append(deadline - time.monotonic()) or real(*a, deadline=deadline, **k))
    for check in (True, False):
        u = ur.UsenetFile(nzb_of(("x.mkv", mids, P)), cfg, len(data), gives_way=check)
        assert u.read(0, 5 * P) == data
        u.close()
        assert len(ways) == (5 if check else 0)
        assert min(left) > 1.9
        ways.clear()
