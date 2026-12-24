"""Reporter state and posting rules: the 60-day window, answers that are not retried, backoff, the file lock,
expiry, the POST outside the lock, JSON key sanitizing, no pointer for a person."""
import json
import threading
import time
import urllib.error

from tiering.offload import escalate


class _Res:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def make(component="plex-api", state=None, mode="on", script=None, today="2026-12-02", opener=None, **kw):
    sent, answers = [], list(script or [])

    def default(req, timeout=None):
        sent.append(json.loads(req.data))
        a = answers.pop(0) if answers else 200
        if isinstance(a, BaseException):
            raise a
        if a >= 400:
            raise urllib.error.HTTPError(req.full_url, a, "x", {}, None)
        return _Res()
    r = escalate.Reporter("o/r", component, "http://q.example.test", "t" * 32, opener=opener or default,
                          today=(today if callable(today) else (lambda: today)), mode=mode, state_path=state,
                          sleep=lambda s: None, **kw)
    return r, sent


def test_a_save_that_fails_leaves_no_temporary_file(tmp_path, monkeypatch):
    r, _ = make(component="newznab", state=str(tmp_path / "s.json"), mode="dry")

    def full(src, dst):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(escalate.os, "replace", full)
    for _ in range(3):
        r.note("schema", "feed-not-xml", b"x")
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".esc")] == []


def test_first_day_never_goes_back_more_than_59_days(tmp_path):
    st = tmp_path / "s.json"
    r0, _ = make(state=str(st), mode="dry")
    r0.note("auth", "auth-refused", b"x")
    key = next(iter(r0._rows))
    # a row first seen 92 days ago and still being seen: the persisted first_day never moves forward
    st.write_text(json.dumps({"rows": {key: {"count": 2, "first": "2026-09-01", "last": "2026-12-01"}}}))
    r, sent = make(state=str(st), today="2026-12-02")
    assert r.note("auth", "auth-refused", b"x") is True
    assert sent[0]["first_day"] == "2026-10-04" and sent[0]["last_day"] == "2026-12-02"


def _notes_a_day_apart(status, n):
    clock = [0.0]
    r, sent = make(script=[status] * 20, now=lambda: clock[0])
    for _ in range(n):
        r.note("auth", "auth-refused", b"x")
        clock[0] += 25 * 3600  # past BACKOFF_MAX_S: a pending row would be re-sent on the next note
    return sent


def test_a_400_is_not_posted_again_on_every_later_note():
    # the component is not registered yet: the expected answer today
    assert [b["count"] for b in _notes_a_day_apart(400, 8)] == [1, 3]  # only the count steps; no pending re-send


def test_a_401_is_not_pending_either():
    assert [b["count"] for b in _notes_a_day_apart(401, 4)] == [1, 3]


def test_a_digit_never_leaves_the_host():
    import re
    assert escalate.sanitize("status 401 at 2026 port 8989 build 7") == "status 000 at 0000 port 0000 build 0"
    r, sent = make("arr-api")
    for _ in range(3):
        r.note_status(401)
    assert sent and "status 000" in sent[0]["fields"]["answer"]
    assert not re.search(r"[1-9]", json.dumps(sent[0]["fields"]))


def test_network_error_and_5xx_are_pending_with_a_backoff_that_doubles():
    clock = [0.0]
    r, sent = make(script=[OSError("down")] * 60, now=lambda: clock[0])
    r.note("auth", "auth-refused", b"x")  # count 1: 3 tries in the call
    assert len(sent) == 3
    r.note("auth", "auth-refused", b"x")  # count 2 is no step and the first wait (10 min) is not over
    assert len(sent) == 3
    clock[0] = 601
    r.note("auth", "auth-refused", b"x")  # count 3 is a step: sent, fails again, the wait doubles
    assert len(sent) == 6
    clock[0] = 1000
    r.note("auth", "auth-refused", b"x")  # count 4: pending, but the 20 minute wait runs to 1801
    assert len(sent) == 6
    clock[0] = 1802
    r.note("auth", "auth-refused", b"x")
    assert len(sent) == 9


