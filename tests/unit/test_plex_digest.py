"""plex_digest: the tiering errors posted to the home queue's daily email digest.
Synthetic entries and a fake opener; no network. Run: python -m pytest tests/unit/test_plex_digest.py"""
import ast
import datetime as dt
import glob
import io
import os
import re
import urllib.error

import plex_digest as pd

# The receiver's check (copied from its source): a line matching this is refused with 400.
PRIVATE_RE = re.compile(r"[@$¢-¥€]|\d{6,}|\b\d+[.,]\d{2}\b|\b(?:usd|eur|gbp|dollars?)\b", re.I)

def PH(kind, n):
    return f'{pd.PHRASES[kind]}: {n}'


ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OFFLOAD = os.path.join(ROOT, 'tiering', 'offload')


def entry(kind, ts='2026-11-20T10:00:00', summary=None, category='tiering-alert'):
    return {'ts': ts, 'category': category, 'summary': summary if summary is not None else f'{kind} id=abc123 (SomeError: x)'}


DAY = '2026-11-20'


def test_counts_most_frequent_first():
    es = [entry('promote_failed')] * 2 + [entry('bad_chunk')] * 3 + [entry('demote_failed')]
    assert pd.lines_for_day(es, DAY) == [PH('bad_chunk', 3), PH('promote_failed', 2), PH('demote_failed', 1)]


def test_ties_sorted_by_name():
    es = [entry('promote_failed'), entry('bad_chunk')]
    assert pd.lines_for_day(es, DAY) == [PH('bad_chunk', 1), PH('promote_failed', 1)]


def test_day_boundaries_are_local_midnight():
    es = [entry('bad_chunk', '2026-11-19T23:59:59'), entry('bad_chunk', '2026-11-20T00:00:00'),
          entry('bad_chunk', '2026-11-20T23:59:59'), entry('bad_chunk', '2026-11-21T00:00:00')]
    assert pd.lines_for_day(es, DAY) == [PH('bad_chunk', 2)]
    assert pd.lines_for_day(es, '2026-11-19') == [PH('bad_chunk', 1)]
    assert pd.lines_for_day(es, '2026-11-22') == []


def test_aware_timestamps_are_converted_to_tz():
    tz = dt.timezone(dt.timedelta(hours=-8))
    es = [entry('bad_chunk', '2026-11-21T03:00:00+00:00')]  # 19:00 on the 20th at -08:00
    assert pd.lines_for_day(es, DAY, tz) == [PH('bad_chunk', 1)]
    assert pd.lines_for_day(es, '2026-11-21', tz) == []


def test_naive_utc_timestamps_count_on_the_hosts_day():
    # arr-webhook stamps naive UTC; the queue's day is the host's (here -08:00)
    tz, utc = dt.timezone(dt.timedelta(hours=-8)), dt.timezone.utc
    es = [entry('bad_chunk', '2026-11-21T03:00:00'), entry('bad_chunk', '2026-11-21T09:00:00')]
    assert pd.lines_for_day(es, DAY, tz, naive_tz=utc) == [PH('bad_chunk', 1)]
    assert pd.lines_for_day(es, '2026-11-21', tz, naive_tz=utc) == [PH('bad_chunk', 1)]


def test_tick_never_names_a_day_after_the_hosts_today(tmp_path):
    # 02:00 UTC on the 21st is 18:00 on the 20th at -08:00: the queue would refuse the 21st
    rec = Recorder()
    tz, utc = dt.timezone(dt.timedelta(hours=-8)), dt.timezone.utc
    es = [entry('bad_chunk', '2026-11-21T01:00:00'), entry('bad_chunk', '2026-11-19T12:00:00')]
    sent = pd.tick(es, dt.datetime(2026, 11, 21, 2, 0, 0), str(tmp_path / 's.json'), env=ENV, post_fn=rec,
                   tz=tz, naive_tz=utc)
    assert sent == ['2026-11-19', '2026-11-20']
    assert rec.calls == [('2026-11-19', [PH('bad_chunk', 1)]), ('2026-11-20', [PH('bad_chunk', 1)])]


def test_day_accepts_a_date():
    assert pd.lines_for_day([entry('bad_chunk')], dt.date(2026, 11, 20)) == [PH('bad_chunk', 1)]


