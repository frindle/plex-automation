"""Seedbox Radarr stand-down: a movie home has a file for is unmonitored on the seedbox Radarr. Synthetic data."""
import pytest

aw = __import__('arr-webhook')

SB = 'http://sb.invalid'
HOME = 'http://home.invalid'


class _Resp:
    def __init__(self, p, ok=True):
        self._p, self._ok = p, ok

    def json(self):
        return self._p

    def raise_for_status(self):
        if not self._ok:
            raise RuntimeError('HTTP 500')


@pytest.fixture
def world(monkeypatch):
    w = {'sb': [], 'home': [], 'puts': [], 'gets': [], 'acts': [], 'sb_ok': True, 'put_ok': True}

    def get(url, headers=None, params=None, timeout=None):
        w['gets'].append((url, dict(params or {})))
        if url.startswith(SB):
            movies = w['sb']
            if params and 'tmdbId' in params and not w.get('ignore_param'):
                movies = [m for m in movies if m.get('tmdbId') == params['tmdbId']]
            return _Resp(movies, w['sb_ok'])
        return _Resp(w['home'])

    def put(url, headers=None, json=None, timeout=None):
        w['puts'].append((url, json, (headers or {}).get('X-Api-Key')))
        return _Resp({}, w['put_ok'])

    monkeypatch.setattr(aw, 'SB_RADARR_URL', SB)
    monkeypatch.setattr(aw, 'SB_RADARR_API_KEY', 'sbkey')
    monkeypatch.setattr(aw, 'RADARR_URL', HOME)
    monkeypatch.setattr(aw, 'RADARR_API_KEY', 'homekey')
    monkeypatch.setattr(aw, 'requests', type('R', (), {'get': staticmethod(get), 'put': staticmethod(put)})())
    monkeypatch.setattr(aw, 'record_activity', lambda kind, msg, *a, **k: w['acts'].append(kind))
    return w


def mv(id_, tmdb, monitored=True, has_file=False):
    return {'id': id_, 'tmdbId': tmdb, 'monitored': monitored, 'hasFile': has_file}


def test_import_unmonitors_the_seedbox_copy(world):
    world['sb'] = [mv(11, 500), mv(12, 600)]
    assert aw.seedbox_radarr_stand_down({'movie': {'tmdbId': 500}}) == 1
    assert world['puts'] == [(f'{SB}/api/v3/movie/editor', {'movieIds': [11], 'monitored': False}, 'sbkey')]
    assert world['acts'] == ['seedbox-stand-down']


def test_import_filters_by_tmdb_even_if_the_server_ignores_the_parameter(world):
    world['ignore_param'] = True
    world['sb'] = [mv(11, 500), mv(12, 600)]
    aw.seedbox_radarr_stand_down({'movie': {'tmdbId': 600}})
    assert world['puts'][0][1] == {'movieIds': [12], 'monitored': False}


@pytest.mark.parametrize('m', [mv(11, 500, monitored=False), mv(11, 500, has_file=True)])
def test_nothing_changes_when_already_unmonitored_or_it_has_a_file_there(world, m):
    world['sb'] = [m]
    assert aw.seedbox_radarr_stand_down({'movie': {'tmdbId': 500}}) == 0
    assert world['puts'] == [] and world['acts'] == []


def test_not_on_the_seedbox_changes_nothing(world):
    world['sb'] = [mv(12, 600)]
    assert aw.seedbox_radarr_stand_down({'movie': {'tmdbId': 500}}) == 0
    assert world['puts'] == []


@pytest.mark.parametrize('url,key', [('', 'sbkey'), (SB, '')])
def test_off_without_both_settings(world, monkeypatch, url, key):
    monkeypatch.setattr(aw, 'SB_RADARR_URL', url)
    monkeypatch.setattr(aw, 'SB_RADARR_API_KEY', key)
    world['sb'] = [mv(11, 500)]
    world['home'] = [{'tmdbId': 500, 'hasFile': True}]
    assert aw.seedbox_radarr_stand_down({'movie': {'tmdbId': 500}}) == 0
    assert aw.seedbox_radarr_sweep() == 0
    assert world['gets'] == [] and world['puts'] == []


def test_no_tmdb_id_does_nothing(world):
    world['sb'] = [mv(11, 500)]
    assert aw.seedbox_radarr_stand_down({'movie': {}}) == 0
    assert aw.seedbox_radarr_stand_down({}) == 0
    assert world['gets'] == []


def test_import_failure_is_swallowed(world):
    world['sb'] = [mv(11, 500)]
    world['sb_ok'] = False
    assert aw.seedbox_radarr_stand_down({'movie': {'tmdbId': 500}}) == 0
    world['sb_ok'], world['put_ok'] = True, False
    assert aw.seedbox_radarr_stand_down({'movie': {'tmdbId': 500}}) == 0
    assert world['acts'] == []


def test_sweep_unmonitors_only_what_home_has(world):
    world['home'] = [{'tmdbId': 500, 'hasFile': True}, {'tmdbId': 600, 'hasFile': False}, {'tmdbId': 700, 'hasFile': True}]
    world['sb'] = [mv(11, 500), mv(12, 600), mv(13, 700, has_file=True), mv(14, 700), mv(15, 800)]
    assert aw.seedbox_radarr_sweep() == 2
    assert world['puts'] == [(f'{SB}/api/v3/movie/editor', {'movieIds': [11, 14], 'monitored': False}, 'sbkey')]


def test_sweep_changes_nothing_when_home_reads_empty(world):
    world['home'] = []
    world['sb'] = [mv(11, 500)]
    assert aw.seedbox_radarr_sweep() == 0
    assert world['puts'] == []


def test_sweep_raises_on_a_seedbox_read_failure_and_changes_nothing(world):
    world['home'] = [{'tmdbId': 500, 'hasFile': True}]
    world['sb'] = [mv(11, 500)]
    world['sb_ok'] = False
    with pytest.raises(RuntimeError):
        aw.seedbox_radarr_sweep()
    assert world['puts'] == []


def test_download_webhook_starts_the_stand_down(monkeypatch):
    started = []

    class T:
        def __init__(self, target=None, args=(), daemon=None):
            self.target = target

        def start(self):
            started.append(getattr(self.target, '__name__', ''))

    monkeypatch.setattr(aw.threading, 'Thread', T)
    c = aw.app.test_client()
    c.post('/webhook/radarr', json={'eventType': 'Download', 'isUpgrade': False, 'movie': {'tmdbId': 500}})
    assert 'seedbox_radarr_stand_down' in started
    started.clear()
    c.post('/webhook/radarr', json={'eventType': 'Grab', 'movie': {'tmdbId': 500}})
    assert 'seedbox_radarr_stand_down' not in started
