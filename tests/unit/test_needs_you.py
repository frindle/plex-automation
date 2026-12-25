"""The needs-you page: an item opens only from an alert that carries needs_you, pushes once (grouped within
30 minutes), closes by itself, and a decision must match an open item and its own action."""
import os
import tempfile
import time

import pytest

_TMP = tempfile.mkdtemp()
os.environ['ACTIVITY_LOG'] = os.path.join(_TMP, 'activity.jsonl')
os.environ['REMOVAL_LOG'] = os.path.join(_TMP, 'removal-audit.jsonl')
aw = __import__('arr-webhook')
import needs_you as ny  # noqa: E402
from test_app_auth import ADMIN, client, env, make_jwt  # noqa: E402,F401

BEARER = {'Authorization': 'Bearer token-aaaa'}


@pytest.fixture
def app(env, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setenv('APP_AUTH_MODE', 'log')  # as in production
    monkeypatch.setattr(aw, 'ACTIVITY_LOG', str(tmp_path / 'a.jsonl'))
    monkeypatch.setattr(aw, 'NEEDS_YOU_STATE', str(tmp_path / 'ny.json'))
    monkeypatch.setenv('NEEDS_YOU_URL', 'https://page.example.test/needs-you')
    pushes = []
    monkeypatch.setattr(aw, 'push_person', lambda title, msg, url=None: pushes.append((title, msg, url)) or True)
    c = aw.app.test_client()
    c.environ_base['HTTP_CF_ACCESS_JWT_ASSERTION'] = make_jwt(ADMIN)
    c.pushes = pushes
    c.tick = lambda later=0: ny.tick(aw.NEEDS_YOU_STATE, time.time() + later, aw.push_person, os.environ.get('NEEDS_YOU_URL', ''))
    return c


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
    app.tick()
    open_item(app)  # the same item again: counted, not pushed again
    app.tick(3000)
    assert len(app.pushes) == 1
    title, msg, url = app.pushes[0]
    assert msg == 'Needs you: a file will not come back to the library disk.' and url == 'https://page.example.test/needs-you'
    assert 'Title' not in msg and 'a1' not in msg
    it = state(app)['promote:a1']
    assert it['count'] == 2 and it['state'] == 'open' and it['actions'] == ['retry', 'restore', 'leave']


def test_no_link_when_the_url_is_unset(app, monkeypatch):
    monkeypatch.delenv('NEEDS_YOU_URL')
    open_item(app)
    app.tick()
    assert app.pushes[0][2] is None


def test_items_inside_30_minutes_go_out_as_one_push_with_the_number(app):
    open_item(app, 'promote:a')
    app.tick()
    open_item(app, 'swap:b', 'swap_stuck', actions=('undo_swap',))
    open_item(app, 'mount', 'tierfs_mount_dead', actions=())
    open_item(app, 'history', 'history_shrunk', actions=())
    app.post('/tiering/alert', json={'kind': 'needs_you_closed', 'id': '-', 'needs_you': {'key': 'history', 'close': True}})
    app.tick(1790)
    assert len(app.pushes) == 1
    app.tick(1810)  # one that was solved meanwhile is not told
    assert app.pushes[1][1] == '2 things need you: a file swap is stuck; the file mount is down.'
    app.tick(9000)
    assert len(app.pushes) == 2


def test_a_push_the_service_did_not_take_is_tried_again_after_the_gap(app, monkeypatch):
    open_item(app)
    monkeypatch.setattr(aw, 'push_person', lambda *a: False)
    app.tick()
    monkeypatch.setattr(aw, 'push_person', lambda title, msg, url=None: app.pushes.append(msg) or True)
    app.tick(60)
    assert app.pushes == []
    app.tick(1810)
    app.tick(9000)
    assert len(app.pushes) == 1


def test_a_runner_that_goes_quiet_opens_an_item_and_its_next_poll_closes_it(app, monkeypatch):
    app.tick(9000)
    assert state(app) == {}  # a runner that never polled (tiering not in use) is not missed
    app.get('/tiering/needs-you/decisions')
    app.tick(3500)
    assert state(app) == {}
    app.tick(3700)
    app.tick(3800)
    it = state(app)['runner_silent']
    assert it['state'] == 'open' and it['count'] == 1 and it['actions'] == ['leave']
    assert [m for _, m, _ in app.pushes] == ['Needs you: the automation has stopped.']
    app.get('/tiering/needs-you/decisions')
    assert state(app)['runner_silent']['state'] == 'done'
    monkeypatch.setattr(ny, 'START', time.time() + 9000)  # this app was down itself: the hour starts anew
    app.tick(9100)
    assert state(app)['runner_silent']['state'] == 'done'


def test_leave_it_stays_quiet_until_the_thing_was_solved_once(app):
    open_item(app)
    app.post('/needs-you/decide', json={'key': 'promote:a1', 'action': 'leave'})
    open_item(app)
    assert state(app)['promote:a1']['state'] == 'done'
    assert app.get('/tiering/needs-you/decisions').get_json()['open'] == ['promote:a1']  # the runner still closes it
    app.post('/tiering/alert', json={'kind': 'needs_you_closed', 'id': '-', 'needs_you': {'key': 'promote:a1', 'close': True}})
    assert app.get('/tiering/needs-you/decisions').get_json()['open'] == []
    open_item(app)
    assert state(app)['promote:a1']['state'] == 'open'


def test_a_lost_state_file_never_hands_out_a_number_again(app):
    seqs = []
    for _ in range(2):
        open_item(app)
        app.post('/needs-you/decide', json={'key': 'promote:a1', 'action': 'retry'})
        seqs.append(app.get('/tiering/needs-you/decisions').get_json()['decisions'][0]['seq'])
        os.unlink(aw.NEEDS_YOU_STATE)
        time.sleep(1.1)
    assert seqs[1] > seqs[0] > 1e9


def test_a_close_message_ends_the_item_without_a_push_or_digest_line(app):
    open_item(app)
    app.post('/tiering/alert', json={'kind': 'needs_you_closed', 'id': '-', 'needs_you': {'key': 'promote:a1', 'close': True}})
    app.tick()
    assert state(app)['promote:a1']['state'] == 'done' and app.pushes == []
    assert 'needs_you_closed' not in open(aw.ACTIVITY_LOG).read()
    open_item(app)  # it fails again later: a new item
    assert state(app)['promote:a1']['state'] == 'open' and state(app)['promote:a1']['count'] == 1


def test_a_decision_is_handed_out_once_and_its_result_closes_it(app):
    open_item(app)
    assert app.post('/needs-you/decide', json={'key': 'promote:a1', 'action': 'retry'}).status_code == 200
    got = app.get('/tiering/needs-you/decisions').get_json()
    (d,), seq = got['decisions'], got['decisions'][0]['seq']
    assert d == {'key': 'promote:a1', 'action': 'retry', 'seq': seq} and got['open'] == ['promote:a1']
    assert app.post('/needs-you/decide', json={'key': 'promote:a1', 'action': 'retry'}).status_code == 409  # already decided
    assert app.post('/tiering/needs-you/result', json={'key': 'promote:a1', 'seq': 99, 'ok': True, 'text': 'x'}).status_code == 409
    assert app.post('/tiering/needs-you/result', json={'key': 'promote:a1', 'seq': seq, 'ok': True, 'text': 'Done it.'}).status_code == 200
    assert state(app)['promote:a1']['state'] == 'done' and app.get('/tiering/needs-you/decisions').get_json()['decisions'] == []
    assert app.post('/tiering/needs-you/result', json={'key': 'promote:a1', 'seq': seq, 'ok': False, 'text': 'x'}).status_code == 409


def test_a_failed_decision_is_the_one_second_push_and_can_be_tried_again(app):
    open_item(app)
    app.tick()
    app.post('/needs-you/decide', json={'key': 'promote:a1', 'action': 'restore'})
    seq = app.get('/tiering/needs-you/decisions').get_json()['decisions'][0]['seq']
    app.post('/tiering/needs-you/result', json={'key': 'promote:a1', 'seq': seq, 'ok': False, 'text': 'busy'})
    app.tick(1810)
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
    res = app.get('/needs-you')
    html = res.get_data(as_text=True)
    assert res.headers['X-Frame-Options'] == 'DENY'  # no other site can lay it under its own buttons
    assert '<script>alert(1)</script>' not in html and '&lt;script&gt;' in html and "' onmouseover" not in html
    assert html.count('data-c=1') == 2 and "data-a='retry'>" in html and 'Tap again to confirm' in html


def test_only_a_verified_login_opens_the_page_or_decides(app, monkeypatch):
    open_item(app)
    tap = {'key': 'promote:a1', 'action': 'leave'}
    for mode in ('log', 'enforce'):  # `log` lets every request through the app's own gate
        monkeypatch.setenv('APP_AUTH_MODE', mode)
        for c in (client(), aw.app.test_client()):  # from outside, and from loopback
            for headers in ({}, BEARER, {'Cf-Access-Jwt-Assertion': make_jwt(exp=1)},  # nobody, a machine, an old login
                            {'Cf-Access-Authenticated-User-Email': ADMIN}):
                assert c.get('/needs-you', headers=headers).status_code == 403
                assert c.post('/needs-you/decide', json=tap, headers=headers).status_code == 403
        form = app.post('/needs-you/decide', data=tap)
        assert form.status_code == 415 and state(app)['promote:a1']['state'] == 'open'
        assert client().get('/needs-you', headers={'Cf-Access-Jwt-Assertion': make_jwt()}).status_code == 200  # not ADMIN_EMAIL
    assert app.post('/needs-you/decide', json=tap).status_code == 200


def test_a_notice_that_needs_nobody_never_reaches_a_phone(monkeypatch):
    monkeypatch.setattr(aw, 'PUSHOVER_TOKEN', 't')
    monkeypatch.setattr(aw, 'PUSHOVER_USER', 'u')
    sent = []
    monkeypatch.setattr(aw.requests, 'post', lambda *a, **k: sent.append(k['data']['title']) or type('R', (), {'ok': True})())
    assert aw.send_pushover('Tracker failing', 'some title') is False and sent == []
    assert aw.push_person('Plex needs you', 'a file swap is stuck') is True and sent == ['Plex needs you']
