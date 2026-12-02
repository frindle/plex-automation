"""Queue layer (the ollama queue's prompt-jobs API): off unless its URL and token are both set; asked first; only a
decisive, confident answer from an approved model settles; everything else passes on and the rest of the chain runs
as it does without the layer."""
import json

import pytest

import llm_advisor as la
import llm_decide
from test_llm_chain import ENV, GOOD, Clock, FakeClaude, FakeHttp, Resp, chat, run

TOKEN = 'prompt-token-fake-0123456789abcdef'
JID = 'abc123abc123'
OK_MODEL = 'org/Model-A-35B'
QENV = dict(ENV, UNRAID_OLLAMA_URL='http://unraid.invalid:11434', LLM_QUEUE_URL='http://queue.invalid:8080/',
            LLM_QUEUE_TOKEN=TOKEN, LLM_QUEUE_APPROVED_IMPORT_IDENTITY='model-a-35b, model-b')
ID = {'service': 'Sonarr', 'queue_title': 'Some.Show.S01E01.1080p.WEB-GRP', 'matched_title': 'Some Show', 'seeders': 5}
BACK_TESTED = {'import_identity', 'dupe_confirm', 'upgrade_gate'}
SPIN = {'service': 'Sonarr', 'queue_title': 'NCIS.Origins.S03E05.1080p.WEB.H264-CAKES', 'matched_title': 'NCIS'}


class QHttp(FakeHttp):
    def delete(self, url, **kw):
        return self._go('DELETE', url, **kw)


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch):
    monkeypatch.setattr(la.time, 'sleep', lambda s: None)
    la._QUEUE_HEALTH.clear()


_UNSET = object()


def job(status='done', action='match', conf=0.9, model=OK_MODEL, lane='darkbloom', error=None, result=_UNSET):
    if result is _UNSET:
        result = json.loads(GOOD % (action, conf)) if status == 'done' else None
    return Resp(200, {'id': JID, 'status': status, 'lane': lane, 'model': model, 'result': result, 'error': error})


def ollama(action, conf=0.9):
    return Resp(200, {'message': {'content': GOOD % (action, conf)}, 'prompt_eval_count': 50, 'eval_count': 9})


def seq(*items):
    """A route that answers with each item in turn, then repeats the last one."""
    left = list(items)

    def handler():
        return left.pop(0) if len(left) > 1 else left[0]
    return handler


def world(poll, submit=None, unraid=None, local=None):
    return QHttp({
        'queue.invalid:8080/api/prompt-jobs/' + JID: poll,
        'queue.invalid:8080/api/prompt-jobs': submit if submit is not None else Resp(202, {'id': JID, 'status': 'pending'}),
        'unraid.invalid:11434/api/ps': Resp(200, {'models': []}),
        'unraid.invalid:11434/api/chat': unraid if unraid is not None else ollama('match', 0.95),
        'local.invalid': local if local is not None else ConnectionError('down'),
        'api.darkbloom.dev': chat('match'),
    })


def fresh(tmp_path, name):
    d = tmp_path / name
    d.mkdir()
    return d


def go(tmp_path, http, env=QENV, facts=ID, claude=None, kind='import_identity', rules='match', **kw):
    return run(tmp_path, Clock(), http, env=env, claude=claude, kind=kind, rules=rules, facts=facts, **kw)


def methods(http, frag='/api/prompt-jobs'):
    return [m for m, u, _ in http.calls if frag in u]


# ── off by default ───────────────────────────────────────────────────────────

@pytest.mark.parametrize('change', [{'LLM_QUEUE_URL': None}, {'LLM_QUEUE_TOKEN': None}, {'LLM_QUEUE_URL': ' '},
                                    {'LLM_QUEUE_TOKEN': ''}, {'LLM_QUEUE_APPROVED_IMPORT_IDENTITY': 'none'},
                                    {'LLM_QUEUE_KINDS': 'upgrade_gate, dupe_confirm'},
                                    {'LLM_QUEUE_URL': None, 'LLM_QUEUE_TOKEN': None}])
