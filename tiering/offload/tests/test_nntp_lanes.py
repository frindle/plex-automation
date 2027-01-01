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
