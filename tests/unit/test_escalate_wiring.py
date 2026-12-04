"""Producers and the alert route at the repo root: arr_health reports a mediainfo message format it can no longer parse, the purge guard
reports a refused batch, arr-webhook takes the tiering runner's alerts at /tiering/alert (so they reach /digest
with no new secret), and the image carries the reporter."""
import json
import os
import tempfile

import pytest

_TMP = tempfile.mkdtemp()
os.environ['ACTIVITY_LOG'] = os.path.join(_TMP, 'activity.jsonl')
os.environ['REMOVAL_LOG'] = os.path.join(_TMP, 'removal-audit.jsonl')
aw = __import__('arr-webhook')
import arr_health as ah  # noqa: E402
from tiering.offload import escalate  # noqa: E402
from test_arr_health import EP_PATH, MOVIE_PATH, FakeIO, err  # noqa: E402

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class Rec:
    def __init__(self):
        self.notes = []

    def note(self, cls, signal, raw, **kw):
        self.notes.append((cls, signal, kw.get('fn')))


@pytest.fixture
def rec(monkeypatch):
    r = Rec()
    monkeypatch.setattr(escalate, 'shared', lambda c: r if c in ('mediainfo', 'purge-guard') else None)
    return r


def test_broken_files_are_not_a_code_fault_and_are_never_reported(rec):
    io, st = FakeIO(), {}
    io.logs['Sonarr'], io.logs['Radarr'] = [err(EP_PATH)], [err(MOVIE_PATH)]
    ah.broken_files_pass(io, st, 2_000_000_000.0, apply=False)
    ah.broken_files_pass(io, st, 2_000_000_000.0 + 7200, apply=False)
    assert EP_PATH in st['broken'] and rec.notes == []


def test_an_arr_message_format_the_regex_no_longer_matches_is_a_parse_report(rec):
    io, st = FakeIO(), {}
    io.logs['Sonarr'] = [{'message': 'Unable to parse media info (new format) for item 7', 'time': '2026-12-01T00:00:00Z'}]
    ah.broken_files_pass(io, st, 2_000_000_000.0, apply=False)
    assert rec.notes == [('parse', 'mediainfo-format-drift', 'mediainfo_error_paths')]


def test_a_reporter_that_raises_never_breaks_the_pass(monkeypatch):
    def boom(c):
        raise RuntimeError('x')
    monkeypatch.setattr(escalate, 'shared', boom)
    io, st = FakeIO(), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    ah.broken_files_pass(io, st, 2_000_000_000.0, apply=False)
    assert EP_PATH in st['broken']


def test_the_purge_guard_refusing_a_batch_is_reported_for_a_person(rec):
    targets = [{'hash': 'h%d' % i} for i in range(aw.PURGE_QUEUED_MAX_BATCH + 1)]
    assert aw.purge_queued_superseded(targets) == (0, [])
    assert rec.notes == [('policy', 'purge-batch-over-cap', 'purge_queued_superseded')]


def test_purge_guard_report_reaches_a_real_reporter_as_needs_a_person(monkeypatch):
    sent = []

    class R:
        status = 200

        def __enter__(s):
            return s

        def __exit__(s, *a):
            return False
    rep = escalate.Reporter('o/r', 'purge-guard', 'http://q.example.test', 't' * 32, mode='on',
                            opener=lambda req, timeout=None: (sent.append(json.loads(req.data)), R())[1])
    monkeypatch.setattr(escalate, 'shared', lambda c: rep)
    aw.purge_queued_superseded([{'hash': 'h%d' % i} for i in range(aw.PURGE_QUEUED_MAX_BATCH + 1)])
    assert sent[0]['component'] == 'purge-guard' and sent[0]['error_class'] == 'needs-a-person'
    assert 'pointer' not in sent[0]


def test_alert_route_writes_the_activity_log_and_pushes(monkeypatch, tmp_path):
    log = tmp_path / 'a.jsonl'
    monkeypatch.setattr(aw, 'ACTIVITY_LOG', str(log))
    pushed = []
    monkeypatch.setattr(aw, 'send_pushover', lambda title, msg, url=None: pushed.append((title, msg)))
    c = aw.app.test_client()
    r = c.post('/tiering/alert', json={'kind': 'promote_failed', 'id': 'abc', 'detail': {'reason': 'chunk mismatch'}})
    assert r.status_code == 200
    row = json.loads(log.read_text().splitlines()[0])
    assert row['category'] == 'tiering-alert' and 'promote_failed' in row['summary'] and 'chunk mismatch' in row['summary']
    assert pushed and pushed[0][0] == 'plex tiering: promote_failed'
    assert c.post('/tiering/alert', json={'id': 'x'}).status_code == 400
    assert c.post('/tiering/alert', data='junk').status_code == 400


def test_alert_route_push_carries_the_error_type_not_the_text(monkeypatch, tmp_path):
    log = tmp_path / 'a.jsonl'
    monkeypatch.setattr(aw, 'ACTIVITY_LOG', str(log))
    pushed = []
    monkeypatch.setattr(aw, 'send_pushover', lambda title, msg, url=None: pushed.append((title, msg)))
    reason = "FileNotFoundError: [Errno 2] No such file: '/data/Media/Movies/Some Title (2001)/x.mkv'"
    aw.app.test_client().post('/tiering/alert', json={'kind': 'promote_failed', 'id': 'abc', 'detail': {'reason': reason}})
    assert pushed[0][1] == 'promote_failed id=abc (FileNotFoundError)'
    assert 'Some Title' in log.read_text()  # the activity log keeps the full text


def test_alert_route_entry_is_in_the_digest(monkeypatch, tmp_path):
    monkeypatch.setattr(aw, 'ACTIVITY_LOG', str(tmp_path / 'a.jsonl'))
    monkeypatch.setattr(aw, 'DIGEST_STATE', str(tmp_path / 'd.json'))
    monkeypatch.setattr(aw, 'send_pushover', lambda *a, **k: None)
    c = aw.app.test_client()
    c.post('/tiering/alert', json={'kind': 'restub_unreadable', 'id': 'i1', 'detail': {}})
    entries = c.get('/digest?format=json').get_json()['entries']
    assert any(e['category'] == 'tiering-alert' and 'restub_unreadable' in e['summary'] for e in entries)


def test_the_image_copies_the_reporter_that_arr_health_imports():
    docker = open(os.path.join(HERE, 'Dockerfile')).read()
    assert 'COPY tiering/offload/escalate.py .' in docker
    src = open(os.path.join(HERE, 'arr_health.py')).read()
    assert 'import escalate as mod' in src
