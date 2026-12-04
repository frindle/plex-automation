"""A grab or backfill pick that targets an offloaded item (a symlink into tierfs in the library) is dropped or
skipped, so the item is never downloaded again. The library is a temp dir; the *arrs and clients are faked."""
import logging

import pytest

from test_usenet_upgrade_throttle import FakeArr, NZO, SECRET_KEY, TITLE, Resp, world  # noqa: F401

aw = __import__('arr-webhook')

SERIES = '/data/media/tv/Distinct Show Name'
MOVIE = '/data/media/movies/Distinct Movie Name (2001)'


@pytest.fixture
def lib(monkeypatch, tmp_path):
    monkeypatch.setattr(aw, 'RELINK_DATA_ROOT', str(tmp_path))
    return tmp_path


def link(lib, rel, live=True):
    p = lib / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    target = lib / 'tierfs-target.mkv'
    if live:
        target.write_text('x')
    p.symlink_to(target if live else lib / 'gone' / 'nothing.mkv')
    return p


def ep_grab(season, episode, dl='SABnzbd_nzo_ab12cd'):
    return {'downloadId': dl, 'series': {'path': SERIES},
            'episodes': [{'id': 5, 'seasonNumber': season, 'episodeNumber': episode}],
            'release': {'releaseTitle': TITLE, 'size': 2 * 1024 ** 3}}


DEL = {'removeFromClient': True, 'blocklist': False, 'skipRedownload': True}


def test_offloaded_episode_grab_is_dropped_without_blocklist(world, lib):
    world.upgrade = False
    link(lib, 'media/tv/Distinct Show Name/Season 1/Show - S01E02 - Name.mkv')
    aw.handle_grab(ep_grab(1, 2), 'Sonarr')
    assert world.arr.deletes == [(f'{aw.SONARR_URL}/api/v3/queue/77', DEL)]


def test_missing_episode_in_same_season_is_untouched(world, lib):
    world.upgrade = False
    link(lib, 'media/tv/Distinct Show Name/Season 1/Show - S01E02 - Name.mkv')
    aw.handle_grab(ep_grab(1, 3), 'Sonarr')
    assert world.arr.deletes == [] and world.arr.reads == 0


def test_offloaded_movie_grab_is_dropped(world, lib):
    world.upgrade = False
    link(lib, 'media/movies/Distinct Movie Name (2001)/Movie.mkv')
    aw.handle_grab({'downloadId': 'SABnzbd_nzo_ab12cd', 'movie': {'id': 1, 'folderPath': MOVIE}}, 'Radarr')
    assert world.arr.deletes == [(f'{aw.RADARR_URL}/api/v3/queue/77', DEL)]


def test_real_file_is_not_an_offload(world, lib):
    world.upgrade = False
    d = lib / 'media/movies/Distinct Movie Name (2001)'
    d.mkdir(parents=True)
    (d / 'Movie.mkv').write_text('x')
    aw.handle_grab({'downloadId': 'SABnzbd_nzo_ab12cd', 'movie': {'id': 1, 'folderPath': MOVIE}}, 'Radarr')
    assert world.arr.deletes == []


def test_unreadable_folder_is_not_deleted(world, lib, monkeypatch, caplog):
    world.upgrade = False
    monkeypatch.setattr(aw, 'RELINK_DATA_ROOT', str(lib / 'not-mounted'))
    with caplog.at_level(logging.DEBUG):
        aw.handle_grab(ep_grab(1, 2), 'Sonarr')
    assert world.arr.deletes == []
    assert NZO in caplog.text


def test_queue_record_never_found_deletes_nothing(world, lib):
    world.upgrade = False
    world.arr.never = True
    link(lib, 'media/tv/Distinct Show Name/Season 1/Show - S01E02 - Name.mkv')
    aw.handle_grab(ep_grab(1, 2), 'Sonarr')
    assert world.arr.deletes == []


def test_deluge_grab_is_dropped_too(world, lib, monkeypatch):
    """A torrent: the arr deletes only its record; Deluge's copy goes through the guarded remove_torrent."""
    world.upgrade = False
    removed = []
    monkeypatch.setattr(aw, '_arr_queue_record_id', lambda s, d: 77)
    monkeypatch.setattr(aw, 'label_blank_sonarr_grab', lambda d: None)
    monkeypatch.setattr(aw, 'prioritize_new_grab', lambda s, d: None)
    monkeypatch.setattr(aw, 'remove_torrent', lambda h, remove_data=True, **k: removed.append((h, remove_data)))
    link(lib, 'media/tv/Distinct Show Name/Season 1/Show - S01E02 - Name.mkv')
    aw.handle_grab(ep_grab(1, 2, dl='ABCDEF0123'), 'Sonarr')
    assert world.arr.deletes == [(f'{aw.SONARR_URL}/api/v3/queue/77',
                                  {'removeFromClient': False, 'blocklist': False, 'skipRedownload': True})]
    assert removed == [('abcdef0123', True)]


def test_logs_carry_no_names(world, lib, caplog):
    world.upgrade = False
    link(lib, 'media/tv/Distinct Show Name/Season 1/Show - S01E02 - Name.mkv')
    with caplog.at_level(logging.DEBUG):
        aw.handle_grab(ep_grab(1, 2), 'Sonarr')
    for needle in ('Distinct Show Name', TITLE, 'Show - S01E02', SECRET_KEY):
        assert needle not in caplog.text


