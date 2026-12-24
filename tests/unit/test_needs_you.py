"""The needs-you page: an item opens only from an alert that carries needs_you, pushes once (grouped within
30 minutes), closes by itself, and a decision must match an open item and its own action."""
import os
import tempfile

import pytest

_TMP = tempfile.mkdtemp()
os.environ['ACTIVITY_LOG'] = os.path.join(_TMP, 'activity.jsonl')
os.environ['REMOVAL_LOG'] = os.path.join(_TMP, 'removal-audit.jsonl')
aw = __import__('arr-webhook')
import needs_you as ny  # noqa: E402
from test_app_auth import client, env  # noqa: E402,F401

BEARER = {'Authorization': 'Bearer token-aaaa'}


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setattr(aw, 'ACTIVITY_LOG', str(tmp_path / 'a.jsonl'))
    monkeypatch.setattr(aw, 'NEEDS_YOU_STATE', str(tmp_path / 'ny.json'))
    monkeypatch.setenv('NEEDS_YOU_URL', 'https://page.example.test/needs-you')
    pushes = []
    monkeypatch.setattr(aw, 'send_pushover', lambda title, msg, url=None: pushes.append((title, msg, url)) or True)
    c = aw.app.test_client()
    c.pushes = pushes
    return c


def age(c, seconds):
    """Move the last push back in time."""
    d = ny._load(aw.NEEDS_YOU_STATE)
    d['push']['last'] -= seconds
    ny._save(aw.NEEDS_YOU_STATE, d)


def open_item(c, key='promote:a1', kind='promote_gave_up', title='Some <b>Title</b>', actions=('retry', 'restore', 'leave')):
    return c.post('/tiering/alert', json={'kind': kind, 'id': 'a1', 'detail': {'reason': 'x'}, 'needs_you': {
        'key': key, 'title': title, 'text': 'It keeps failing.', 'actions': list(actions)}}, headers=BEARER)


def state(c):
    return ny._load(aw.NEEDS_YOU_STATE)['items']


def test_an_ordinary_alert_never_pushes_and_stays_on_the_digest(app):
    for kind in ('promote_failed', 'background_replace_failed', 'live_rebuild_started'):
        assert app.post('/tiering/alert', json={'kind': kind, 'id': 'x', 'detail': {}}).get_json()['pushed'] is False
    assert app.pushes == [] and state(app) == {}
    assert 'promote_failed' in open(aw.ACTIVITY_LOG).read()


def test_the_operators_alert_test_still_pushes(app):
    assert app.post('/tiering/alert', json={'kind': 'alert_test', 'id': 'test', 'detail': {}}).get_json()['pushed'] is True


def test_an_item_opens_with_one_push_that_carries_no_title_or_id(app):
    assert open_item(app).status_code == 200
    open_item(app)  # the same item again: counted, not pushed again
    assert len(app.pushes) == 1
    title, msg, url = app.pushes[0]
    assert msg == 'Needs you: a file will not come back to the library disk.' and url == 'https://page.example.test/needs-you'
    assert 'Title' not in msg and 'a1' not in msg
    it = state(app)['promote:a1']
    assert it['count'] == 2 and it['state'] == 'open' and it['actions'] == ['retry', 'restore', 'leave']


def test_no_link_when_the_url_is_unset(app, monkeypatch):
    monkeypatch.delenv('NEEDS_YOU_URL')
    open_item(app)
    assert app.pushes[0][2] is None


def test_items_inside_30_minutes_go_out_as_one_push_with_the_number(app):
    open_item(app, 'promote:a')
    open_item(app, 'swap:b', 'swap_stuck', actions=('undo_swap',))
    open_item(app, 'mount', 'tierfs_mount_dead', actions=())
    assert len(app.pushes) == 1
    age(app, 1799)
    app.get('/tiering/needs-you/decisions')
    assert len(app.pushes) == 1
    age(app, 2)
    app.get('/tiering/needs-you/decisions')
    assert len(app.pushes) == 2 and app.pushes[1][1].startswith('2 things need you:')
    app.get('/tiering/needs-you/decisions')
    assert len(app.pushes) == 2


def test_a_close_message_ends_the_item_without_a_push_or_digest_line(app):
    open_item(app)
    app.post('/tiering/alert', json={'kind': 'needs_you_closed', 'id': '-', 'needs_you': {'key': 'promote:a1', 'close': True}})
    assert state(app)['promote:a1']['state'] == 'done' and len(app.pushes) == 1
    assert 'needs_you_closed' not in open(aw.ACTIVITY_LOG).read()
    open_item(app)  # it fails again later: a new item
    assert state(app)['promote:a1']['state'] == 'open' and state(app)['promote:a1']['count'] == 1


