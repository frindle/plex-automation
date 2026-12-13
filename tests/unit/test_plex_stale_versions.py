"""Leftover Plex versions (2026-12-12: Plex picked a deleted, bigger version as the best one and refused the real
part, so the client buffered): a version is removed only when Plex and this container both see all its files gone,
the share is there, another version is fully present and nobody is on it; Plex's allowMediaDeletion is on only
around the removals and always put back."""
import os

import pytest

aw = __import__('arr-webhook')


@pytest.fixture
def plex(monkeypatch, tmp_path):
    st = {'pref': False, 'items': {}, 'calls': [], 'playing': set(), 'fail_delete': False, 'scan': []}

    def get(path, params=None, timeout=30):
        if path == '/:/prefs':
            return {'MediaContainer': {'Setting': [{'id': 'allowMediaDeletion', 'value': st['pref']}]}}
        rk = path.rsplit('/', 1)[-1]
        assert (params or {}).get('checkFiles') == 1
        media = [{'id': mid, 'Part': [{'file': f, 'exists': e} for f, e in parts]}
                 for mid, parts in st['items'].get(rk, [])]
        return {'MediaContainer': {'Metadata': [{'Media': media}]}}

    def send(method, path, params=None, timeout=30):
        st['calls'].append((method, path, dict(params or {}), st['pref']))
        if method == 'PUT' and path == '/:/prefs':
            st['pref'] = bool(params['allowMediaDeletion'])
        elif method == 'DELETE':
            if st['fail_delete']:
                raise RuntimeError('HTTPError: 500')
            if not st['pref']:
                raise RuntimeError('HTTPError: 403')
            rk, mid = path.split('/')[3], path.split('/')[5]
            st['items'][rk] = [(m, p) for m, p in st['items'][rk] if str(m) != mid]

    monkeypatch.setattr(aw, 'PLEX_TOKEN', 'tok')
    monkeypatch.setattr(aw, 'PLEX_STALE_REMOVE', True)
    monkeypatch.setattr(aw, 'PLEX_MEDIA_DELETION_MARK', str(tmp_path / 'deletion_on'))
    monkeypatch.setattr(aw, '_translate_plex_path', lambda p: str(tmp_path / 'lib' / p.lstrip('/')))
    monkeypatch.setattr(aw, '_plex_get', get)
    monkeypatch.setattr(aw, '_plex_send', send)
    monkeypatch.setattr(aw, 'stream_guard', lambda fail_closed=True: lambda p: p in st['playing'])
    monkeypatch.setattr(aw, 'record_activity', lambda *a, **k: None)
    monkeypatch.setattr(aw, 'plex_dupe_scan', lambda: (aw.jsonify({'ok': True, 'multi_version': st['scan']}), 200))
    st['root'] = tmp_path / 'lib'
    return st


KEEP = '/media/tv/Show/Season 01/Show - S01E03 - WEBRip-1080p x265.mkv'
GONE = '/media/tv/Show/Season 01/Show - S01E03 - WEBDL-1080p.mkv'


def _real(st, plex_path):
    p = st['root'] / plex_path.lstrip('/')
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b'x')
    return p


def _item(st, rk='7', keep_exists=True, gone_exists=False):
    st['items'][rk] = [(1, [(GONE, gone_exists)]), (2, [(KEEP, keep_exists)])]


def deletes(st):
    return [(c[1], c[3]) for c in st['calls'] if c[0] == 'DELETE']


def puts(st):
    return [c[2]['allowMediaDeletion'] for c in st['calls'] if c[0] == 'PUT']


def test_missing_version_is_removed_with_the_pref_on_only_around_it(plex):
    _real(plex, KEEP)
    _item(plex)
    assert aw.plex_remove_stale_versions(['7']) == {'7': 'removed 1'}
    assert deletes(plex) == [('/library/metadata/7/media/1', True)]
    assert puts(plex) == [1, 0] and plex['pref'] is False
    assert not os.path.exists(aw.PLEX_MEDIA_DELETION_MARK)
    assert plex['items']['7'] == [(2, [(KEEP, True)])]


def test_plex_exists_flag_as_string(plex):
    _real(plex, KEEP)
    plex['items']['7'] = [(1, [(GONE, '0')]), (2, [(KEEP, '1')])]
    assert aw.plex_remove_stale_versions(['7']) == {'7': 'removed 1'}


def test_an_offloaded_link_is_never_removed_even_when_tierfs_is_down(plex):
    _real(plex, KEEP)
    link = plex['root'] / GONE.lstrip('/')
    os.symlink(str(plex['root'] / 'tierfs' / 'nowhere.mkv'), link)   # dangling: Plex sees it missing
    _item(plex)
    out = aw.plex_remove_stale_versions(['7'])
    assert out['7'].startswith('skipped') and plex['calls'] == []