# ── exact episode matching ──────────────────────────────────────────────────

@pytest.mark.parametrize('name, season, ep, expect', [
    ('Show - S01E12 - Name.mkv', 1, 2, False),
    ('Show - S01E22 - Name.mkv', 1, 2, False),
    ('Show - S01E02 - Name.mkv', 1, 2, True),
    ('Show - S1E2.mkv', 1, 2, True),
    ('Show - S01E102.mkv', 1, 2, False),
    ('Show - S11E02.mkv', 1, 2, False),
    ('Show - S01E01E02.mkv', 1, 2, True),
    ('Show - S01E01-E02.mkv', 1, 2, True),
    ('Show - S01E01-02.mkv', 1, 2, True),
    ('Show - S01E01-02.mkv', 1, 3, False),
    ('Show - S01E01 1080p.mkv', 1, 1080, False),
    ('Show - S00E02 - Special.mkv', 0, 2, True),
    ('Show - S00E02 - Special.mkv', 1, 2, False),
])
def test_episode_matcher_is_exact(name, season, ep, expect):
    assert ((season, ep) in aw._name_episodes(name)) is expect


def test_dropped_only_when_every_episode_is_offloaded(world, lib):
    world.upgrade = False
    link(lib, 'media/tv/Distinct Show Name/Season 1/Show - S01E02 - Name.mkv')
    pack = ep_grab(1, 2)
    pack['episodes'] += [{'id': 6, 'seasonNumber': 1, 'episodeNumber': 3}]
    aw.handle_grab(pack, 'Sonarr')
    assert world.arr.deletes == []                  # E03 is genuinely missing: the pack goes through
    link(lib, 'media/tv/Distinct Show Name/Season 1/Show - S01E03 - Name.mkv')
    aw.handle_grab(pack, 'Sonarr')
    assert len(world.arr.deletes) == 1


def test_a_longer_episode_number_does_not_drop_a_missing_one(world, lib):
    world.upgrade = False
    for n in (12, 22):
        link(lib, f'media/tv/Distinct Show Name/Season 1/Show - S01E{n} - Name.mkv')
    aw.handle_grab(ep_grab(1, 2), 'Sonarr')
    assert world.arr.deletes == []


# ── backfill: the arr lists it missing but the offload link is on disk ───────

class FakeLib:
    """Sonarr /episode and Radarr /movie/<id> for the backfill check."""

    def __init__(self, episodes=None, has_file=None, fail=False):
        self.episodes, self.has_file, self.fail = episodes or {}, has_file or {}, fail

    def get(self, url, headers=None, params=None, timeout=None, **kw):
        if self.fail:
            raise RuntimeError('down')
        if url.endswith('/episode'):
            return Resp(self.episodes[params['seriesId']])
        return Resp({'hasFile': self.has_file[int(url.rsplit('/', 1)[1])]})


def eps(*pairs):
    return [{'seasonNumber': s, 'episodeNumber': n, 'monitored': True, 'hasFile': ok} for s, n, ok in pairs]


def test_backfill_skips_missing_with_link_and_keeps_seen(lib, monkeypatch, caplog):
    link(lib, 'media/tv/Missing Show/Season 1/Show - S01E02.mkv', live=False)   # dead on purpose: never resolved
    link(lib, 'media/tv/Seen Show/Season 1/Show - S01E02.mkv')
    link(lib, 'media/tv/Other Show/Season 1/Show - S01E12.mkv')
    monkeypatch.setattr(aw, 'requests', FakeLib(episodes={
        1: eps((1, 2, False)),                  # missing, link on disk -> skipped
        2: eps((1, 2, True)),                   # the arr sees it -> kept
        3: eps((1, 2, False)),                  # E02 missing, only E12 is offloaded -> kept
        4: eps((1, 2, False))}))                # no folder -> kept
    paths = {1: '/data/media/tv/Missing Show', 2: '/data/media/tv/Seen Show', 3: '/data/media/tv/Other Show',
             4: '/data/media/tv/No Folder'}
    with caplog.at_level(logging.DEBUG):
        kept = aw.skip_missing_offloads('Sonarr', [1, 2, 3, 4], paths)
    assert kept == [2, 3, 4]
    assert 'Missing Show' not in caplog.text and 'Seen Show' not in caplog.text
    assert 'skipped 1 of 4' in caplog.text


def test_backfill_movie_missing_with_link_is_skipped(lib, monkeypatch):
    link(lib, 'media/movies/Gone Movie (2001)/Movie.mkv', live=False)
    link(lib, 'media/movies/Seen Movie (2002)/Movie.mkv')
    monkeypatch.setattr(aw, 'requests', FakeLib(has_file={1: False, 2: True}))
    paths = {1: '/data/media/movies/Gone Movie (2001)', 2: '/data/media/movies/Seen Movie (2002)'}
    assert aw.skip_missing_offloads('Radarr', [1, 2], paths) == [2]


def test_backfill_unreadable_arr_skips_an_item_with_a_link(lib, monkeypatch):
    link(lib, 'media/tv/Missing Show/Season 1/Show - S01E02.mkv')
    monkeypatch.setattr(aw, 'requests', FakeLib(fail=True))
    assert aw.skip_missing_offloads('Sonarr', [1], {1: '/data/media/tv/Missing Show'}) == []
