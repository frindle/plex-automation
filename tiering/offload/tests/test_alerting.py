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
    assert alerting.from_env({alerting.API_VAR: "not-a-url"}) is None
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


def test_a_background_alert_nothing_took_is_offered_again(monkeypatch):
    """The receiving service restarts just as the alert is raised: the alert is not lost with that one try."""
    import threading
    monkeypatch.setattr(alerting, "RETRY_S", (0.01, 0.01, 0.01))
    got, done = [], threading.Event()

    def opener(req, timeout=None):
        got.append(json.loads(req.data)["kind"])
        if len(got) < 3:
            raise OSError("down")
        done.set()
        return _Res()
    s = alerting.Sender("https://hooks.example.test/a", opener=opener)
    assert s.send("promote_failed", "i", {}) is True
    assert done.wait(10), "the alert was dropped after its one try"
    assert got == ["promote_failed"] * 3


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


def test_tiering_api_is_the_default_channel_with_no_new_secret():
    s = alerting.from_env({"TIERING_API": "http://arr-webhook.example.test:9876/"})
    assert s.url == "http://arr-webhook.example.test:9876/tiering/alert" and s.token == "" and s.include_paths
    # an explicit URL wins, and then no library path leaves the host
    s2 = alerting.from_env({"TIERING_API": "http://a.example.test", alerting.URL_VAR: "https://ntfy.example.test/t"})
    assert s2.url == "https://ntfy.example.test/t" and not s2.include_paths
    assert "lib_path" not in s2.body("k", "i", {"lib_path": "/a/b", "reason": "r"})["detail"]


def test_the_bearer_token_is_not_sent_on_to_a_redirect_target():
    import http.server
    import threading
    hits = {"b": 0, "auth": None}

    class B(http.server.BaseHTTPRequestHandler):
        def _hit(self):
            hits["b"] += 1
            hits["auth"] = self.headers.get("Authorization")
            self.send_response(200)
            self.end_headers()
        do_GET = do_POST = _hit

        def log_message(self, *a):
            pass
    other = http.server.HTTPServer(("127.0.0.1", 0), B)
    code = [302]

    class A(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(code[0])
            self.send_header("Location", "http://127.0.0.1:%d/x" % other.server_port)
            self.end_headers()

        def log_message(self, *a):
            pass
    first = http.server.HTTPServer(("127.0.0.1", 0), A)
    for srv in (other, first):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        s = alerting.Sender("http://127.0.0.1:%d/a" % first.server_port, "tok", background=False)
        for c in (302, 303):  # stock urllib follows these as a GET and keeps the Authorization header
            code[0] = c
            assert s.send("k", "i", {}) is False
            assert hits["b"] == 0 and hits["auth"] is None
    finally:
        first.shutdown()
        other.shutdown()


def test_an_outside_endpoint_gets_no_path_in_the_reason_either():
    s = alerting.Sender("https://ntfy.example.test/t", include_paths=False)
    b = s.body("promote_failed", "abc", {"reason": "FileNotFoundError: [Errno 2] No such file: '/mnt/user/media/Movies/Some Title (2020)/a.mkv'"})
    assert "/mnt" not in json.dumps(b) and "Some Title" not in json.dumps(b)
    assert b["message"] == "promote_failed id=abc (FileNotFoundError)"
    assert s.body("k", "i", {"reason": "odd /mnt/x text"})["detail"]["reason"] == "error"
    # the in-house route keeps the full reason
    assert "/mnt/x" in alerting.Sender("http://a.example.test/tiering/alert").body("k", "i", {"reason": "e: /mnt/x"})["detail"]["reason"]


def test_a_short_lived_process_delivers_its_alert_before_it_exits(tmp_path):
    import http.server
    import subprocess
    import sys
    import threading
    got = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    code = ("import sys; sys.path.insert(0, %r); from tiering.offload import alerting;"
            "alerting.Sender(%r).send('restub_unreadable', 'i', {'reason': 'x'})"
            % (str(__import__('pathlib').Path(__file__).resolve().parents[3]), "http://127.0.0.1:%d/a" % srv.server_port))
    try:
        for _ in range(5):  # five short processes, each alerting once then exiting
            subprocess.run([sys.executable, "-c", code], check=True, timeout=30)
        assert len(got) == 5
    finally:
        srv.shutdown()
