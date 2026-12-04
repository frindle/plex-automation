"""Frozen test: queue-dupe cleanups must not removeFromClient when Deluge state is unknown."""
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

from unittest import mock

aw = __import__('arr-webhook')


class _Resp:
    def __init__(self, payload):
        self._p = payload

    def json(self):
        return self._p

    def raise_for_status(self):
        pass


DELETES = []
_PATCHES = []


def _teardown():
    while _PATCHES:
        _PATCHES.pop().stop()


def _setup(torrents):
    """torrents=None -> get_all_torrents raises (Deluge unreachable)."""
    _teardown()
    DELETES.clear()

    def get(url, headers=None, params=None, timeout=None, **kw):
        if url.endswith('/api/v3/queue'):
            return _Resp({'records': QUEUE})
        if url.endswith('/api/v3/history'):
            return _Resp({'records': []})
        raise AssertionError(f'unexpected GET {url}')

    def delete(url, headers=None, params=None, timeout=None, json=None, **kw):
        DELETES.append((url, dict(params or {}), json))
        return _Resp({})

    def fetch(*a, **k):
        if torrents is None:
            raise Exception('deluge down')
        return torrents

    for name, fn in (('get', get), ('delete', delete)):
        p = mock.patch.object(aw.requests, name, fn)
        p.start()
        _PATCHES.append(p)
    ns = aw.cleanup_radarr_queue_dupes.__globals__
    p = mock.patch.dict(ns, {
        'deluge_login': lambda: None, 'get_all_torrents': fetch,
        'set_torrent_label': lambda h, label: None,
        'record_activity': lambda *a, **k: None, 'log_removal': lambda *a, **k: None,
        '_promote_keeper': lambda *a, **k: None,
        'RADARR_URL': 'http://radarr', 'RADARR_API_KEY': 'k', 'RADARR_UPG_LABEL': 'radarr-upgrade',
        'SONARR_URL': 'http://sonarr', 'SONARR_API_KEY': 'k', 'SONARR_UPG_LABEL': 'sonarr-upgrade'})
    p.start()
    _PATCHES.append(p)


QUEUE = []


def _radarr_queue():
    QUEUE[:] = [
        {'id': 7, 'movieId': 9, 'downloadId': 'CCC', 'title': 'Movie.Good', 'customFormatScore': 100,
         'size': 100, 'sizeleft': 100},
        {'id': 8, 'movieId': 9, 'downloadId': 'DDD', 'title': 'Movie.Worse', 'customFormatScore': 20,
         'size': 100, 'sizeleft': 100},
    ]


def _sonarr_queue():
    QUEUE[:] = [
        {'id': 10, 'seriesId': 7, 'episodeId': 101, 'downloadId': 'EEE', 'title': 'Show.S01E01.Good',
         'customFormatScore': 100, 'size': 100, 'sizeleft': 100},
        {'id': 11, 'seriesId': 7, 'episodeId': 101, 'downloadId': 'FFF', 'title': 'Show.S01E01.Worse',
         'customFormatScore': 20, 'size': 100, 'sizeleft': 100},
    ]


def test_radarr_unknown_deluge_never_removes_from_client():
    _radarr_queue()
    _setup(None)
    n = aw.cleanup_radarr_queue_dupes()
    assert DELETES == [], f'deletes: {DELETES!r}'
    assert n == 0, f'removed count: {n!r}'


def test_sonarr_unknown_deluge_never_removes_from_client():
    _sonarr_queue()
    _setup(None)
    n = aw.cleanup_sonarr_queue_dupes()
    assert DELETES == [], f'deletes: {DELETES!r}'
    assert not n, f'removed count: {n!r}'


def test_radarr_reachable_deluge_still_removes_from_client():
    _radarr_queue()
    _setup({})
    n = aw.cleanup_radarr_queue_dupes()
    assert len(DELETES) == 1, f'deletes: {DELETES!r}'
    assert DELETES[0][0].endswith('/api/v3/queue/8'), DELETES
    assert DELETES[0][1].get('removeFromClient') is True, DELETES
    assert n == 1, f'removed count: {n!r}'


def test_sonarr_reachable_deluge_still_removes_from_client():
    _sonarr_queue()
    _setup({})
    n = aw.cleanup_sonarr_queue_dupes()
    assert len(DELETES) == 1, f'deletes: {DELETES!r}'
    assert DELETES[0][1].get('removeFromClient') is True, DELETES
    assert DELETES[0][2] == {'ids': [11]}, DELETES
    assert n == 1, f'removed count: {n!r}'