def test_info_kinds_other_categories_and_bad_rows_ignored():
    es = [entry('restore_done'), entry('promote_retrying'), entry('lost_recovered'),
          entry('bad_chunk', category='llm-escalation'), entry('bad_chunk', ts='garbage'),
          {'ts': DAY + 'T10:00:00', 'category': 'tiering-alert'}, 'not a dict', entry('x', summary='')]
    # the entries with an empty or missing summary or no summary has no kind: unclassified; the rest is ignored
    assert pd.lines_for_day(es, DAY) == ['unclassified alert kinds: 2']


def test_only_info_means_no_lines():
    assert pd.lines_for_day([entry(k) for k in sorted(pd.INFO_KINDS)], DAY) == []


def test_unclassified_folded_and_never_named():
    es = [entry('brand_new_kind'), entry('another_new_kind'), entry('promote_failed'),
          entry('x', summary='Some Title (2020) id=1')]
    lines = pd.lines_for_day(es, DAY)
    assert lines == [PH('promote_failed', 1), 'unclassified alert kinds: 3']
    assert not any('new_kind' in ln or 'Title' in ln for ln in lines)


def test_ten_line_cap_folds_the_rest():
    kinds = sorted(pd.ERROR_KINDS)[:14]
    es = []
    for i, k in enumerate(kinds):
        es += [entry(k)] * (len(kinds) - i)  # distinct counts: 14, 13, ... 1
    lines = pd.lines_for_day(es, DAY)
    assert len(lines) == 10
    assert lines[:9] == [PH(k, len(kinds) - i) for i, k in enumerate(kinds[:9])]
    assert lines[9] == f'other error kinds: {sum(range(1, 6))}'


def test_ten_line_cap_with_unclassified_line():
    kinds = sorted(pd.ERROR_KINDS)[:14]
    es = [entry(k) for k in kinds] + [entry('brand_new_kind')]
    lines = pd.lines_for_day(es, DAY)
    assert len(lines) == 10
    assert lines[-1] == 'unclassified alert kinds: 1'
    assert lines[-2] == 'other error kinds: 6'  # 14 kinds, 8 shown, 6 folded
    assert len([ln for ln in lines if not ln.startswith(('other', 'unclass'))]) == 8


def test_exactly_ten_kinds_are_not_folded():
    kinds = sorted(pd.ERROR_KINDS)[:10]
    lines = pd.lines_for_day([entry(k) for k in kinds], DAY)
    assert len(lines) == 10
    assert not any(ln.startswith('other') for ln in lines)


def test_no_line_matches_the_receivers_private_check():
    # every error kind with a big count, every shape of summary, plus the folded and unclassified lines
    es = []
    for k in sorted(pd.ERROR_KINDS):
        es += [entry(k, summary=f'{k} id=1234567890 (Boom: user@example.com $12.99 /srv/x)')] * 3
    es += [entry('weird kind with spaces and 123456 digits', summary='Foo 1.99 USD id=9')] * 120000
    for lines in (pd.lines_for_day(es, DAY), pd.lines_for_day(es[:5], DAY)):
        assert lines
        for ln in lines:
            assert len(ln) <= 200
            assert not PRIVATE_RE.search(ln), ln
    assert pd.lines_for_day(es, DAY)[-1] == 'unclassified alert kinds: 99999'


def test_every_kind_name_passes_the_private_check_as_a_line():
    for k in pd.ERROR_KINDS:
        assert not PRIVATE_RE.search(PH(k, pd.MAX_COUNT)), k


def test_kind_sets_are_disjoint_and_well_formed():
    assert not (pd.ERROR_KINDS & pd.INFO_KINDS)
    for k in pd.ERROR_KINDS | pd.INFO_KINDS:
        assert re.fullmatch(r'[a-z_]+', k), k


# ---- post ----

class FakeResp:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def getcode(self):
        return self.status


