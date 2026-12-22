"""Runner alerts: delivery to the channel, and a held lock is busy, not a failure."""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import test_runner as T  # noqa: E402
from offload import alerting, ops, runner as runner_mod  # noqa: E402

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


def test_busy_prefix_matches_the_ops_constant():
    assert ops._BUSY.startswith(runner_mod.BUSY_PREFIX)
    assert BUSY == ops._BUSY


def test_a_lock_held_for_hours_alerts_once_not_forever_silent(w):
    w.row("a", 1, w.movie(1), "offloaded")
    w.deck = [{"ratingKey": "1"}]
    w.promote_result["a"] = Res(False, "offloaded", reason=ops._BUSY)
    w.run()
    assert kinds(w) == []  # a short busy spell is not an alert
    for _ in range(int(runner_mod.BUSY_ALERT_S // 1800) + 2):  # still busy pass after pass, half an hour apart
        w.clock.t += 1800
        w.runner.retry_after.clear()
        w.run()
    assert kinds(w).count("promote_lock_held") == 1
    # the lock is let go and a real failure later is counted normally
    w.promote_result["a"] = Res(False, "offloaded", reason="no")
    w.runner.retry_after.clear()
    w.run()
    assert "a" not in w.runner.busy_since


def test_one_old_busy_result_does_not_make_a_later_one_look_like_hours(w):
    w.row("a", 1, w.movie(1), "offloaded")
    w.deck = [{"ratingKey": "1"}]
    w.promote_result["a"] = Res(False, "offloaded", reason=ops._BUSY)
    w.run()  # busy once, then the row is not attempted again for days
    w.clock.t += 3 * 86400
    w.runner.retry_after.clear()
    w.run()
    assert kinds(w) == []


def _fake_opener(sent):
    class Opener:
        def open(self, req, timeout=None):
            sent.append((req.full_url, json.loads(req.data), dict(req.header_items())))
            return _Res()
    return Opener()


def _join_alert_threads():
    import threading
    for t in list(threading.enumerate()):
        if t.name == "alert-post":
            t.join(5)


def test_config_from_env_wires_the_url_so_a_runner_alert_posts(w, monkeypatch):
    sent = []
    monkeypatch.setattr(alerting, "_OPENER", _fake_opener(sent))
    cfg = runner_mod.Config.from_env({"TIERING_DB": "/x/t.db", "TIERING_ALERT_WEBHOOK_URL": "https://hooks.example.test/a",
                                      "TIERING_ALERT_WEBHOOK_TOKEN": "tok"})
    assert cfg.alert_channel is not None and cfg.alert_channel.sender.url == "https://hooks.example.test/a"
    w.runner.cfg.alert_channel = cfg.alert_channel
    w.runner._alert("promote_failed", "a", reason="x", lib_path="/lib/Some Title (2020)/f.mkv")
    _join_alert_threads()
    url, body, headers = sent[0]
    assert url == "https://hooks.example.test/a" and body["kind"] == "promote_failed"
    assert headers["Authorization"] == "Bearer tok"
    assert "lib_path" not in body["detail"]  # an outside endpoint gets no library paths
    assert kinds(w) == ["promote_failed"]


def test_config_from_env_uses_tiering_api_with_no_new_secret(w, monkeypatch):
    sent = []
    monkeypatch.setattr(alerting, "_OPENER", _fake_opener(sent))
    cfg = runner_mod.Config.from_env({"TIERING_DB": "/x/t.db", "TIERING_API": "http://arr-webhook.example.test:9876/"})
    w.runner.cfg.alert_channel = cfg.alert_channel
    w.runner._alert("promote_failed", "a", reason="x", lib_path="/lib/m.mkv")
    _join_alert_threads()
    assert sent[0][0] == "http://arr-webhook.example.test:9876/tiering/alert"
    assert "Authorization" not in sent[0][2] and sent[0][1]["detail"]["lib_path"] == "/lib/m.mkv"


def test_config_from_env_with_nothing_logs_no_alert_channel_at_start(caplog):
    with caplog.at_level("ERROR"):
        cfg = runner_mod.Config.from_env({"TIERING_DB": "/x/t.db"})
    assert cfg.alert_channel.sender is None
    assert any("NO ALERT CHANNEL" in r.message for r in caplog.records)


def test_restub_alert_delivers_to_the_channel(monkeypatch, tmp_path):
    from offload import restub
    sent = []
    monkeypatch.setattr(alerting, "_OPENER", _fake_opener(sent))
    monkeypatch.setenv("TIERING_API", "http://arr-webhook.example.test:9876")
    monkeypatch.delenv("TIERING_ALERT_WEBHOOK_URL", raising=False)
    monkeypatch.setattr(restub, "_channel", None)
    restub._alert(str(tmp_path / "alerts.jsonl"), "restub_unreadable", "id1", reason="gone")
    _join_alert_threads()
    assert sent and sent[0][1]["kind"] == "restub_unreadable" and sent[0][0].endswith("/tiering/alert")
    assert json.loads(open(tmp_path / "alerts.jsonl").read())["kind"] == "restub_unreadable"


def test_a_swap_the_journal_cannot_finish_alerts_once_per_spell_and_one_in_flight_does_not(w):
    out = {"back": 0, "forward": 0, "stuck": 1}
    w.runner.deps.swap_recover = lambda db: dict(out)
    w.run()
    w.clock.t += 600  # a swap in flight holds its lock for minutes: stuck for now, no alert
    w.run()
    assert kinds(w) == []
    for _ in range(4):  # still there pass after pass, half an hour apart
        w.clock.t += 1800
        w.run()
    assert kinds(w).count("swap_stuck") == 1
    out["stuck"] = 0  # finished or undone: the next spell is told again
    w.run()
    assert w.runner.swap_stuck is None
    out["stuck"] = 2
    w.run()
    w.clock.t += runner_mod.SWAP_STUCK_ALERT_S
    w.run()
    rec = [json.loads(x) for x in open(w.cfg.alerts)]
    assert [r["kind"] for r in rec] == ["swap_stuck", "swap_stuck"] and rec[-1]["swaps"] == 2