TESTS = [test_radarr_unknown_deluge_never_removes_from_client,
         test_sonarr_unknown_deluge_never_removes_from_client,
         test_radarr_reachable_deluge_still_removes_from_client,
         test_sonarr_reachable_deluge_still_removes_from_client]

# ── seedbox pull move: finish an arr import of a seedbox pull as a move ─────
DLC = '/data/Downloads'
LIBC = '/data/Media/Movies'


class _Pull:
    """A tmp tree: <root>/dl/Complete/seedbox/<child> (the pull) and <root>/lib (the Media side)."""
    def __init__(self):
        self.root = tempfile.mkdtemp(prefix='seedbox-pull-test-')
        self.dl, self.lib = os.path.join(self.root, 'dl'), os.path.join(self.root, 'lib')
        self.pull = os.path.join(self.dl, 'Complete', 'seedbox')
        os.makedirs(self.pull)
        os.makedirs(self.lib)
        self.events, self.current, self.reports = [], {}, []
        self._saved = (aw.DELUGE_PATH_MAP, aw.SEEDBOX_PULL_DIR, aw.RADARR_API_KEY, aw.SONARR_API_KEY, aw.REMOVAL_LOG,
                       aw._seedbox_reported.copy(), aw.arr_health._escalate, aw.requests.get)
        aw.DELUGE_PATH_MAP = [(DLC, self.dl), (LIBC, self.lib)]
        aw.SEEDBOX_PULL_DIR = self.pull
        aw.RADARR_API_KEY, aw.SONARR_API_KEY = 'k', ''
        aw.REMOVAL_LOG = os.path.join(self.root, 'removal-audit.jsonl')
        aw._seedbox_reported.clear()
        aw.arr_health._escalate = lambda *a, **k: self.reports.append(a)
        aw.requests.get = self._get

    def close(self):
        (aw.DELUGE_PATH_MAP, aw.SEEDBOX_PULL_DIR, aw.RADARR_API_KEY, aw.SONARR_API_KEY, aw.REMOVAL_LOG,
         reported, aw.arr_health._escalate, aw.requests.get) = self._saved
        aw._seedbox_reported.clear()
        aw._seedbox_reported.update(reported)
        shutil.rmtree(self.root, ignore_errors=True)

    def _get(self, url, headers=None, params=None, timeout=None, **kw):
        if url.endswith('/api/v3/history'):
            return _Resp({'records': self.events, 'totalRecords': len(self.events)})
        if '/api/v3/movie/' in url:
            path = self.current.get(int(url.rsplit('/', 1)[1]))
            return _Resp({'hasFile': bool(path), 'movieFile': {'path': path} if path else {}})
        raise AssertionError(f'unexpected GET {url}')

    def put(self, rel, data=b'x', age_min=180, base=None):
        p = os.path.join(base or self.pull, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'wb') as f:
            f.write(data)
        t = time.time() - age_min * 60
        os.utime(p, (t, t))
        return p

    def age_dirs(self, age_min=180):
        t = time.time() - age_min * 60
        for d, _s, _f in os.walk(self.pull):
            os.utime(d, (t, t))

    def imported(self, child_rel, lib_rel, movie=1, age_min=120):
        when = (datetime.now(timezone.utc) - timedelta(minutes=age_min)).isoformat()
        self.events.append({'eventType': 'downloadFolderImported', 'date': when, 'movieId': movie,
                            'data': {'droppedPath': f'{DLC}/Complete/seedbox/{child_rel}',
                                     'importedPath': f'{LIBC}/{lib_rel}'}})

    def run(self, plus_min=180, **kw):
        # ctime cannot be backdated, so the pass runs as if plus_min minutes after the files arrived
        return aw.seedbox_pull_move(now=datetime.now(timezone.utc) + timedelta(minutes=plus_min), **kw)

    def audit(self):
        try:
            return [json.loads(ln) for ln in open(aw.REMOVAL_LOG)]
        except OSError:
            return []


def _pm(fn):
    def run():
        t = _Pull()
        try:
            fn(t)
        finally:
            t.close()
    run.__name__ = fn.__name__
    return run