def test_post_sends_the_documented_request():
    seen = {}

    def opener(req, timeout=None):
        seen['url'] = req.full_url
        seen['auth'] = req.get_header('Authorization')
        seen['body'] = req.data
        seen['timeout'] = timeout
        seen['method'] = req.get_method()
        return FakeResp(200)

    assert pd.post('http://queue.invalid:1234/', 'tok', DAY, [PH('bad_chunk', 1)], opener=opener) is True
    assert seen['url'] == 'http://queue.invalid:1234/api/digest-lines'
    assert seen['auth'] == 'Bearer tok'
    assert seen['timeout'] == 10
    assert seen['method'] == 'POST'
    import json
    assert json.loads(seen['body']) == {'app': 'plex', 'day': DAY, 'lines': [PH('bad_chunk', 1)], 'needs_you': True}


def test_post_never_raises_and_never_logs_url_or_token(caplog):
    url, token = 'http://secret-host.invalid:9', 'secret-token-value'

    def http_error(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 400, 'line 1 looks private', {}, io.BytesIO(b'x'))

    def timeout(req, timeout=None):
        raise TimeoutError('timed out talking to secret-host.invalid')

    def url_error(req, timeout=None):
        raise urllib.error.URLError('refused by secret-host.invalid')

    def weird(req, timeout=None):
        raise ValueError(token)

    def server_error(req, timeout=None):
        return FakeResp(503)

    with caplog.at_level('DEBUG'):
        for op in (http_error, timeout, url_error, weird, server_error):
            assert pd.post(url, token, DAY, [PH('bad_chunk', 1)], opener=op) is False
        assert pd.post(None, token, DAY, ['x'], opener=server_error) is False  # a bad url never raises either
    text = caplog.text
    assert 'secret-host' not in text and token not in text
    assert 'HTTP 400' in text and 'TimeoutError' in text


# ---- tick (the hourly pass) ----

ENV = {'DIGEST_QUEUE_URL': 'http://queue.invalid', 'DIGEST_QUEUE_TOKEN': 'tok'}
NOW = dt.datetime(2026, 11, 21, 9, 0, 0)


class Recorder:
    def __init__(self, ok=True):
        self.calls = []
        self.ok = ok

    def __call__(self, url, token, day, lines, needs_you):
        self.calls.append((day, list(lines)))
        self.needs_you = needs_you
        return self.ok


def test_nothing_sent_when_env_unset(tmp_path):
    rec = Recorder()
    es = [entry('bad_chunk')]
    for env in ({}, {'DIGEST_QUEUE_URL': 'http://q.invalid'}, {'DIGEST_QUEUE_TOKEN': 'tok'},
                {'DIGEST_QUEUE_URL': ' ', 'DIGEST_QUEUE_TOKEN': 'tok'}):
        assert pd.tick(es, NOW, str(tmp_path / 's.json'), env=env, post_fn=rec) == []
    assert rec.calls == []
    assert not pd.enabled({}) and pd.enabled(ENV)
    assert not (tmp_path / 's.json').exists()


def test_tick_posts_yesterday_and_today_only_when_there_are_lines(tmp_path):
    rec = Recorder()
    es = [entry('bad_chunk', '2026-11-20T10:00:00'), entry('restore_done', '2026-11-21T08:00:00'),
          entry('bad_chunk', '2026-11-19T10:00:00')]
    assert pd.tick(es, NOW, str(tmp_path / 's.json'), env=ENV, post_fn=rec) == ['2026-11-20']
    assert rec.calls == [('2026-11-20', [PH('bad_chunk', 1)])]


def test_tick_resends_only_on_change(tmp_path):
    rec = Recorder()
    st = str(tmp_path / 's.json')
    es = [entry('bad_chunk', '2026-11-21T08:00:00')]
    assert pd.tick(es, NOW, st, env=ENV, post_fn=rec) == ['2026-11-21']
    assert pd.tick(es, NOW, st, env=ENV, post_fn=rec) == []  # same lines: not sent again
    es.append(entry('bad_chunk', '2026-11-21T08:30:00'))
    assert pd.tick(es, NOW, st, env=ENV, post_fn=rec) == ['2026-11-21']
    assert [c[1] for c in rec.calls] == [[PH('bad_chunk', 1)], [PH('bad_chunk', 2)]]


def status(day='2026-11-20', counts='movies=50 episodes=12 gb=1300 failed=0 files=1950 freed_gb=4100 swaps=3 swaps_total=18 new_gb=62',
           lists=' Missing_movies=6/14/205', ts='2026-11-21T00:04:00'):
    return entry('digest_status', ts, f'digest_status id={day} ({counts}{lists})')


