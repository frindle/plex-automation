"""A queue record the arr left unmatched (no movieId/seriesId) is matched through the arr's parser and the
manual-import preview, then handled like any other: not-needed is reported as such, a clean file is imported.
Synthetic data."""

import os
import tempfile

import pytest

os.environ['ACTIVITY_LOG'] = os.path.join(tempfile.mkdtemp(), 'activity.jsonl')
aw = __import__('arr-webhook')

DL = 'C' * 40
NOT_UP = 'Not an upgrade for existing movie file(s)'


class Resp:
    def __init__(self, payload):
        self._p = payload

    def json(self):
        return self._p

    def raise_for_status(self):
        pass


def cand(svc, target, rejections=()):
    c = {'path': '/x/a.mkv', 'quality': {}, 'languages': [], 'releaseGroup': 'G',
         'rejections': [{'reason': r} for r in rejections]}
    if target is not None:
        if svc == 'radarr':
            c['movie'] = {'id': target, 'title': 'Film', 'year': 2020}
        else:
            c['series'] = {'id': target, 'title': 'Show', 'year': 2020}
            c['episodes'] = [{'id': 11}]
    return c


@pytest.fixture
def world(monkeypatch):
    w = {'cands': [], 'parse': None, 'posts': [], 'gets': []}

    def fake_get(url, **kw):
        w['gets'].append(url.rsplit('/', 1)[-1])
        if url.endswith('/manualimport'):
            return Resp(w['cands'])
        if url.endswith('/parse'):
            if isinstance(w['parse'], Exception):
                raise w['parse']
            return Resp(w['parse'] or {})
        if url.endswith('/history'):
            return Resp({'records': []})
        raise AssertionError(url)

    def fake_post(url, **kw):
        w['posts'].append(kw['json'])
        return Resp({})

    for name in ('RADARR_URL', 'SONARR_URL'):
        monkeypatch.setattr(aw, name, 'http://' + name.lower())
    monkeypatch.setattr(aw, 'RADARR_API_KEY', 'k')
    monkeypatch.setattr(aw, 'SONARR_API_KEY', 'k')
    monkeypatch.setattr(aw.requests, 'get', fake_get)
    monkeypatch.setattr(aw.requests, 'post', fake_post)
    monkeypatch.setattr(aw, '_llm_advise', lambda *a, **k: 'match')
    return w


def run(svc, **extra):
    rec = {'downloadId': DL, 'title': 'Film 2020' if svc == 'radarr' else 'Show 2020 S01', **extra}
    fn = aw._try_radarr_manual_import if svc == 'radarr' else aw._try_sonarr_manual_import
    return fn(rec)


def key(svc):
    return 'movie' if svc == 'radarr' else 'series'


def test_unparsed_movie_the_library_has_is_not_needed(world):
    world['parse'] = {'movie': {'id': 4}}
    world['cands'] = [cand('radarr', 4, [NOT_UP])]
    ok, detail = run('radarr')
    assert not ok and detail.startswith(aw.IMPORT_NOT_NEEDED)
    assert world['posts'] == []


@pytest.mark.parametrize('svc', ['radarr', 'sonarr'])
def test_parser_hit_with_a_clean_file_imports_it(world, svc):
    world['parse'] = {key(svc): {'id': 9}}
    world['cands'] = [cand(svc, 9)]
    ok, detail = run(svc)
    assert ok, detail
    files = world['posts'][0]['files']
    assert files[0][f'{key(svc)}Id'] == 9 and world['posts'][0]['importMode'] == 'copy'


@pytest.mark.parametrize('svc', ['radarr', 'sonarr'])
def test_files_agreeing_on_one_target_are_enough_without_a_parser_hit(world, svc):
    world['parse'] = {}
    world['cands'] = [cand(svc, 5), cand(svc, None)]
    ok, detail = run(svc)
    assert ok, detail
    assert world['posts'][0]['files'][0][f'{key(svc)}Id'] == 5


@pytest.mark.parametrize('svc', ['radarr', 'sonarr'])
def test_parser_and_files_disagree_nothing_is_done(world, svc):
    world['parse'] = {key(svc): {'id': 4}}
    world['cands'] = [cand(svc, 5)]
    ok, detail = run(svc)
    assert not ok and detail.startswith(f'no {key(svc)}Id (') and world['posts'] == []


@pytest.mark.parametrize('svc', ['radarr', 'sonarr'])
def test_files_naming_two_targets_without_a_parser_hit_nothing_is_done(world, svc):
    world['parse'] = RuntimeError('down')
    world['cands'] = [cand(svc, 4), cand(svc, 5)]
    ok, detail = run(svc)
    assert not ok and 'no single' in detail and world['posts'] == []


@pytest.mark.parametrize('svc', ['radarr', 'sonarr'])
def test_no_files_and_no_parser_hit_nothing_is_done(world, svc):
    world['parse'] = {}
    world['cands'] = []
    ok, detail = run(svc)
    assert not ok and 'no single' in detail and world['posts'] == []


@pytest.mark.parametrize('svc', ['radarr', 'sonarr'])
def test_a_matched_record_does_not_ask_the_parser(world, svc):
    world['cands'] = [cand(svc, 7)]
    ok, _ = run(svc, **{f'{key(svc)}Id': 7})
    assert ok and 'parse' not in world['gets']


@pytest.mark.parametrize('svc', ['radarr', 'sonarr'])
def test_no_download_id(world, svc):
    fn = aw._try_radarr_manual_import if svc == 'radarr' else aw._try_sonarr_manual_import
    assert fn({'title': 'x'}) == (False, 'no downloadId') and world['gets'] == []


def test_a_preview_that_is_not_a_list_of_files_is_no_target(world):
    world['parse'] = {}
    world['cands'] = {'unexpected': 'shape'}
    ok, detail = run('sonarr')
    assert not ok and 'no single' in detail and world['posts'] == []
