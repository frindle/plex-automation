"""arr-api lane: a 401/403/429 from an arr needs a person; an answer that is not JSON is a schema fault;
a 5xx or an outage is never reported."""
import json
import urllib.error

import pytest

from tiering.offload import escalate, register


class _Opener:
    def __init__(self, code=None, body=b"x"):
        self.code, self.body = code, body

    def open(self, req, timeout=None):
        if self.code:
            raise urllib.error.HTTPError(req.full_url, self.code, "x", {}, None)

        class R:
            def __enter__(s):
                return s

            def __exit__(s, *a):
                return False

            def read(s, n=-1):
                return self.body
        return R()


class Rec:
    def __init__(self):
        self.calls = []

    def note_status(self, status, *a, **k):
        self.calls.append(("status", status))

    def note(self, cls, signal, raw, **k):
        self.calls.append(("note", cls, signal, raw))

    def note_not_json(self, raw, fn=None):
        self.calls.append(("not-json", raw))


@pytest.fixture
def rec(monkeypatch):
    r = Rec()
    monkeypatch.setattr(escalate, "shared", lambda c: r if c == "arr-api" else None)
    return r


def client(code=None, body=b"x"):
    c = register.ArrClient("http://127.0.0.1:7878", "k", allow_http=True)
    c._opener = _Opener(code, body)
    return c


@pytest.mark.parametrize("code", [401, 403, 429, 500, 503])
def test_status_goes_to_the_reporter_which_filters(rec, code):
    with pytest.raises(register.ArrError):
        client(code).get("/api/v3/movie")
    assert rec.calls == [("status", code)]


def test_bad_json_is_a_schema_fault(rec):
    with pytest.raises(register.ArrError):
        client(body=b"<html>login</html>").get("/api/v3/movie")
    assert rec.calls == [("not-json", b"<html>login</html>")]


def test_reporter_failure_never_fails_the_call(monkeypatch):
    def boom(c):
        raise RuntimeError("x")
    monkeypatch.setattr(escalate, "shared", boom)
    with pytest.raises(register.ArrError, match="arr status 401"):
        client(401).get("/api/v3/movie")
    assert client(body=json.dumps([{"id": 1}]).encode()).get("/api/v3/movie") == [{"id": 1}]


def test_end_to_end_with_a_real_reporter(monkeypatch):
    sent = []

    def opener(req, timeout=None):
        sent.append(json.loads(req.data))

        class R:
            status = 200

            def __enter__(s):
                return s

            def __exit__(s, *a):
                return False
        return R()
    rep = escalate.Reporter("o/r", "arr-api", "http://q.example.test", "t" * 32, opener=opener, mode="on")
    monkeypatch.setattr(escalate, "shared", lambda c: rep)
    for _ in range(3):
        with pytest.raises(register.ArrError):
            client(401).get("/api/v3/movie")
    assert [(b["error_class"], b["signal"], b["count"]) for b in sent] == [("needs-a-person", "auth-refused", 3)]
    # a person acts on a bad key: no pointer and no fixture, so the intake files no code-fix task
    assert "pointer" not in sent[0] and "fixture" not in sent[0]


def _real(monkeypatch):
    sent = []

    class R:
        status = 200

        def __enter__(s):
            return s

        def __exit__(s, *a):
            return False
    rep = escalate.Reporter("o/r", "arr-api", "http://q.example.test", "t" * 32, mode="on",
                            opener=lambda req, timeout=None: (sent.append(json.loads(req.data)), R())[1])
    monkeypatch.setattr(escalate, "shared", lambda c: rep)
    return sent


def test_a_login_page_is_auth_for_a_person_not_a_schema_fault(monkeypatch):
    sent = _real(monkeypatch)
    for _ in range(3):
        with pytest.raises(register.ArrError):
            client(body=b"<!DOCTYPE html><html><body>Sign in</body></html>").get("/api/v3/movie")
    assert [(b["error_class"], b["signal"]) for b in sent] == [("needs-a-person", "auth-refused")]
    assert "pointer" not in sent[0] and "fixture" not in sent[0]


def test_other_non_json_stays_a_code_fixable_schema_fault_with_a_pointer(monkeypatch):
    sent = _real(monkeypatch)
    for _ in range(3):
        with pytest.raises(register.ArrError):
            client(body=b"{broken").get("/api/v3/movie")
    assert sent[0]["error_class"] == "code-fixable" and sent[0]["pointer"]["files"] == ["tiering/offload/register.py"]