STATUS = ['Offloaded: 50 movies and 12 episodes, 1.3 TB yesterday (total 1950 files, 4.1 TB freed)',
          'Missing movies: 6 came back yesterday, 14 of 205 are back',
          'Movie upgrades: 3 yesterday, 18 in all, 62 GB of new copies']


def test_status_alone_is_posted_for_the_day_it_names_and_needs_nobody(tmp_path):
    rec = Recorder()
    assert pd.tick([status()], NOW, str(tmp_path / 's.json'), env=ENV, post_fn=rec) == ['2026-11-20']
    assert rec.calls == [('2026-11-20', STATUS)] and rec.needs_you is False


def test_status_goes_above_the_errors_and_errors_need_a_person(tmp_path):
    rec = Recorder()
    es = [entry('bad_chunk', '2026-11-20T10:00:00'), status()]
    pd.tick(es, NOW, str(tmp_path / 's.json'), env=ENV, post_fn=rec)
    assert rec.calls == [('2026-11-20', STATUS + [PH('bad_chunk', 1)])] and rec.needs_you is True


def test_status_and_many_errors_stay_within_ten_lines(tmp_path):
    rec = Recorder()
    kinds = sorted(pd.ERROR_KINDS)[:14]
    es = [entry(k) for k in kinds] + [entry('brand_new_kind'), status()]
    pd.tick(es, NOW, str(tmp_path / 's.json'), env=ENV, post_fn=rec)
    lines = rec.calls[0][1]
    assert len(lines) == 10 and lines[:3] == STATUS
    assert lines[3:] == [PH(k, 1) for k in kinds[:5]] + ['other error kinds: 9', 'unclassified alert kinds: 1']


def test_newest_status_of_the_day_wins_and_a_first_report_has_no_news():
    es = [status(lists=' Missing_movies=1/1/205'), status(lists=' Missing_movies=/14/205'), status(day='2026-11-19')]
    assert pd.status_lines(es, DAY)[1] == 'Missing movies: 14 of 205 are back'
    assert len(pd.status_lines([status(lists='')], DAY)) == 2


def test_garbage_status_gives_no_line_and_numbers_are_capped():
    good = status()['summary']
    for bad in ('digest_status', 'digest_status id=2026-11-20', good + ' x', good.replace('50', '-1'), good.replace('50', '1e9'),
                good.replace('Missing_movies', 'user@example.com'), good.replace('gb=1300', 'gb=/srv/x'), good[:-1], good[:-30] + ')'):
        assert pd.status_lines([entry('digest_status', summary=bad), {'category': pd.CATEGORY}, None], DAY) == [], bad
    assert pd.status_lines([status(lists=' Dollars_trilogy=1/2/3')], DAY) == [STATUS[0], STATUS[2]]
    big = '=123456789'
    lines = pd.status_lines([status(counts=re.sub(r'=\d+', big, good[good.index('movies'):good.index(' Missing')]),
                                    lists=f' A_list{big}/123456789/123456789' * 2)], DAY)
    assert len(lines) == 4
    for ln in lines + STATUS:
        assert len(ln) <= 200 and not PRIVATE_RE.search(ln), ln


def test_failed_post_is_retried_next_tick(tmp_path):
    st = str(tmp_path / 's.json')
    es = [entry('bad_chunk', '2026-11-21T08:00:00')]
    bad = Recorder(ok=False)
    assert pd.tick(es, NOW, st, env=ENV, post_fn=bad) == []
    good = Recorder()
    assert pd.tick(es, NOW, st, env=ENV, post_fn=good) == ['2026-11-21']


def test_state_keeps_only_recent_days(tmp_path):
    st = str(tmp_path / 's.json')
    pd.save_state(st, {f'2026-11-0{i}': 'x' for i in range(1, 9)})
    pd.tick([], NOW, st, env=ENV, post_fn=Recorder())
    assert sorted(pd.load_state(st)) == [f'2026-11-0{i}' for i in range(5, 9)]


def test_load_state_survives_junk(tmp_path):
    p = tmp_path / 's.json'
    assert pd.load_state(str(p)) == {}
    p.write_text('not json')
    assert pd.load_state(str(p)) == {}
    p.write_text('[1]')
    assert pd.load_state(str(p)) == {}