def test_off_unless_url_token_and_an_approved_model_are_all_set(tmp_path, change):
    env = {k: v for k, v in dict(QENV, **change).items() if v is not None}
    http = world(job())
    out, info, rows = go(tmp_path, http, env=env)
    assert out == 'match' and info['layer'] == 'unraid'
    assert methods(http) == [] and 'queue' not in rows[-1]
    assert 'queue' not in la.build_layers('import_identity', env, http=http)
    assert 'queue' not in la.layer_status(env)['kinds']['import_identity']


def test_only_back_tested_kinds_have_a_default_approved_model():
    env = {k: v for k, v in QENV.items() if not k.startswith('LLM_QUEUE_APPROVED_')}
    assert set(la.QUEUE_APPROVED) <= BACK_TESTED
    assert la.QUEUE_APPROVED == {'import_identity': ('qwen3:8b', 'qwen3:14b'), 'dupe_confirm': ('qwen3:8b', 'qwen3:14b')}
    assert 'upgrade_gate' not in la.QUEUE_APPROVED     # back-tested, failed its control rows
    for kind in llm_decide.KINDS:
        assert la.queue_on(kind, env) is (kind in la.QUEUE_APPROVED)
        var = 'LLM_QUEUE_APPROVED_' + kind.upper()
        assert la.queue_on(kind, dict(env, **{var: ''})) is (kind in la.QUEUE_APPROVED)   # compose passes '' when unset
        assert la.queue_on(kind, dict(env, **{var: ' None '})) is False
        assert la.queue_on(kind, dict(env, **{var: 'm'})) is True
        assert la.queue_on(kind, dict(env, **{var: 'm', 'LLM_QUEUE_KINDS': kind + ',x'})) is True
        assert la.queue_on(kind, dict(env, **{var: 'm', 'LLM_QUEUE_KINDS': 'x'})) is False
        assert la.queue_approved(kind, {var: ' a , b,, '}) == ('a', 'b')


def test_other_kinds_are_not_sent_to_the_queue(tmp_path):
    http = world(job(action='same'))
    env = dict(QENV, LLM_QUEUE_APPROVED_DUPE_CONFIRM='none')
    go(tmp_path, http, env=env, kind='dupe_confirm', rules='same', facts={'a': 'x', 'b': 'y'})
    assert methods(http) == []


# ── a kept answer ────────────────────────────────────────────────────────────

def test_confident_answer_from_an_approved_model_settles_with_the_documented_request(tmp_path):
    http = world(seq(job('pending', model=None), job('running'), job()))
    out, info, rows = go(tmp_path, http)
    assert out == 'match' and info['layer'] == 'queue' and info['pending'] is False
    assert http.n('unraid.invalid') == 0 and http.n('local.invalid') == 0
    assert methods(http) == ['POST', 'GET', 'GET', 'GET']
    (_, url, kw), = [c for c in http.calls if c[0] == 'POST']
    assert url == 'http://queue.invalid:8080/api/prompt-jobs'
    assert kw['headers'] == {'Authorization': 'Bearer ' + TOKEN}
    body = kw['json']
    assert set(body) == {'app', 'ref', 'system', 'text', 'json', 'max_tokens', 'lanes'}
    assert body['lanes'] == ['unraid']     # the lane that serves the approved Ollama models
    assert body['app'] == 'plex' and body['json'] is True and body['max_tokens'] == la.QUEUE_MAX_TOKENS
    assert body['text'] == llm_decide.build_prompt('import_identity', ID)
    assert body['ref'].startswith('import_identity:') and len(body['ref']) <= 64
    assert len(body['text'].encode()) <= 16 * 1024 and len(body['system'].encode()) <= 4 * 1024
    last = rows[-1]
    assert last['layer'] == 'queue' and last['model'] == OK_MODEL and last['llm_action'] == 'match'
    assert last['queue'] == {'model': OK_MODEL, 'latency_ms': last['queue']['latency_ms'], 'pass': None}
    assert 'unraid' not in last
    assert not (tmp_path / 'llm_pending.json').exists() or json.loads((tmp_path / 'llm_pending.json').read_text()) == {}


# ── the lane pin ─────────────────────────────────────────────────────────────

def _posts(http):
    return [c[2]['json'] for c in http.calls if c[0] == 'POST' and c[1].endswith('/api/prompt-jobs')]