def test_nothing_is_removed_without_a_present_version(plex):
    (plex['root'] / 'media/tv/Show/Season 01').mkdir(parents=True)
    _item(plex, keep_exists=False)
    assert aw.plex_remove_stale_versions(['7'])['7'].startswith('skipped') and plex['calls'] == []


def test_kept_copy_missing_here_though_plex_sees_it(plex):
    (plex['root'] / 'media/tv/Show/Season 01').mkdir(parents=True)
    _item(plex)              # Plex says the kept copy exists, this container does not see it
    assert aw.plex_remove_stale_versions(['7'])['7'].startswith('skipped') and plex['calls'] == []


def test_a_missing_share_is_not_a_gone_file(plex):
    other = '/elsewhere/Show/Season 01/x.mkv'
    _real(plex, KEEP)
    plex['items']['7'] = [(1, [(other, False)]), (2, [(KEEP, True)])]
    assert aw.plex_remove_stale_versions(['7'])['7'].startswith('skipped') and plex['calls'] == []


def test_plex_still_sees_the_file(plex):
    _real(plex, KEEP)
    _item(plex, gone_exists=True)
    assert aw.plex_remove_stale_versions(['7'])['7'].startswith('skipped') and plex['calls'] == []


def test_a_version_someone_is_on_is_left_and_the_pref_put_back(plex):
    _real(plex, KEEP)
    _item(plex)
    plex['playing'].add(GONE)
    out = aw.plex_remove_stale_versions(['7'])
    assert out['7'].startswith('removed 0') and 'skipped' in out['7']
    assert deletes(plex) == [] and plex['pref'] is False


def test_pref_already_on_is_left_on(plex):
    _real(plex, KEEP)
    _item(plex)
    plex['pref'] = True
    assert aw.plex_remove_stale_versions(['7']) == {'7': 'removed 1'}
    assert puts(plex) == [] and plex['pref'] is True


def test_a_failed_removal_still_puts_the_pref_back(plex):
    _real(plex, KEEP)
    _item(plex)
    plex['fail_delete'] = True
    out = aw.plex_remove_stale_versions(['7'])
    assert 'failed' in out['7'] and plex['pref'] is False
    assert not os.path.exists(aw.PLEX_MEDIA_DELETION_MARK)


def test_pref_left_on_by_a_dead_run_is_turned_off_first(plex):
    with open(aw.PLEX_MEDIA_DELETION_MARK, 'w') as f:
        f.write('x')
    plex['pref'] = True
    assert aw.plex_remove_stale_versions([]) == {}
    assert puts(plex) == [0] and plex['pref'] is False
    assert not os.path.exists(aw.PLEX_MEDIA_DELETION_MARK)


def test_switch_off_does_nothing(plex, monkeypatch):
    monkeypatch.setattr(aw, 'PLEX_STALE_REMOVE', False)
    _real(plex, KEEP)
    _item(plex)
    assert aw.plex_remove_stale_versions(['7']) == {} and plex['calls'] == []
    assert aw.plex_stale_sweep() == {}


def test_sweep_picks_only_items_with_a_gone_and_a_present_copy(plex):
    _real(plex, KEEP)
    other_a, other_b = '/media/movies/M/M.2160p.mkv', '/media/movies/M/M.1080p.mkv'
    _real(plex, other_a), _real(plex, other_b)
    _item(plex)
    plex['items']['9'] = [(3, [(other_a, True)]), (4, [(other_b, True)])]
    plex['scan'] = [{'plex_key': '7', 'media': [{'file': GONE}, {'file': KEEP}]},
                    {'plex_key': '9', 'media': [{'file': other_a}, {'file': other_b}]}]
    assert aw.plex_stale_sweep() == {'7': 'removed 1'}
    assert deletes(plex) == [('/library/metadata/7/media/1', True)]


def test_upgrade_imports_share_one_delayed_sweep(monkeypatch):
    made = []

    class Timer:
        def __init__(self, delay, fn):
            self.delay, self.fn, self.cancelled, self.daemon = delay, fn, False, False
            made.append(self)

        def start(self):
            pass

        def cancel(self):
            self.cancelled = True

    monkeypatch.setattr(aw, 'PLEX_STALE_REMOVE', True)
    monkeypatch.setattr(aw, '_plex_stale_timer', None)
    monkeypatch.setattr(aw.threading, 'Timer', Timer)
    aw.schedule_plex_stale_sweep()
    aw.schedule_plex_stale_sweep()
    assert [t.cancelled for t in made] == [True, False]
    assert made[-1].delay == aw.PLEX_STALE_DELAY_S and made[-1].fn is aw._plex_stale_sweep_safe