# ---- every alert kind the tiering code can send is classified ----

# Kinds built at run time in tiering/offload, with every value they can take.
DYNAMIC = {
    "f'{what}_retrying'": ['promote_retrying', 'demote_retrying'],
    "f'{what}_failed'": ['promote_failed', 'demote_failed'],
    "f'{what}_gave_up'": ['promote_gave_up', 'demote_gave_up'],
    "what + '_lock_held'": ['promote_lock_held', 'demote_lock_held'],
    "f'auto_switch_{out}'": ['auto_switch_no_player_control', 'auto_switch_no_restore_path',
                             'auto_switch_mapping_failed', 'auto_switch_unconfirmed'],
}
SENDERS = {'need', '_alert', '_once', 'alert', 'write_alert', 'note_alert', 'deliver'}
KIND_TUPLES = {'ALERT_EVENTS', 'ONCE_KINDS'}


def _str_parts(node):
    return [n for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def sent_kinds():
    """-> (literal kinds, dynamic kind expressions) found in tiering/offload/*.py (not its tests)."""
    literal, dynamic = set(), set()
    files = sorted(glob.glob(os.path.join(OFFLOAD, '*.py')))
    assert files, 'tiering/offload not found'
    for path in files:
        tree = ast.parse(open(path).read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in KIND_TUPLES for t in node.targets):
                literal.update(c.value for c in _str_parts(node.value))
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, 'id', '')
            if name not in SENDERS:
                continue
            # the kind is the first argument, or the second after a db handle / alerts path (never an id like "supervise")
            lead = node.args[:1]
            if lead and isinstance(lead[0], ast.Name) and lead[0].id in ('db', 'alerts', 'path', 'r', 'self'):
                lead = node.args[:2]
            for arg in lead:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    literal.add(arg.value)
                    break
                if isinstance(arg, (ast.JoinedStr, ast.BinOp)) and _str_parts(arg):
                    dynamic.add(ast.unparse(arg))
                    break
    return literal, dynamic


def test_scan_finds_the_known_kinds():
    literal, dynamic = sent_kinds()
    # a scan that silently finds nothing would pass the check below
    assert {'promote_failed', 'restub_unreadable', 'runner_crash_loop', 'mass_loss', 'restore_done',
            'promote_short_remote', 'l_missing', 'weekly_failed'} <= literal
    assert dynamic == set(DYNAMIC), dynamic


def test_every_alert_kind_is_classified():
    literal, dynamic = sent_kinds()
    unknown_dynamic = dynamic - set(DYNAMIC)
    assert not unknown_dynamic, f'new run-time alert kind(s) {sorted(unknown_dynamic)}: add them to DYNAMIC here'
    kinds = literal | {k for d in dynamic for k in DYNAMIC[d]}
    missing = sorted(k for k in kinds if k not in pd.ERROR_KINDS and k not in pd.INFO_KINDS)
    assert not missing, ('alert kind(s) in neither ERROR_KINDS nor INFO_KINDS of plex_digest.py: ' + ', '.join(missing)
                         + '. Decide: ERROR = something failed or a person must act; INFO = done, recovered, by design, retrying.')


def test_no_stale_kind_in_the_sets():
    literal, dynamic = sent_kinds()
    kinds = literal | {k for d in dynamic for k in DYNAMIC[d]}
    stale = sorted(k for k in (pd.ERROR_KINDS | pd.INFO_KINDS) - kinds - {'alert_test'})
    assert not stale, f'in plex_digest.py but no longer sent by the tiering code: {stale}'


def test_every_error_kind_has_a_short_distinct_phrase():
    assert set(pd.PHRASES) == set(pd.ERROR_KINDS)
    assert len(set(pd.PHRASES.values())) == len(pd.PHRASES)
    for k, ph in pd.PHRASES.items():
        assert ph.strip() and len(PH(k, pd.MAX_COUNT)) < 200, k


def test_new_format_line():
    assert pd.lines_for_day([entry('new_format', summary='new_format id=mkv|mpeg2|ac3|none (video codec V_MPEG2)')] * 2,
                            '2026-11-20') == ['new file format the offload cannot handle (ask Claude to build it): 2']