@pytest.mark.parametrize('value,lanes', [(None, ['unraid']), ('', ['unraid']), ('  ', ['unraid']),
                                         (' Unraid , lane-b,,unraid ', ['unraid', 'lane-b']), ('lane-b', ['lane-b']),
                                         ('any', None), (' ANY ', None)])
def test_jobs_name_the_lanes_they_may_run_on(tmp_path, value, lanes):
    env = QENV if value is None else dict(QENV, LLM_QUEUE_LANES=value)
    assert la.queue_lanes(env) == tuple(lanes or ())
    http = world(job())
    out, info, _ = go(tmp_path, http, env=env)
    assert out == 'match' and info['layer'] == 'queue'
    body, = _posts(http)
    assert body.get('lanes') == lanes and ('lanes' in body) is (lanes is not None)
    assert la.layer_status(env)['queue_lanes'] == (lanes or [])


def test_a_queue_that_refuses_the_pin_is_asked_once_without_it_and_the_pin_stays_off(tmp_path):
    http = world(job(), submit=seq(Resp(400, {'error': 'E_BODY', 'detail': 'lanes: not offered here'}),
                                   Resp(202, {'id': JID, 'status': 'pending'})))
    out, info, rows = go(fresh(tmp_path, 'a'), http)
    assert out == 'match' and info['layer'] == 'queue' and rows[-1]['queue']['pass'] is None
    first, second = _posts(http)
    assert first['lanes'] == ['unraid'] and 'lanes' not in second
    assert {k: v for k, v in first.items() if k != 'lanes'} == second
    go(fresh(tmp_path, 'b'), http, facts=dict(ID, seeders=6))
    assert len(_posts(http)) == 3 and 'lanes' not in _posts(http)[-1]


def test_an_unpinned_answer_from_another_lanes_model_is_still_not_kept(tmp_path):
    http = world(job(model='some/Other-Model'), submit=seq(Resp(400, {'error': 'E_BODY'}),
                                                           Resp(202, {'id': JID, 'status': 'pending'})))
    out, info, rows = go(tmp_path, http)
    assert info['layer'] == 'unraid' and rows[-1]['queue']['pass'] == 'model-not-approved'


@pytest.mark.parametrize('env', [QENV, dict(QENV, LLM_QUEUE_LANES='any')])
def test_a_request_the_queue_keeps_refusing_passes_on(tmp_path, env):
    http = world(job(), submit=Resp(400, {'error': 'E_BODY'}))
    out, info, rows = go(tmp_path, http, env=env)
    assert out == 'match' and info['layer'] == 'unraid' and rows[-1]['queue']['pass'] == 'error'
    assert len(_posts(http)) == (1 if 'LLM_QUEUE_LANES' in env else 2) and methods(http).count('GET') == 0
    assert 'no_pin' not in la._queue_health('http://queue.invalid:8080/')     # the pin was not what it refused


# ── the Unraid GPU hold ──────────────────────────────────────────────────────

HOLD = dict(QENV, LLM_UNRAID_HOLD_URL='http://hold.invalid/gpu', LLM_UNRAID_HOLD_TOKEN='hold-token-fake')


def held(hold, **kw):
    http = world(job(), **kw)
    http.routes['hold.invalid/gpu'] = hold
    return http


@pytest.mark.parametrize('answer,cause', [({'hold': True, 'cause': 'plex'}, 'plex'), ({'hold': True}, None)])
def test_no_job_is_sent_while_the_unraid_gpu_is_held(tmp_path, answer, cause):
    http = held(Resp(200, answer))
    _, info, rows = go(tmp_path, http, env=HOLD)
    step = rows[-1]['queue']
    assert step['pass'] == 'hold' and step.get('hold_cause') == cause and step['model'] is None
    assert methods(http) == [] and info['layer'] != 'queue'
    assert rows[-1]['unraid']['pass'] == 'hold' and http.n('/api/chat') == 0     # the same hold stops that layer
    assert 'hold-token-fake' not in json.dumps(rows)


@pytest.mark.parametrize('hold', [Resp(200, {'hold': False}), Resp(503, {'error': 'standby'}), ConnectionError('x'),
                                  Resp(200, None)])