def test_a_decision_is_handed_out_once_and_its_result_closes_it(app):
    open_item(app)
    assert app.post('/needs-you/decide', json={'key': 'promote:a1', 'action': 'retry'}).status_code == 200
    d = app.get('/tiering/needs-you/decisions').get_json()['decisions']
    assert d == [{'key': 'promote:a1', 'action': 'retry', 'seq': 1}]
    assert app.post('/needs-you/decide', json={'key': 'promote:a1', 'action': 'retry'}).status_code == 409  # already decided
    assert app.post('/tiering/needs-you/result', json={'key': 'promote:a1', 'seq': 99, 'ok': True, 'text': 'x'}).status_code == 409
    assert app.post('/tiering/needs-you/result', json={'key': 'promote:a1', 'seq': 1, 'ok': True, 'text': 'Done it.'}).status_code == 200
    assert state(app)['promote:a1']['state'] == 'done' and app.get('/tiering/needs-you/decisions').get_json()['decisions'] == []
    assert app.post('/tiering/needs-you/result', json={'key': 'promote:a1', 'seq': 1, 'ok': False, 'text': 'x'}).status_code == 409


def test_a_failed_decision_is_the_one_second_push_and_can_be_tried_again(app):
    open_item(app)
    app.post('/needs-you/decide', json={'key': 'promote:a1', 'action': 'restore'})
    age(app, 1801)
    app.post('/tiering/needs-you/result', json={'key': 'promote:a1', 'seq': 1, 'ok': False, 'text': 'busy'})
    assert len(app.pushes) == 2 and app.pushes[1][1] == 'Needs you: a fix did not work.'
    assert state(app)['promote:a1']['state'] == 'failed'
    assert app.post('/needs-you/decide', json={'key': 'promote:a1', 'action': 'retry'}).status_code == 200


def test_unknown_key_foreign_action_and_leave(app):
    open_item(app)
    assert app.post('/needs-you/decide', json={'key': 'nope', 'action': 'retry'}).status_code == 409
    assert app.post('/needs-you/decide', json={'key': 'promote:a1', 'action': 'undo_swap'}).status_code == 409
    assert app.post('/needs-you/decide', json={'key': 'promote:a1', 'action': 'rm -rf /'}).status_code == 409
    assert app.post('/needs-you/decide', json={'key': ['x'], 'action': {}}).status_code == 409
    assert app.get('/tiering/needs-you/decisions').get_json()['decisions'] == []
    assert app.post('/needs-you/decide', json={'key': 'promote:a1', 'action': 'leave'}).status_code == 200
    assert state(app)['promote:a1']['state'] == 'done' and app.get('/tiering/needs-you/decisions').get_json()['decisions'] == []


def test_the_page_escapes_titles_and_asks_twice_for_restore_and_undo(app):
    open_item(app, title="<script>alert(1)</script>' onmouseover='x", actions=('retry', 'restore', 'undo_swap'))
    html = app.get('/needs-you').get_data(as_text=True)
    assert '<script>alert(1)</script>' not in html and '&lt;script&gt;' in html and "' onmouseover" not in html
    assert html.count('data-c=1') == 2 and "data-a='retry'>" in html and 'Tap again to confirm' in html


def test_the_post_refuses_a_form_and_an_unauthenticated_call(env, app):  # noqa: F811
    open_item(app)
    c = client()  # a peer that is not loopback
    assert c.get('/needs-you').status_code == 403
    assert c.post('/needs-you/decide', json={'key': 'promote:a1', 'action': 'leave'}).status_code == 403
    form = c.post('/needs-you/decide', data={'key': 'promote:a1', 'action': 'leave'}, headers=BEARER)
    assert form.status_code == 415 and state(app)['promote:a1']['state'] == 'open'
    # even from loopback (where a GET report needs no credential) a decision needs JSON and a credential
    lo = aw.app.test_client()
    assert lo.post('/needs-you/decide', json={'key': 'promote:a1', 'action': 'leave'}).status_code == 403
    assert app.get('/needs-you', headers=BEARER).status_code == 200
    r = app.post('/needs-you/decide', json={'key': 'promote:a1', 'action': 'leave'}, headers=BEARER)
    assert r.status_code == 200, (r.get_data(as_text=True), state(app)['promote:a1']['state'])
