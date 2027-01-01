"""A STAT round has a time of its own (qualify: the disk's worker must not wait an hour on it)."""
import time

import pytest

from tiering.offload import nntp_stat as n


def test_a_round_ends_as_busy_when_links_come_free_too_slowly(monkeypatch):
    cfg = n.ProviderCfg(host="h", conns=2, batch=1)

    def slow_take(c, *, priority=False, deadline=None, factory=None, fresh=False, lane="now"):
        time.sleep(min(max(0, deadline - time.monotonic()), 3))  # a slot that comes free only when the wait is over
        raise n.NoConnection()
    monkeypatch.setattr(n, "take", slow_take)
    monkeypatch.setattr(n, "STAT_WAIT_S", 100.0)
    t0 = time.monotonic()
    with n.round_limit(0.3), pytest.raises(n.NntpUnavailable) as e:
        n.check_ids(iter(["a@x", "b@x", "c@x"]), n.NntpPool(cfg))
    assert e.value.kind == "busy" and time.monotonic() - t0 < 2


def test_no_limit_outside_the_block(monkeypatch):
    assert getattr(n._LIM, "until", None) is None
    with n.round_limit(5):
        assert n._LIM.until is not None
    assert n._LIM.until is None
