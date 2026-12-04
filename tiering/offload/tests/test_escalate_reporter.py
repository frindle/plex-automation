"""The escalation reporter: classes, fingerprints, persistence, sanitizing, lanes, retries."""
import errno
import json
import os
import urllib.error

import pytest

from tiering.offload import escalate

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


class _Res:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def make(component="newznab", state=None, mode="on", script=None, **kw):
    """A reporter whose opener answers from `script` (statuses or exceptions), then 200."""
    sent, answers = [], list(script or [])

    def opener(req, timeout=None):
        sent.append((dict(req.header_items()), json.loads(req.data)))
        a = answers.pop(0) if answers else 200
        if isinstance(a, BaseException):
            raise a
        if a >= 400:
            raise urllib.error.HTTPError(req.full_url, a, "x", {}, None)
        return _Res(a)
    r = escalate.Reporter("owner/repo", component, "http://queue.example.test", "t" * 32, opener=opener,
                          today=lambda: "2026-12-01", mode=mode, state_path=state, sleep=lambda s: None, **kw)
    return r, sent


def test_count_survives_a_restart(tmp_path):
    st = str(tmp_path / "esc.json")
    r, sent = make(state=st)
    r.note("schema", "feed-not-xml", b"<html>")
    r.note("schema", "feed-not-xml", b"<html>")
    r2, sent2 = make(state=st)  # the process restarted
    assert r2.note("schema", "feed-not-xml", b"<html>") is True
    assert sent2[0][1]["count"] == 3 and sent == []


def test_422_is_never_sent_again_even_after_a_restart(tmp_path):
    st = str(tmp_path / "esc.json")
    r, sent = make(state=st, script=[422])
    for _ in range(3):
        r.note("schema", "feed-not-xml", b"<html>")
    assert len(sent) == 1
    r2, sent2 = make(state=st)
    for _ in range(40):
        r2.note("schema", "feed-not-xml", b"<html>")
    assert sent2 == []


def test_dry_mode_counts_but_sends_nothing(tmp_path):
    st = str(tmp_path / "esc.json")
    r, sent = make(state=st, mode="dry")
    assert [r.note("schema", "feed-not-xml", b"<html>") for _ in range(3)] == [False] * 3
    assert sent == []
    assert json.load(open(st))["rows"] and next(iter(json.load(open(st))["rows"].values()))["count"] == 3
    off, sent = make(mode="off")
    assert off.note("schema", "feed-not-xml", b"<html>") is False and sent == []


def test_error_class_is_code_fixable_or_needs_a_person():
    r, sent = make("arr-api")
    r.note("schema", "answer-not-json", b"[1")
    assert r.note_status(401) is False  # count 1 of 3: a local lane waits for min_count
    r2, sent2 = make("plex-api")
    assert r2.note_status(401) is True
    assert sent2[0][1]["error_class"] == "needs-a-person" and sent2[0][1]["signal"] == "auth-refused"
    r2.note("logic", "x-bad", b"x")
    assert escalate._CLASS_OF["parse"] == "code-fixable" and escalate._CLASS_OF["rate-limit"] == "needs-a-person"
    assert r2.note("bogus", "x-bad", b"x") is False


def test_signal_must_be_a_slug():
    r, sent = make("plex-api")
    assert r.note("auth", "Has Space", b"x") is False
    assert r.note("auth", "a" * 49, b"x") is False
    assert r.note("auth", "a" * 48, b"x") is True


def test_body_carries_no_title_path_host_key_and_digits_are_zero():
    r, sent = make("mediainfo")
    raw = (b'{"message": "Movie.Title.2020 /mnt/user/media/Movies/x.mkv on host nas.lan apikey=ABCDEF1234567890ABCDEF1234",'
           b' "id": 1234}')
    for _ in range(3):
        r.note("parse", "mediainfo-bad", raw)
    body = sent[0][1]
    text = json.dumps(body)
    for leak in ("Movie", "/mnt", "nas.lan", "ABCDEF", "1234", "x.mkv"):
        assert leak not in text, leak
    assert not any(c.isdigit() for c in body["fixture"]["text"] + json.dumps(body["fields"]))
    assert body["pointer"]["test"] == "tests/unit/test_escalate_mediainfo.py"


@pytest.mark.parametrize("text", [
    "see /mnt/user/data/media/Some Title (2020)/file.mkv now",
    "http://192.168.1.5:8989/api/v3/series?apikey=abc123",
    "host sonarr.home.example failed",
    "token=abcdefghijklmnop and bearer abcdefghijklmnopqrstuvwxyz",
    "mail me@example.com",
    "key ABCDEFGHIJKLMNOPQRSTUVWXYZ012345",
])
def test_sanitize_removes_private_text(text):
    out = escalate.sanitize(text)
    for leak in ("mnt", "Title", "192", "sonarr", "home", "abc", "example", "ABCDEFGH", "me@"):
        assert leak not in out, (leak, out)
    assert not any(c.isdigit() and c != "0" for c in out)


def test_never_reports_timeouts_5xx_outages_or_disk_full():
    r, sent = make("plex-api")
    for sig in ("request-timeout", "arr-5xx", "arr-outage", "disk-full", "enospc-write", "arr-unreachable"):
        assert escalate.is_reportable(sig) is False
        assert r.note("logic", sig, b"x") is False
    for status in (500, 502, 503, 504, 404, 200):
        assert escalate.classify_status(status) is None
        assert r.note_status(status) is False
    assert escalate.classify_status(429) == ("needs-a-person", "rate-limited")
    assert escalate.classify_exception(TimeoutError()) is None
    assert escalate.classify_exception(ConnectionRefusedError()) is None
    assert escalate.classify_exception(OSError(errno.ENOSPC, "full")) is None
    assert escalate.classify_exception(RuntimeError("arr unreachable: URLError")) is None
    assert escalate.classify_exception(KeyError("a")) == ("code-fixable", "handler-raises")
    assert sent == []


