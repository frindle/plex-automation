"""app-auth and speed-cap report their fault once; arr-webhook says at start whether an alert reaches a phone
and tells the alerting test whether Pushover took it. No credentials appear in a log line."""
import logging
import os
import tempfile

import pytest

_TMP = tempfile.mkdtemp()
os.environ['ACTIVITY_LOG'] = os.path.join(_TMP, 'activity.jsonl')
os.environ['REMOVAL_LOG'] = os.path.join(_TMP, 'removal-audit.jsonl')
aw = __import__('arr-webhook')
import app_auth  # noqa: E402
import speed_cap  # noqa: E402
from tiering.offload import escalate  # noqa: E402
from test_app_auth import env, get  # noqa: E402,F401,F811


class Rec:
    def __init__(self):
        self.notes = []

    def note(self, cls, signal, raw, **kw):
        self.notes.append((cls, signal, kw.get('fn')))

    def note_exception(self, exc, fn=None, files=None, signal=None):
        c = escalate.classify_exception(exc)
        if c:
            self.note(c[0], signal or c[1], b'', fn=fn)


@pytest.fixture
def rec(monkeypatch):
    r = Rec()
    monkeypatch.setattr(escalate, 'shared', lambda c: r if c in ('app-auth', 'speed-cap') else None)
    monkeypatch.setattr(app_auth, '_esc_last', [None])
    return r


def test_a_rejected_token_is_one_app_auth_note_and_a_probe_is_none(env, rec):  # noqa: F811
    get()                                           # no credential: a probe, not a fault
    assert rec.notes == []
    assert get(Authorization='Bearer wrong-token-value').status_code == 403
    assert rec.notes == [('auth', 'credential-refused', None)]
    get(Authorization='Bearer wrong-token-value')   # inside the gap: not counted again
    assert len(rec.notes) == 1


def test_log_mode_serves_the_request_and_files_no_refused_note(env, rec, monkeypatch):  # noqa: F811
    monkeypatch.setenv('APP_AUTH_MODE', 'log')
    r = get(Authorization='Bearer wrong-token-value')
    assert r.status_code != 403
    assert rec.notes == []


def test_speed_cap_apply_failure_is_one_note_and_still_raises(rec):
    def rpc(method, params):
        raise RuntimeError('rpc broke')
    with pytest.raises(RuntimeError):
        speed_cap.capped_operation(rpc, 'ab' * 20, lambda: True, sleep=lambda s: None)
    assert rec.notes == [(escalate.CODE_FIXABLE, 'cap-call-failed', 'apply_cap')]


def test_speed_cap_restore_failure_is_one_note_and_still_raises(rec):
    def rpc(method, params):
        if method == 'core.get_torrent_status':
            return {'state': 'Seeding', speed_cap.CAP_FIELD: -1}
        if rpc.n:
            raise RuntimeError('rpc broke')
        rpc.n += 1
    rpc.n = 0
    with pytest.raises(RuntimeError):
        speed_cap.capped_operation(rpc, 'ab' * 20, lambda: True, sleep=lambda s: None)
    assert rec.notes == [(escalate.CODE_FIXABLE, 'cap-call-failed', 'restore_cap')]


def test_speed_cap_outage_is_never_reported(rec):
    def rpc(method, params):
        raise ConnectionError('deluge unreachable')
    with pytest.raises(ConnectionError):
        speed_cap.capped_operation(rpc, 'ab' * 20, lambda: True, sleep=lambda s: None)
    assert rec.notes == []


def test_reach_line_says_push_when_credentials_are_set(monkeypatch, caplog):
    monkeypatch.setattr(aw, 'PUSHOVER_TOKEN', 'tok-secret-value')
    monkeypatch.setattr(aw, 'PUSHOVER_USER', 'user-secret-value')
    with caplog.at_level(logging.INFO):
        aw.log_alert_reach()
    text = ' '.join(caplog.messages)
    assert 'reach a phone' in text and 'secret' not in text and len(caplog.messages) == 1


def test_reach_line_says_digest_only_without_credentials(monkeypatch, caplog):
    monkeypatch.setattr(aw, 'PUSHOVER_TOKEN', '')
    monkeypatch.setattr(aw, 'PUSHOVER_USER', '')
    with caplog.at_level(logging.INFO):
        aw.log_alert_reach()
    assert 'only the digest page' in ' '.join(caplog.messages) and len(caplog.messages) == 1


def test_alert_route_reports_whether_pushover_took_it(monkeypatch):
    c = aw.app.test_client()
    monkeypatch.setattr(aw, 'PUSHOVER_TOKEN', '')
    monkeypatch.setattr(aw, 'PUSHOVER_USER', '')
    r = c.post('/tiering/alert', json={'kind': 'alert_test', 'detail': 'x'})
    assert r.get_json().get('pushed') is False
    assert c.get('/tiering/alert-channel').get_json() == {'ok': True, 'push': False}
    monkeypatch.setattr(aw, 'PUSHOVER_TOKEN', 't')
    monkeypatch.setattr(aw, 'PUSHOVER_USER', 'u')
    monkeypatch.setattr(aw, 'send_pushover', lambda *a, **k: True)
    assert c.post('/tiering/alert', json={'kind': 'alert_test', 'detail': 'x'}).get_json().get('pushed') is True
    assert c.get('/tiering/alert-channel').get_json()['push'] is True
