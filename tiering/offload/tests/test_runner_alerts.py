"""Runner alerts: delivery to the channel, and a held lock is busy, not a failure."""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import test_runner as T  # noqa: E402
from offload import alerting  # noqa: E402

World, Res = T.World, T.Res
BUSY = "busy: another operation holds the lock for this id"


@pytest.fixture
def w(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def kinds(w):
    if not os.path.exists(w.cfg.alerts):
        return []
    return [json.loads(x)["kind"] for x in open(w.cfg.alerts)]


class _Res:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_runner_alert_reaches_the_channel_and_the_file(w):
    sent = []
    w.runner.cfg.alert_channel = alerting.Channel(alerting.Sender(
        "https://hooks.example.test/a", background=False,
        opener=lambda req, timeout=None: (sent.append(json.loads(req.data)), _Res())[1]))
    w.runner._alert("promote_failed", "a", reason="x")
    assert sent[0]["kind"] == "promote_failed" and kinds(w) == ["promote_failed"]


def test_a_held_lock_is_busy_skip_with_no_alert_no_backoff(w):
    w.row("a", 1, w.movie(1), "offloaded")
    w.deck = [{"ratingKey": "1"}]
    w.promote_result["a"] = Res(False, None, reason=BUSY)
    for _ in range(8):  # far more than the 3 failures that raise promote_retrying
        w.runner.retry_after.clear()
        w.run()
    assert "promote_retrying" not in kinds(w) and kinds(w) == []
    assert "a" not in w.runner.fails and "a" not in w.runner.retry_after


def test_real_repeated_failures_still_alert_once(w):
    w.row("a", 1, w.movie(1), "offloaded")
    w.deck = [{"ratingKey": "1"}]
    w.promote_result["a"] = Res(False, "offloaded", reason="no")
    for _ in range(6):
        w.runner.retry_after.clear()
        w.run()
    assert kinds(w).count("promote_retrying") == 1