def test_a_hold_that_is_off_or_unreadable_does_not_stop_the_job(tmp_path, hold):
    http = held(hold)
    out, info, _ = go(tmp_path, http, env=HOLD)
    assert out == 'match' and info['layer'] == 'queue' and methods(http) == ['POST', 'GET']


@pytest.mark.parametrize('lanes', ['any', 'unraid, lane-b', 'lane-b'])
def test_jobs_that_may_run_on_another_lane_are_sent_during_the_hold(tmp_path, lanes):
    http = held(Resp(200, {'hold': True, 'cause': 'plex'}))
    out, info, rows = go(tmp_path, http, env=dict(HOLD, LLM_QUEUE_LANES=lanes))
    assert out == 'match' and info['layer'] == 'queue' and rows[-1]['queue']['pass'] is None


def test_a_refused_pin_also_ends_the_hold_check(tmp_path):
    http = held(Resp(200, {'hold': False}), submit=seq(Resp(400, {'error': 'E_BODY'}),
                                                       Resp(202, {'id': JID, 'status': 'pending'})))
    go(fresh(tmp_path, 'a'), http, env=HOLD)
    http.routes['hold.invalid/gpu'] = Resp(200, {'hold': True, 'cause': 'plex'})
    _, _, rows = go(fresh(tmp_path, 'b'), http, env=HOLD)
    assert rows[-1]['queue']['pass'] != 'hold' and len(_posts(http)) == 3     # unpinned: another lane may answer


def test_a_plex_hold_on_the_only_free_layer_is_counted_as_plex_holding_the_gpu():
    row = {'error': 'queue hold', 'queue': {'pass': 'hold', 'hold_cause': 'plex'}}
    assert la._unanswered_cause(row) == 'plex_holding_gpu'
    assert la._unanswered_cause(dict(row, queue={'pass': 'hold', 'hold_cause': 'gpu-exclusive'})) == 'other'
    assert la._unanswered_cause(dict(row, queue={'pass': 'hold'})) == 'other'
    assert la._unanswered_cause({'error': 'queue timeout', 'queue': {'pass': 'timeout'}}) == 'warm_timeout'


def test_same_question_gets_the_same_ref_and_another_question_a_different_one(tmp_path):
    refs = []
    for i, facts in enumerate((ID, ID, dict(ID, seeders=6))):
        d = tmp_path / str(i)
        d.mkdir()
        http = world(job())
        go(d, http, facts=facts)
        refs.append([c for c in http.calls if c[0] == 'POST'][0][2]['json']['ref'])
    assert refs[0] == refs[1] != refs[2]


def test_a_text_result_is_parsed_like_an_object_result(tmp_path):
    http = world(job(result=GOOD % ('mismatch', 0.92)))
    out, info, _ = go(tmp_path, http)
    assert out == 'mismatch' and info['layer'] == 'queue'


def test_token_and_address_stay_out_of_the_log_and_the_status(tmp_path):
    http = world(job())
    _, _, rows = go(tmp_path, http)
    st = la.layer_status(dict(QENV, LLM_DECISIONS='shadow', LLM_MODE_IMPORT_IDENTITY='shadow'))
    for text in (json.dumps(rows), json.dumps(st)):
        assert TOKEN not in text and 'queue.invalid' not in text


# ── pass-ons: the rest of the chain runs as before ───────────────────────────

@pytest.mark.parametrize('answer,why', [
    (dict(model='some-other-model'), 'model-not-approved'),
    (dict(model=None), 'model-not-approved'),
    (dict(action='unsure'), 'unsure'),
    (dict(conf=0.6), 'weak'),
    (dict(result={'action': 'banana', 'confidence': 0.9, 'reason': 'x'}), 'unparseable'),
    (dict(result=None), 'unparseable'),
    (dict(status='failed', error='E_NOT_JSON'), 'unparseable'),
    (dict(status='failed', error='E_EMPTY'), 'unparseable'),
    (dict(status='failed', error='E_LANE'), 'error'),
    (dict(status='failed', error='E_LOST'), 'error'),
])
def test_pass_on_goes_to_unraid(tmp_path, answer, why):
    http = world(job(**answer), unraid=ollama('mismatch', 0.9))
    out, info, rows = go(tmp_path, http)
    assert out == 'mismatch' and info['layer'] == 'unraid'
    assert rows[-1]['queue']['pass'] == why and rows[-1]['unraid']['pass'] is None
    assert methods(http).count('DELETE') == 0


