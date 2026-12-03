"""A grab or backfill pick that targets an offloaded item (a symlink into tierfs in the library) is dropped or
skipped, so the item is never downloaded again. The library is a temp dir; the *arrs and clients are faked."""
import logging
import os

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
    world.upgrade = False
    monkeypatch.setattr(aw, '_arr_queue_record_id', lambda s, d: 77)
    monkeypatch.setattr(aw, 'label_blank_sonarr_grab', lambda d: None)
    monkeypatch.setattr(aw, 'prioritize_new_grab', lambda s, d: None)
    link(lib, 'media/tv/Distinct Show Name/Season 1/Show - S01E02 - Name.mkv')
    aw.handle_grab(ep_grab(1, 2, dl='ABCDEF0123'), 'Sonarr')
    assert len(world.arr.deletes) == 1


def test_backfill_skips_dangling_and_keeps_live(lib, caplog):
    link(lib, 'media/tv/Dangling Show/Season 1/Show - S01E01.mkv', live=False)
    link(lib, 'media/tv/Live Show/Season 1/Show - S01E01.mkv', live=True)
    paths = {1: '/data/media/tv/Dangling Show', 2: '/data/media/tv/Live Show', 3: '/data/media/tv/No Folder'}
    with caplog.at_level(logging.DEBUG):
        kept = aw.skip_dangling_offloads('Sonarr', [1, 2, 3], paths)
    assert kept == [2, 3]
    assert 'Dangling Show' not in caplog.text and 'Live Show' not in caplog.text
    assert 'skipped 1 of 3' in caplog.text


def test_logs_carry_no_names(world, lib, caplog):
    world.upgrade = False
    link(lib, 'media/tv/Distinct Show Name/Season 1/Show - S01E02 - Name.mkv')
    with caplog.at_level(logging.DEBUG):
        aw.handle_grab(ep_grab(1, 2), 'Sonarr')
    for needle in ('Distinct Show Name', TITLE, 'Show - S01E02', SECRET_KEY):
        assert needle not in caplog.text