@_pm
def test_pull_imported_and_current_is_removed_with_junk(t):
    pull_f = t.put('Rel.2020/Rel.2020.mkv', b'video-bytes')
    t.put('Rel.2020/Rel.2020.nfo', b'junk')
    t.put('Rel.2020/Sample/sample.mkv', b'smpl')
    lib_f = t.put('Rel (2020)/Rel (2020).mkv', b'video-bytes', base=t.lib)
    os.remove(pull_f)
    os.link(lib_f, pull_f)                       # a real hardlink: the common import
    t.age_dirs()
    t.imported('Rel.2020/Rel.2020.mkv', 'Rel (2020)/Rel (2020).mkv')
    t.current[1] = f'{LIBC}/Rel (2020)/Rel (2020).mkv'
    out = t.run()
    assert out['removed'] == 1 and not os.path.exists(os.path.join(t.pull, 'Rel.2020')), out
    assert os.path.exists(lib_f) and open(lib_f, 'rb').read() == b'video-bytes'
    rows = t.audit()
    assert len(rows) == 1 and rows[0]['fn'] == 'seedbox_pull_moved' and rows[0]['videos'] == 1, rows
    assert rows[0]['junk'] == 2 and rows[0]['bytes'] > 0 and 'Rel' not in json.dumps(rows[0]), rows


@_pm
def test_pull_imported_then_superseded_is_removed(t):
    t.put('Old.2019/Old.2019.mkv', b'old-copy')
    t.put('Movie (2019)/Movie (2019) better.mkv', b'better-copy', base=t.lib)
    t.age_dirs()
    t.imported('Old.2019/Old.2019.mkv', 'Movie (2019)/Movie (2019).mkv', age_min=300)
    t.imported('New.2019/New.2019.mkv', 'Movie (2019)/Movie (2019) better.mkv', age_min=100)
    t.current[1] = f'{LIBC}/Movie (2019)/Movie (2019) better.mkv'
    out = t.run()
    assert out['removed'] == 1 and not os.path.exists(os.path.join(t.pull, 'Old.2019')), out
    assert t.audit()[0]['superseded'] == 1


@_pm
def test_pull_current_file_with_other_size_is_held(t):
    t.put('Rel.2020/Rel.2020.mkv', b'video-bytes')
    t.put('Rel (2020)/Rel (2020).mkv', b'other-size-bytes!', base=t.lib)
    t.age_dirs()
    t.imported('Rel.2020/Rel.2020.mkv', 'Rel (2020)/Rel (2020).mkv')
    t.current[1] = f'{LIBC}/Rel (2020)/Rel (2020).mkv'
    out = t.run()
    assert out['removed'] == 0 and out['held'] == 1, out
    assert os.path.exists(os.path.join(t.pull, 'Rel.2020', 'Rel.2020.mkv')) and t.audit() == []


@_pm
def test_pull_not_imported_is_held_and_reported_once_after_24h(t):
    t.put('Lost.2021/Lost.2021.mkv', b'v', age_min=60 * 30)
    t.age_dirs(60 * 30)
    out = t.run(plus_min=60 * 30)
    t.run(plus_min=60 * 30)
    assert out['removed'] == 0 and out['not_imported'] == 1, out
    assert os.path.exists(os.path.join(t.pull, 'Lost.2021', 'Lost.2021.mkv'))
    assert len(t.reports) == 1 and t.reports[0][2] == 'pull-not-imported', t.reports
    assert 'Lost' not in json.dumps(t.reports, default=str)
    t.reports.clear()
    aw._seedbox_reported.clear()
    t.put('Fresh.2021/Fresh.2021.mkv', b'v', age_min=300)
    t.age_dirs(300)
    shutil.rmtree(os.path.join(t.pull, 'Lost.2021'))
    t.run(plus_min=300)
    assert t.reports == [], 'under 24 h is not reported yet'


@_pm
def test_pull_subtitle_not_in_media_holds_the_child(t):
    t.put('Sub.2022/Sub.2022.mkv', b'vid')
    t.put('Sub.2022/Sub.2022.en.srt', b'subtitle')
    t.put('Sub (2022)/Sub (2022).mkv', b'vid', base=t.lib)
    t.age_dirs()
    t.imported('Sub.2022/Sub.2022.mkv', 'Sub (2022)/Sub (2022).mkv')
    t.current[1] = f'{LIBC}/Sub (2022)/Sub (2022).mkv'
    out = t.run()
    assert out['removed'] == 0 and out['held'] == 1, out
    assert os.path.exists(os.path.join(t.pull, 'Sub.2022', 'Sub.2022.en.srt'))
    t.put('Sub (2022)/Sub (2022).en.srt', b'subtitle', base=t.lib)   # now the library holds it
    out = t.run()
    assert out['removed'] == 1 and not os.path.exists(os.path.join(t.pull, 'Sub.2022')), out