def test_hard_rule_turning_the_answer_into_unsure_passes_on(tmp_path):
    http = world(job(action='match', conf=0.97), unraid=ollama('unsure', 0.9), local=chat('mismatch', 0.9))
    out, info, rows = go(tmp_path, http, facts=SPIN)
    assert out == 'mismatch' and info['layer'] == 'local' and rows[-1]['queue']['pass'] == 'unsure'


def test_no_answer_in_the_wait_cancels_the_job_and_passes_on(tmp_path):
    http = world(job('pending', model=None))
    out, info, rows = go(tmp_path, http, env=dict(QENV, LLM_QUEUE_WAIT_S='10', LLM_QUEUE_POLL_S='2'))
    assert out == 'match' and info['layer'] == 'unraid'
    assert methods(http) == ['POST'] + ['GET'] * 5 + ['DELETE']
    assert rows[-1]['queue']['pass'] == 'timeout' and rows[-1]['queue']['model'] is None


def test_a_running_job_that_cannot_be_cancelled_still_passes_on(tmp_path):
    http = QHttp({'queue.invalid:8080/api/prompt-jobs/' + JID: seq(job('running'), job('running'), Resp(409, {})),
                  'queue.invalid:8080/api/prompt-jobs': Resp(202, {'id': JID}),
                  'unraid.invalid:11434/api/ps': Resp(200, {'models': []}),
                  'unraid.invalid:11434/api/chat': ollama('match', 0.95)})
    out, info, rows = go(tmp_path, http, env=dict(QENV, LLM_QUEUE_WAIT_S='4', LLM_QUEUE_POLL_S='2'))
    assert info['layer'] == 'unraid' and rows[-1]['queue']['pass'] == 'timeout'


def test_default_waits_are_short_inline_and_longer_for_background_kinds():
    assert la.queue_wait('upgrade_gate', {}) == la.QUEUE_INLINE_WAIT_S < la.UNRAID_TIMEOUT
    assert la.queue_wait('import_identity', {}) == la.QUEUE_WAIT_S
    assert la.queue_wait('upgrade_gate', {'LLM_QUEUE_WAIT_S': '7'}) == 7.0
    assert la.queue_wait('upgrade_gate', {'LLM_QUEUE_WAIT_S': 'x'}) == la.QUEUE_INLINE_WAIT_S


@pytest.mark.parametrize('submit', [ConnectionError('down'), Resp(503, {}), Resp(429, {'error': 'E_BUSY'}),
                                    Resp(202, {'status': 'pending'}), Resp(202, {'id': '../x'})])
def test_submit_failure_passes_on_without_polling(tmp_path, submit):
    http = world(job(), submit=submit)
    out, info, rows = go(tmp_path, http)
    assert out == 'match' and info['layer'] == 'unraid'
    assert methods(http) == ['POST'] and rows[-1]['queue']['pass'] == 'error'


def test_one_bad_poll_is_not_an_answer(tmp_path):
    http = world(seq(ConnectionError('blip'), Resp(500, {}), Resp(200, None), job()))
    out, info, _ = go(tmp_path, http)
    assert out == 'match' and info['layer'] == 'queue'


# ── back-off ─────────────────────────────────────────────────────────────────

def test_failure_backs_the_layer_off_then_it_is_asked_again(tmp_path):
    clock = Clock()
    http = world(job('pending', model=None))
    env = dict(QENV, LLM_QUEUE_WAIT_S='4', LLM_QUEUE_POLL_S='2')

    def ask(n):
        d = tmp_path / str(n)
        d.mkdir()
        return run(d, clock, http, env=env, kind='import_identity', rules='match', facts=dict(ID, seeders=n))

    _, _, rows = ask(1)
    assert rows[-1]['queue']['pass'] == 'timeout'
    posts = methods(http).count('POST')
    clock.minutes(5)
    _, info, rows = ask(2)
    assert rows[-1]['queue']['pass'] == 'backoff' and info['layer'] == 'unraid'
    assert methods(http).count('POST') == posts
    clock.minutes(6)
    ask(3)
    assert methods(http).count('POST') == posts + 1