def test_a_handler_raising_repeatedly_is_logic_with_files_and_fn():
    r, sent = make("arr-api")
    for _ in range(3):
        r.note_exception(KeyError("secret name"), fn="notify.rescan", files=["tiering/offload/notify.py", "/etc/x", "../y"])
    b = sent[0][1]
    assert b["signal"] == "handler-raises" and b["error_class"] == "code-fixable"
    assert b["pointer"]["files"] == ["tiering/offload/notify.py"] and b["pointer"]["fn"] == "notify.rescan"
    assert "secret" not in json.dumps(b) and "KeyError" in json.dumps(b)


def test_retries_network_errors_and_5xx_only():
    r, sent = make("plex-api", script=[OSError("down"), 502, 200])
    assert r.note("auth", "auth-refused", b"x") is True and len(sent) == 3
    for code in (400, 401):
        r, sent = make("plex-api", script=[code, 200])
        assert r.note("auth", "auth-refused", b"x") is False and len(sent) == 1, code
    r, sent = make("plex-api", script=[503, 200])  # 503 is a 5xx: retried
    assert r.note("auth", "auth-refused", b"x") is True and len(sent) == 2
    r, sent = make("plex-api", script=[OSError("a"), OSError("b"), OSError("c"), 200])
    assert r.note("auth", "auth-refused", b"x") is False and len(sent) == 3


def test_a_failed_send_is_tried_again_after_the_backoff_not_on_every_note():
    clock = [1000.0]
    r, sent = make("plex-api", script=[500] * 3, now=lambda: clock[0])
    assert r.note("auth", "auth-refused", b"x") is False and len(sent) == 3
    assert r.note("auth", "auth-refused", b"x") is False and len(sent) == 3  # still backing off
    clock[0] += escalate.BACKOFF_S + 1
    assert r.note("auth", "auth-refused", b"x") is True  # retried, with the latest count
    assert sent[-1][1]["count"] == 3 and len(sent) == 4


def test_never_raises_on_bad_state_or_opener(tmp_path):
    r, _ = make("plex-api", state=str(tmp_path / "no" / "dir" / "s.json"))
    assert r.note("auth", "auth-refused", b"x") is True
    (tmp_path / "bad.json").write_text("{not json")
    r, _ = make("plex-api", state=str(tmp_path / "bad.json"))
    assert r.note("auth", "auth-refused", b"x") is True
    r, _ = make("plex-api", script=[RuntimeError("boom")] * 5)
    assert r.note("auth", "auth-refused", b"x") is False
    assert r.note(None, None, None) is False
    r.note_exception(None)  # must not raise


def test_lanes_are_the_agreed_lists():
    assert escalate.LOCAL_COMPONENTS == ("newznab", "arr-api", "mediainfo")
    notify = [c for c in escalate.COMPONENTS if c not in escalate.LOCAL_COMPONENTS]
    assert notify == ["plex-api", "title-match", "tiering-move", "tierfs", "purge-guard", "app-auth", "speed-cap"]
    for c in escalate.LOCAL_COMPONENTS:
        lane = escalate.LANES[c]
        assert escalate.min_count(c) == 3
        for rel in (lane["default_file"], lane["test"], lane["fixture"]):
            assert os.path.exists(os.path.join(ROOT, rel)), rel
        assert lane["fixture"].startswith(escalate.FIXTURE_DIR + "/")
    for c in notify:
        assert escalate.min_count(c) == 1 and set(escalate.LANES[c]) == {"lane"}


def test_notify_only_lane_posts_at_count_one_with_no_pointer_or_fixture():
    r, sent = make("purge-guard")
    assert r.note("policy", "purge-blocked", b"guard") is True
    b = sent[0][1]
    assert b["error_class"] == "needs-a-person" and b["count"] == 1 and "pointer" not in b and "fixture" not in b


def test_unregistered_component_sends_nothing():
    r, sent = make("not-a-lane")
    assert r.note("auth", "auth-refused", b"x") is False and sent == []


def test_a_step_reached_while_the_previous_post_is_in_flight_is_sent_on_the_next_note():
    import threading
    gate, started, sent = threading.Event(), threading.Event(), []

    def opener(req, timeout=None):
        sent.append(json.loads(req.data)["count"])
        started.set()
        gate.wait(5)
        return _Res(200)
    r = escalate.Reporter("owner/repo", "plex-api", "http://queue.example.test", "t" * 32, opener=opener,
                          today=lambda: "2026-12-01", mode="on", sleep=lambda s: None)
    t = threading.Thread(target=lambda: r.note("auth", "auth-refused", b"{}"))
    t.start()
    assert started.wait(5)
    assert r.note("auth", "auth-refused", b"{}") is False  # 2: in flight
    assert r.note("auth", "auth-refused", b"{}") is False  # 3: a step, but the first POST has not returned
    gate.set()
    t.join(5)
    assert r.note("auth", "auth-refused", b"{}") is True  # 4: sends the step that was missed
    assert sent == [1, 4]


def test_reporter_default_mode_is_dry():
    def opener(req, timeout=None):
        pytest.fail("the default mode must not touch the network")
    r = escalate.Reporter("owner/repo", "plex-api", "http://queue.example.test", "t" * 32, opener=opener,
                          today=lambda: "2026-12-01", sleep=lambda s: None)
    assert r.mode == "dry"
    assert r.note("auth", "auth-refused", b"{}") is False