@_pm
def test_pull_too_young_is_held_for_a_young_file_or_a_young_import(t):
    t.put('Young.2023/Young.2023.mkv', b'vid')
    t.put('Young (2023)/Young (2023).mkv', b'vid', base=t.lib)
    t.imported('Young.2023/Young.2023.mkv', 'Young (2023)/Young (2023).mkv', age_min=200)
    t.current[1] = f'{LIBC}/Young (2023)/Young (2023).mkv'
    assert t.run(plus_min=10)['young'] == 1                          # arrived 10 min ago
    t.events.clear()
    t.imported('Young.2023/Young.2023.mkv', 'Young (2023)/Young (2023).mkv', age_min=-130)   # event 50 min old at run time
    out = t.run()
    assert out['removed'] == 0 and out['young'] == 1, out
    assert os.path.exists(os.path.join(t.pull, 'Young.2023', 'Young.2023.mkv'))


@_pm
def test_pull_fresh_arrival_with_old_mtime_is_young_and_not_reported(t):
    t.put('Fresh.2025/Fresh.2025.mkv', b'v', age_min=60 * 30)        # seedbox mtime, just arrived here
    t.age_dirs(60 * 30)
    out = t.run(plus_min=5)
    assert out['young'] == 1 and out['not_imported'] == 0 and t.reports == [], (out, t.reports)
    t.run(plus_min=120)                                              # old enough, still under 24 h
    assert t.reports == []
    t.run(plus_min=60 * 25)
    assert len(t.reports) == 1 and t.reports[0][2] == 'pull-not-imported', t.reports


@_pm
def test_pull_archive_only_imported_child_is_removed(t):
    t.put('Rar.2026/rar.2026.rar', b'a' * 10)
    t.put('Rar.2026/rar.2026.r00', b'b' * 10)
    t.put('Rar (2026)/Rar (2026).mkv', b'extracted', base=t.lib)
    t.imported('Rar.2026/Rar.2026.mkv', 'Rar (2026)/Rar (2026).mkv')   # the extracted file was the dropped path
    t.current[1] = f'{LIBC}/Rar (2026)/Rar (2026).mkv'
    out = t.run()
    assert out['removed'] == 1 and not os.path.exists(os.path.join(t.pull, 'Rar.2026')), out
    assert os.path.exists(os.path.join(t.lib, 'Rar (2026)', 'Rar (2026).mkv'))


@_pm
def test_pull_archive_only_child_without_event_is_held_and_reported(t):
    t.put('Raw.2026/raw.2026.rar', b'a')
    out = t.run(plus_min=60 * 30)
    assert out['removed'] == 0 and out['not_imported'] == 1, out
    assert os.path.exists(os.path.join(t.pull, 'Raw.2026', 'raw.2026.rar'))
    assert len(t.reports) == 1 and t.reports[0][2] == 'pull-not-imported', t.reports


@_pm
def test_pull_all_superseded_does_not_need_its_subtitle_in_media(t):
    t.put('Old.2027/Old.2027.mkv', b'old-copy')
    t.put('Old.2027/Old.2027.en.srt', b'old-subs')
    t.put('Movie (2027)/Movie (2027) better.mkv', b'better', base=t.lib)
    t.imported('Old.2027/Old.2027.mkv', 'Movie (2027)/Movie (2027).mkv', age_min=300)
    t.imported('New.2027/New.2027.mkv', 'Movie (2027)/Movie (2027) better.mkv', age_min=100)
    t.current[1] = f'{LIBC}/Movie (2027)/Movie (2027) better.mkv'
    out = t.run()
    assert out['removed'] == 1 and not os.path.exists(os.path.join(t.pull, 'Old.2027')), out