def test_files_waiting_for_an_nzb_an_arr_took_are_counted_and_the_new_errors_are_phrased():
    lines = pd.status_lines([status(
        counts='movies=1 episodes=0 gb=1 failed=0 files=2 freed_gb=3 swaps=0 swaps_total=0 new_gb=0 back_files=0 back_gb=0 nzb_taken=4',
        lists='')], DAY)
    assert lines[-1].endswith('; 4 files wait: Radarr/Sonarr took their NZB from the site')
    assert {'nzb_repeat_stopped', 'nzb_list_problem'} <= pd.ERROR_KINDS
    assert pd.PHRASES['nzb_list_problem'] and pd.PHRASES['nzb_repeat_stopped']


# ---- the scan-data repo's update line ----

def _status(tmp_path, **kw):
    import json
    p = tmp_path / 'status.json'
    p.write_text(json.dumps({'ts': 1_000_000, 'ok_ts': 1_000_000, 'backup': '1970-01-20', 'added': 3, 'total': 15000, 'code': '', 'error': '', **kw}))
    return str(p)


def test_scan_repo_line_only_on_failure_or_seven_quiet_days(tmp_path):
    t = 1_000_000
    assert pd.scan_repo_lines(_status(tmp_path), t + 6 * 86400) == []
    assert pd.scan_repo_lines(_status(tmp_path), t + 7 * 86400) == ['Scan data repo: no update for 7 days']
    assert pd.scan_repo_lines(_status(tmp_path, code='guard'), t + 3600) == ['Scan data repo: last update failed (a safety check refused the update)']
    assert len(pd.scan_repo_lines(_status(tmp_path, code='push'), t + 9 * 86400)) == 2


def test_scan_repo_line_uses_fixed_phrases_and_survives_a_missing_or_broken_file(tmp_path):
    p = _status(tmp_path, code='weird', error='/mnt/secret/path user@example.com')
    ln = pd.scan_repo_lines(p, 1_000_000 + 99 * 86400 * 5)
    assert ln == ['Scan data repo: last update failed (unknown reason)', 'Scan data repo: no update for 99 days', 'Scan data repo: newest Plex backup is 99 days old']
    assert all(not PRIVATE_RE.search(x) and len(x) <= 200 for x in ln + [f'Scan data repo: last update failed ({v})' for v in pd.SCAN_WHY.values()])
    assert pd.scan_repo_lines(str(tmp_path / 'none.json')) == []
    (tmp_path / 'bad.json').write_text('{oops'); assert pd.scan_repo_lines(str(tmp_path / 'bad.json')) == []


def test_tick_posts_the_scan_line_and_needs_a_person_only_for_it(tmp_path):
    rec = Recorder()
    st = _status(tmp_path, code='private')
    now_ts = 1_000_000 + 3600
    assert pd.tick([], NOW, str(tmp_path / 's.json'), env=ENV, post_fn=rec, scan_status=st, now_ts=now_ts) == ['2026-11-21']
    assert rec.calls[0][1] == ['Scan data repo: last update failed (the repo is not confirmed private)'] and rec.needs_you is True
    rec2 = Recorder()
    assert pd.tick([], NOW, str(tmp_path / 's2.json'), env=ENV, post_fn=rec2, scan_status=_status(tmp_path), now_ts=now_ts) == []
    assert pd.tick([], NOW, str(tmp_path / 's3.json'), env=ENV, post_fn=rec2) == []


def test_scan_line_only_in_todays_digest_and_an_old_plex_backup_gets_a_line(tmp_path):
    rec = Recorder()
    es = [entry('bad_chunk', '2026-11-20T10:00:00')]
    pd.tick(es, NOW, str(tmp_path / 's.json'), env=ENV, post_fn=rec, scan_status=_status(tmp_path, code='guard'), now_ts=1_000_000 + 3600)
    assert dict(rec.calls)['2026-11-20'] == [PH('bad_chunk', 1)] and dict(rec.calls)['2026-11-21'][0].startswith('Scan data repo')
    assert pd.scan_repo_lines(_status(tmp_path, backup='1970-01-01'), 1_000_000 + 3600) == ['Scan data repo: newest Plex backup is 11 days old']
    assert pd.scan_repo_lines(_status(tmp_path, backup='garbage'), 1_000_000 + 3600) == []
