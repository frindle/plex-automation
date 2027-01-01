"""The provider links have an order: a viewer, then an offload's STATs, then checks that serve later (first come first
served inside each), and the later ones always keep one link. Fake links, no sleeping: threads are released by events."""
import threading
import time

import pytest

from tiering.offload import nntp_stat as n


class Fake:
    def __init__(self, cfg):
        pass

    def open(self):
        pass

    def close(self):
        pass


CFG = n.ProviderCfg(host="h", conns=8)  # 8 links: the background share is 6, two stay for players


@pytest.fixture(autouse=True)
def fresh():
    n.reset()
    yield
    n.reset()


def start(order, name, lane="now", priority=False, hold=None):
    """A taker in its own thread: note the name when it gets a link, then keep it until released."""
    def run():
        c = n.take(CFG, priority=priority, deadline=time.monotonic() + 30, factory=Fake, lane=lane)
        order.append(name)
        ev.wait(10)
        n.give(CFG, c, ok=False, priority=priority, factory=Fake)
    ev = threading.Event()
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, ev


def queued(lane, k):
    end = time.monotonic() + 5
    while time.monotonic() < end:
        with n._CV:
            b = n._B.get(n._bkey(CFG))
            if b and len(b.q[lane]) >= k:
                return
        time.sleep(0.005)
    raise AssertionError("not queued")


def got(order, name):
    end = time.monotonic() + 5
    while time.monotonic() < end and name not in order:
        time.sleep(0.005)
    return name in order


def fill(order, lane, k):
    return [start(order, f"{lane}{i}", lane) for i in range(k)]


def test_an_offload_is_not_held_up_by_twenty_waiting_later_checks():
    order = []
    held = fill(order, "later", 6)
    for i in range(6):
        assert got(order, f"later{i}")
    waiting = [start(order, f"w{i}", "later") for i in range(20)]
    queued("later", 20)
    now = start(order, "offload", "now")
    queued("now", 1)
    held[0][1].set()  # one link comes free
    assert got(order, "offload")
    assert "w0" not in order
    for _t, ev in held + waiting + [now]:
        ev.set()


def test_later_checks_still_finish_while_offloads_keep_asking():
    order = []
    nows = fill(order, "now", 6)
    for i in range(6):
        assert got(order, f"now{i}")
    lat = start(order, "later", "later")
    more = [start(order, f"more{i}", "now") for i in range(5)]
    queued("later", 1)
    queued("now", 5)
    nows[0][1].set()  # the share's last link goes to the later lane, not to the next offload
    assert got(order, "later")
    assert not any(x.startswith("more") for x in order)
    for _t, ev in nows + more + [lat]:
        ev.set()


def test_inside_a_lane_first_come_first_served():
    order = []
    held = fill(order, "later", 6)
    for i in range(6):
        assert got(order, f"later{i}")
    waits = []
    for i in range(4):
        waits.append(start(order, f"w{i}", "later"))
        queued("later", i + 1)
    for i in range(4):
        held[i][1].set()
        assert got(order, f"w{i}")
    assert [x for x in order if x.startswith("w")] == ["w0", "w1", "w2", "w3"]
    for _t, ev in held + waits:
        ev.set()


def test_a_viewer_still_goes_before_everything():
    order = []
    held = fill(order, "now", 6) + [start(order, "p1", priority=True), start(order, "p2", priority=True)]
    for i in range(6):
        assert got(order, f"now{i}")
    assert got(order, "p2")
    w = start(order, "offload", "now")
    queued("now", 1)
    v = start(order, "viewer", priority=True)
    held[0][1].set()
    assert got(order, "viewer")
    assert "offload" not in order
    for _t, ev in held + [w, v]:
        ev.set()


@pytest.mark.parametrize("conns", [1, 2, 3, 4, 8])
def test_offloads_get_a_link_however_few_links_there_are(conns):
    """A share of one link (1 to 3 links) turned the order upside down: later checks that asked again at once took
    every link and the offload got none. With a single common line it waits only for those asked before it."""
    cfg = n.ProviderCfg(host="h", conns=conns)
    share = max(1, conns - 2)
    order, holders = [], []

    def ask(name, lane):
        ev = threading.Event()

        def run():
            c = n.take(cfg, deadline=time.monotonic() + 30, factory=Fake, lane=lane)
            order.append(name)
            holders.append(ev)
            ev.wait(10)
            n.give(cfg, c, ok=False, factory=Fake)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return ev

    def wait_for(k):
        end = time.monotonic() + 5
        while time.monotonic() < end and len(order) < k:
            time.sleep(0.005)
        assert len(order) >= k

    evs = [ask(f"later{i}", "later") for i in range(share)]
    wait_for(share)
    for i in range(2):  # later checks already in line
        ask(f"queued{i}", "later")
    end = time.monotonic() + 5
    while time.monotonic() < end and len(n._B[n._bkey(cfg)].q["later"]) + len(n._B[n._bkey(cfg)].q["now"]) < 2:
        time.sleep(0.005)
    ask("offload", "now")
    time.sleep(0.05)
    for r in range(8):  # each freed link is asked for again by a later check at once
        holders[r].set()
        ask(f"again{r}", "later")
        wait_for(share + r + 1)
        if "offload" in order:
            break
    assert "offload" in order and order.index("offload") <= share + 3
    for ev in holders + evs:
        ev.set()


def test_the_lane_reaches_the_threads_that_ask_for_the_batches():
    seen = []

    class Pool:
        cfg = n.ProviderCfg(host="h", conns=2, batch=1)

        def stat_batch(self, ids, retries=2, until=None, lane="now"):
            seen.append(lane)
            return [True] * len(ids)
    n.check_ids(iter(["a", "b"]), Pool())
    with n.later():
        n.check_ids(iter(["a", "b"]), Pool())
    assert seen == ["now", "now", "later", "later"]


def test_a_stop_and_a_rate_end_a_round_at_its_next_batch():
    class Pool:
        cfg = n.ProviderCfg(host="h", conns=2, batch=1)
        calls = 0

        def stat_batch(self, ids, retries=2, until=None, lane="now"):
            Pool.calls += 1
            if until is not None and until.over():
                raise n.NntpUnavailable("busy", n.ROUND_LIMIT)
            return [True] * len(ids)
    stop = [False]
    with n.stop_when(lambda: stop[0]), n.round_limit(100, rate=25):
        assert n.check_ids(iter(["a"] * 3), Pool())["total"] == 3
        stop[0] = True
        with pytest.raises(n.NntpUnavailable):
            n.check_ids(iter(["a"] * 3), Pool())
    lim = n.Limit(10, 25)
    lim.n = 1000  # 1000 articles at 25 a second: 40 s, not the floor
    assert lim.at() - lim.t0 == 40