@_pm
def test_pull_current_with_missing_subtitle_is_held_and_reported_after_hours(t):
    t.put('Cur.2028/Cur.2028.mkv', b'vid')
    t.put('Cur.2028/Cur.2028.en.srt', b'subs')
    t.put('Cur (2028)/Cur (2028).mkv', b'vid', base=t.lib)
    t.imported('Cur.2028/Cur.2028.mkv', 'Cur (2028)/Cur (2028).mkv', age_min=60 * 40)
    t.current[1] = f'{LIBC}/Cur (2028)/Cur (2028).mkv'
    out = t.run()
    assert out['removed'] == 0 and out['held'] == 1 and t.reports == [], (out, t.reports)
    t.run(plus_min=60 * 25)
    t.run(plus_min=60 * 26)
    assert len(t.reports) == 1 and t.reports[0][2] == 'pull-subtitle-not-in-media', t.reports
    assert os.path.exists(os.path.join(t.pull, 'Cur.2028', 'Cur.2028.en.srt'))


@_pm
def test_pull_symlinks_are_never_followed(t):
    outside = tempfile.mkdtemp(prefix='seedbox-outside-')
    try:
        keep = os.path.join(outside, 'precious.mkv')
        open(keep, 'wb').write(b'precious')
        t.put('Link.2024/Link.2024.mkv', b'vid')
        t.put('Link (2024)/Link (2024).mkv', b'vid', base=t.lib)
        os.symlink(outside, os.path.join(t.pull, 'Link.2024', 'dirlink'))
        os.symlink(keep, os.path.join(t.pull, 'Link.2024', 'filelink.mkv'))
        os.symlink(outside, os.path.join(t.pull, 'Whole.Link'))      # a child that is itself a link
        old = time.time() - 180 * 60
        for ln in ('Link.2024/dirlink', 'Link.2024/filelink.mkv', 'Whole.Link'):
            os.utime(os.path.join(t.pull, ln), (old, old), follow_symlinks=False)
        t.age_dirs()
        t.imported('Link.2024/Link.2024.mkv', 'Link (2024)/Link (2024).mkv')
        t.current[1] = f'{LIBC}/Link (2024)/Link (2024).mkv'
        out = t.run()
        assert out['removed'] == 1, out
        assert os.path.exists(keep) and os.path.isdir(outside), 'the link target must be untouched'
        assert not os.path.exists(os.path.join(t.pull, 'Link.2024'))
        assert os.path.islink(os.path.join(t.pull, 'Whole.Link')), 'a link child is skipped, not removed'
    finally:
        shutil.rmtree(outside, ignore_errors=True)


@_pm
def test_pull_empty_child_is_rmdir_and_dry_run_removes_nothing(t):
    os.makedirs(os.path.join(t.pull, 'Empty.Rel', 'Subs'))
    os.makedirs(os.path.join(t.pull, '.incoming'))
    t.age_dirs()
    out = t.run(dry_run=True)
    assert out['would_remove'] == 1 and out['removed'] == 0 and os.path.isdir(os.path.join(t.pull, 'Empty.Rel')), out
    assert t.audit() == []
    out = t.run()
    assert out['removed'] == 1 and not os.path.exists(os.path.join(t.pull, 'Empty.Rel')), out
    assert os.path.isdir(os.path.join(t.pull, '.incoming')), 'dot entries are skipped'
    assert t.audit()[0]['videos'] == 0


TESTS += [test_pull_imported_and_current_is_removed_with_junk, test_pull_imported_then_superseded_is_removed,
          test_pull_current_file_with_other_size_is_held, test_pull_not_imported_is_held_and_reported_once_after_24h,
          test_pull_subtitle_not_in_media_holds_the_child, test_pull_too_young_is_held_for_a_young_file_or_a_young_import,
          test_pull_symlinks_are_never_followed,
          test_pull_fresh_arrival_with_old_mtime_is_young_and_not_reported, test_pull_archive_only_imported_child_is_removed,
          test_pull_archive_only_child_without_event_is_held_and_reported,
          test_pull_all_superseded_does_not_need_its_subtitle_in_media,
          test_pull_current_with_missing_subtitle_is_held_and_reported_after_hours, test_pull_empty_child_is_rmdir_and_dry_run_removes_nothing]


if __name__ == '__main__':
    order = TESTS[::-1] if os.environ.get('TEST_ORDER') == 'reverse' else TESTS
    failed = 0
    for t in order:
        try:
            t()
            print(f'RESULT {t.__name__} PASS')
        except Exception as e:
            failed += 1
            print(f'RESULT {t.__name__} FAIL {type(e).__name__}: {e}')
    sys.exit(1 if failed else 0)