def test_two_components_noting_at_once_lose_no_count(tmp_path):
    st = str(tmp_path / "s.json")
    a, _ = make("newznab", state=st, mode="dry")
    b, _ = make("arr-api", state=st, mode="dry")

    def run(r):
        for _ in range(150):
            r.note("schema", "answer-not-json", b"<html>")
    ts = [threading.Thread(target=run, args=(r,)) for r in (a, b)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    rows = json.load(open(st))["rows"]
    counts = {k.split(":")[0]: v["count"] for k, v in rows.items()}
    assert counts == {"newznab": 150, "arr-api": 150}
    c, _ = make("newznab", state=st, mode="dry")
    assert next(iter(c._rows.values()))["count"] == 150


def test_a_refusal_written_by_another_process_is_not_lost(tmp_path):
    st = str(tmp_path / "s.json")
    a, sent_a = make(state=st, script=[422])
    a.note("auth", "auth-refused", b"x")  # the queue refuses it: flagged on disk
    b, sent_b = make(state=st)  # a second writer (a by-hand CLI) that loaded before the refusal
    b._rows = {k: {"count": 1, "first": "2026-12-02", "last": "2026-12-02"} for k in a._rows}
    b.note("auth", "auth-refused", b"x")  # merging takes the refusal in
    c, sent_c = make(state=st)
    for _ in range(40):
        c.note("auth", "auth-refused", b"x")
    assert sent_b == [] and sent_c == []


def test_a_component_is_not_silenced_after_twenty_shapes(tmp_path):
    st = str(tmp_path / "s.json")
    r, sent = make(state=st)
    got = [r.note("auth", "sig-%d" % i, b"x") for i in range(30)]
    assert all(got) and len(sent) == 30
    live = [k for k, v in r._rows.items() if not v.get("refused")]
    assert len(live) <= escalate.MAX_KINDS
    r2, sent2 = make(state=st)  # and after a restart
    assert r2.note("auth", "sig-new", b"x") is True


def test_rows_not_seen_for_the_window_expire():
    day = ["2026-09-01"]
    r, sent = make(today=lambda: day[0], mode="dry")
    for i in range(20):
        r.note("auth", "old-%d" % i, b"x")
    day[0] = "2026-12-02"
    r.note("auth", "fresh", b"x")
    assert len(r._rows) == 1


def test_refused_rows_are_kept_but_capped():
    r, _ = make(script=[422] * 300)
    for i in range(escalate.MAX_REFUSED + 30):
        r.note("auth", "s%d" % i, b"x")
    assert len([1 for v in r._rows.values() if v.get("refused")]) <= escalate.MAX_REFUSED


def test_the_post_runs_outside_the_lock_so_other_threads_keep_going():
    entered, release = threading.Event(), threading.Event()

    calls = []

    def slow(req, timeout=None):
        calls.append(1)
        if len(calls) == 1:  # only the first POST blocks; the second one must get through
            entered.set()
            release.wait(5)
        return _Res()
    r, _ = make(opener=slow)
    t = threading.Thread(target=lambda: r.note("auth", "slow-one", b"x"))
    t.start()
    assert entered.wait(5)
    done = []
    t2 = threading.Thread(target=lambda: done.append(r.note("auth", "other", b"y")))
    t2.start()
    t2.join(2)
    finished = bool(done) and not t2.is_alive()  # checked while the first POST is still blocked
    release.set()
    t.join(5)
    assert finished  # it was not stuck behind the first POST


def test_a_background_reporter_returns_at_once_while_the_queue_is_unreachable():
    release, started = threading.Event(), threading.Event()

    def hung(req, timeout=None):
        started.set()
        release.wait(5)
        return _Res()
    r, sent = make(opener=hung, background=True)
    t0 = time.monotonic()
    r.note("auth", "hung-queue", b"x")
    assert time.monotonic() - t0 < 1.0  # the caller was not held by the POST
    assert started.wait(5)
    release.set()
    r.drain()
    assert not r._inflight


def test_a_json_map_keyed_by_a_title_leaks_no_key():
    raw = json.dumps({"Some Show Title": {"id": 1}, "Heat": [], "/mnt/x/y": 1, "tmdbId": 5}).encode()
    shape = escalate.shape_of_json(raw)
    assert "Some" not in shape and "Heat" not in shape and "mnt" not in shape and "tmdbId: int" in shape
    r, sent = make("arr-api")
    for _ in range(3):
        r.note("schema", "shape-drift", raw)
    assert "Heat" not in json.dumps(sent) and "Some" not in json.dumps(sent)


def test_needs_a_person_carries_no_pointer_or_fixture_even_in_a_local_lane():
    r, sent = make("arr-api")
    for _ in range(3):
        r.note_status(401)
    assert sent and all("pointer" not in b and "fixture" not in b for b in sent)
    assert sent[0]["error_class"] == "needs-a-person"
    r2, sent2 = make("arr-api")
    for _ in range(3):
        r2.note("schema", "answer-not-json", b"[1")
    assert sent2[0]["pointer"]["files"] and sent2[0]["fixture"]


def test_login_page_is_auth():
    r, sent = make("arr-api")
    for _ in range(3):
        r.note_not_json(b"<!doctype html><title>Login</title>")
    assert sent[0]["error_class"] == "needs-a-person" and "pointer" not in sent[0]
