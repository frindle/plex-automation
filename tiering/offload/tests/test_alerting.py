"""Alerts reach a person: the webhook path, the loud log when none is set, and busy-skip."""
import json
import logging

from tiering.offload import alerting


class _Res:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_from_env_needs_an_http_url():
    assert alerting.from_env({}) is None
    assert alerting.from_env({alerting.URL_VAR: "ftp://x"}) is None
    s = alerting.from_env({alerting.URL_VAR: "https://hooks.example.test/a", alerting.TOKEN_VAR: "tok"})
    assert s.url == "https://hooks.example.test/a" and s.token == "tok"


def test_sender_posts_json_with_bearer():
    got = []

    def opener(req, timeout=None):
        got.append((req.full_url, dict(req.header_items()), json.loads(req.data)))
        return _Res()
    s = alerting.Sender("https://hooks.example.test/a", "tok", opener=opener, background=False)
    assert s.send("promote_retrying", "id1", {"reason": "no", "failures": 3}) is True
    url, headers, body = got[0]
    assert headers["Authorization"] == "Bearer tok" and body["kind"] == "promote_retrying"
    assert body["detail"] == {"reason": "no", "failures": 3} and "promote_retrying" in body["message"]


def test_sender_never_raises():
    def boom(req, timeout=None):
        raise OSError("down")
    s = alerting.Sender("https://hooks.example.test/a", opener=boom, background=False)
    assert s.send("k", "i", {"a": object()}) is False


def test_no_channel_logs_loudly_at_start_and_on_alerts(caplog):
    t = [0.0]
    with caplog.at_level(logging.ERROR):
        ch = alerting.Channel(None, clock=lambda: t[0])
        ch.announce()
        assert any("NO ALERT CHANNEL" in r.message for r in caplog.records)
        caplog.clear()
        assert ch.deliver("k", "i") is False
        assert caplog.records == []  # throttled right after the start-up line
        t[0] += alerting.LOUD_EVERY_S
        ch.deliver("k", "i")
        assert any("NO ALERT CHANNEL" in r.message for r in caplog.records)
