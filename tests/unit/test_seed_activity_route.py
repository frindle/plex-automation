"""GET /seed-activity: auth enforced, counts shape, detail rows carry no name field. Made-up data."""
import pytest

import seed_activity as sa

aw = __import__('arr-webhook')
NOW = 1_000_000_000


@pytest.fixture
def client(monkeypatch, tmp_path):
    tok = tmp_path / 'tokens'
    tok.write_text('# t\ntoken-aaaa\n')
    monkeypatch.setenv('APP_AUTH_TOKEN_FILE', str(tok))
    monkeypatch.setenv('APP_AUTH_MODE', 'enforce')
    rep_path = tmp_path / 'report.json'
    monkeypatch.setattr(aw, 'SEED_ACTIVITY_REPORT', str(rep_path))
    torrents = {'aa': {'total_uploaded': 5, 'seeding_time': 30 * 86400, 'time_since_upload': 86400,
                       'is_finished': True, 'progress': 100.0, 'label': 'radarr', 'tracker_host': 'x.example',
                       'name': 'Secret.Name'}}
    rep = sa.report({'hashes': {}}, torrents, NOW, sa.make_cfg(21, 14, env={}))
    sa.save_report(str(rep_path), rep)
    aw.app.config['PROPAGATE_EXCEPTIONS'] = True
    c = aw.app.test_client()
    c.environ_base['REMOTE_ADDR'] = 'remote-peer'
    return c, rep_path


AUTH = {'Authorization': 'Bearer token-aaaa'}


def test_auth_enforced(client):
    c, _ = client
    assert c.get('/seed-activity').status_code == 403
    assert c.get('/seed-activity', headers={'Authorization': 'Bearer wrong'}).status_code == 403


def test_counts_shape(client):
    c, _ = client
    r = c.get('/seed-activity', headers=AUTH)
    assert r.status_code == 200
    body = r.get_json()
    assert body['ok'] is True and body['total'] == 1 and body['counts']['active'] == 1
    assert 'rows' not in body and 'by_tracker' in body and 'uploaded_gb' in body


def test_detail_rows_have_no_name(client):
    c, _ = client
    body = c.get('/seed-activity?detail=1', headers=AUTH).get_json()
    assert len(body['rows']) == 1
    assert 'name' not in body['rows'][0] and 'Secret.Name' not in str(body)


def test_no_report_yet(client):
    c, p = client
    p.unlink()
    assert c.get('/seed-activity', headers=AUTH).status_code == 404