def test_an_answer_clears_the_back_off_and_a_non_json_answer_does_not_start_one(tmp_path):
    clock = Clock()
    http = world(seq(job(status='failed', error='E_NOT_JSON'), job()))
    for n in (1, 2):
        d = tmp_path / str(n)
        d.mkdir()
        _, info, rows = run(d, clock, http, env=QENV, kind='import_identity', rules='match', facts=dict(ID, seeders=n))
    assert info['layer'] == 'queue' and methods(http).count('POST') == 2
    assert la._queue_health('http://queue.invalid:8080/') == {'fails': 0, 'until': 0.0}


# ── the queue as the only local layer ────────────────────────────────────────

ONLY = {'LLM_QUEUE_URL': 'http://queue.invalid:8080', 'LLM_QUEUE_TOKEN': TOKEN,
        'LLM_QUEUE_APPROVED_UPGRADE_GATE': OK_MODEL, 'ANTHROPIC_API_KEY': 'sk-fake', 'DARKBLOOM_CLOUD_API_KEY': 'k'}


def test_queue_alone_can_answer(tmp_path):
    http = world(job(action='allow'))
    out, info, rows = run(tmp_path, Clock(), http, env=ONLY)
    assert out == 'allow' and info['layer'] == 'queue' and 'error' not in rows[-1]


def test_queue_alone_never_opens_claude_or_paid(tmp_path):
    claude = FakeClaude('reject')
    http = world(job(status='failed', error='E_LANE'))
    out, info, rows = run(tmp_path, Clock(), http, env=ONLY, claude=claude)
    assert out == 'allow' and info['pending'] is False and info['layer'] is None
    assert claude.calls == [] and http.n('api.darkbloom.dev') == 0
    assert rows[-1]['error'] == 'queue error' and rows[-1]['queue']['pass'] == 'error'


def test_claude_only_switch_leaves_the_queue_out(tmp_path):
    env = dict(QENV, LLM_CLAUDE_ONLY='1')
    assert 'queue' not in la.build_layers('import_identity', env, claude_client=FakeClaude())
    st = la.layer_status(env)
    assert st['queue_models'] == {} and 'queue' not in st['kinds']['import_identity']


# ── status and stats ─────────────────────────────────────────────────────────

def test_layer_status_lists_the_queue_first_with_its_approved_models():
    st = la.layer_status(dict(QENV, LLM_DECISIONS='enforce'))
    assert st['kinds']['import_identity'][:2] == ['queue', 'unraid']
    assert st['queue_models']['import_identity'] == ['model-a-35b', 'model-b']    # the variable replaces the default
    assert ({k: v for k, v in st['queue_models'].items() if k != 'import_identity'}
            == {k: list(v) for k, v in la.QUEUE_APPROVED.items() if k != 'import_identity'})
    for kind, names in st['kinds'].items():
        assert ('queue' in names) is (kind in st['queue_models'])
    alone = la.layer_status(dict(ONLY, LLM_DECISIONS='enforce'))
    assert alone['kinds']['upgrade_gate'] == ['queue']
    assert st['queue_lanes'] == ['unraid'] and alone['queue_lanes'] == ['unraid']
    assert la.layer_status({'UNRAID_OLLAMA_URL': 'http://unraid.invalid:11434'})['queue_lanes'] is None    # no queue
    assert TOKEN not in json.dumps(st) and 'queue.invalid' not in json.dumps(st)


@pytest.mark.parametrize('why,cause', [('timeout', 'warm_timeout'), ('backoff', 'backoff'), ('error', 'layer_down'),
                                       ('model-not-approved', 'other_model_loaded'), ('unparseable', 'unparseable'),
                                       ('unsure', 'other')])
def test_stats_cause_when_the_queue_is_the_only_layer(why, cause):
    assert la._unanswered_cause({'error': 'queue ' + why, 'queue': {'pass': why}}) == cause


def test_stats_cause_is_unchanged_when_another_layer_follows_the_queue():
    row = {'queue': {'pass': 'timeout'}, 'unraid': {'pass': 'backoff'}, 'error': 'unraid backoff'}
    assert la._unanswered_cause(row) == 'backoff'
