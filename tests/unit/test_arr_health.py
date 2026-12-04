"""arr_health: outage pushes, removed-from-TVDB pushes, broken-file repair (dry run by default).
Synthetic data and a fake I/O object; no network. Run: python -m pytest test_arr_health.py"""
import importlib.util
import os
import tempfile

import arr_health as ah

T0 = 2_000_000_000.0
MIN = 60
TV = '/data/Media/TV Shows'
EP_PATH = f'{TV}/Show A/Season 01/Show A - S01E02 - Pilot HDTV-720p.mp4'
MOVIE_PATH = '/data/Media/Movies/Film B (2001)/Film B (2001) Bluray-1080p.mkv'


def err(path, t='2026-11-15T10:00:00Z', tail=': ffprobe exited with non-zero exit-code (1 - moov atom not found)'):
    return {'time': t, 'level': 'error', 'message': f'Unable to parse media info from file: {path}{tail}'}


class FakeIO:
    def __init__(self, services=('Sonarr', 'Radarr')):
        self.services = list(services)
        self.health = {s: [] for s in services}
        self.logs = {s: [] for s in services}
        self.down = set()
        self.deluge_up = True
        self.series = [{'id': 5, 'title': 'Show A', 'path': f'{TV}/Show A', 'monitored': True}]
        self.movies = [{'id': 9, 'title': 'Film B', 'path': '/data/Media/Movies/Film B (2001)', 'monitored': True}]
        self.epfiles = {5: [{'id': 50, 'path': EP_PATH, 'mediaInfo': {}}]}
        self.moviefiles = {9: [{'id': 90, 'path': MOVIE_PATH, 'mediaInfo': None}]}
        self.episodes = {5: [{'id': 501, 'episodeFileId': 50, 'seasonNumber': 1, 'episodeNumber': 2, 'monitored': True}]}
        self.history = {('Sonarr', 5): [], ('Radarr', 9): []}
        self.torrents = set()
        self.mtimes = {}
        self.queue = {}
        self.post_fails = False
        self.pushes, self.records, self.posts, self.deletes, self.rechecks, self.gets = [], [], [], [], [], []

    def get(self, who, path, params=None):
        self.gets.append((who, path, params))
        if who in self.down:
            raise ConnectionError('down')
        if path == '/api/v3/health':
            return self.health[who]
        if path == '/api/v3/log':
            return {'records': self.logs[who]}
        if path == '/api/v3/series':
            return self.series
        if path == '/api/v3/movie':
            return self.movies
        if path == '/api/v3/episodefile':
            return self.epfiles.get(params['seriesId'], [])
        if path == '/api/v3/moviefile':
            return self.moviefiles.get(params['movieId'], [])
        if path == '/api/v3/episode':
            return self.episodes.get(params['seriesId'], [])
        if path == '/api/v3/queue':
            return {'records': self.queue.get(who, [])}
        if path == '/api/v3/history/series':
            return self.history[('Sonarr', params['seriesId'])]
        if path == '/api/v3/history/movie':
            return self.history[('Radarr', params['movieId'])]
        raise AssertionError(f'unexpected GET {who} {path}')

    def post(self, who, path, body):
        self.posts.append((who, path, body))
        if self.post_fails:
            raise ConnectionError('refused')

    def delete(self, who, path):
        self.deletes.append((who, path))

    def deluge_ok(self):
        if self.deluge_up is None:
            raise ConnectionError('refused')
        return self.deluge_up

    def deluge_has(self, h):
        return h in self.torrents

    def deluge_recheck(self, h):
        self.rechecks.append(h)

    def push(self, title, message):
        self.pushes.append((title, message))

    def record(self, category, summary):
        self.records.append((category, summary))

    def file_mtime(self, path):
        return self.mtimes.get(path)

    def log(self, msg):
        pass


def H(source, message, type_='error'):
    return {'source': source, 'type': type_, 'message': message}


# ── outages ───────────────────────────────────────────────────────────────────

def test_outage_pushes_once_after_30_min_and_on_recovery():
    io, st = FakeIO(), {}
    io.health['Sonarr'] = [H('IndexerStatusCheck', 'Indexers unavailable due to failures: Torznab')]
    for m in (0, 5, 25):
        ah.outage_tick(io, st, T0 + m * MIN)
    assert io.pushes == []
    ah.outage_tick(io, st, T0 + 30 * MIN)
    ah.outage_tick(io, st, T0 + 35 * MIN)
    assert len(io.pushes) == 1 and 'Torznab' in io.pushes[0][1] and 'indexers failing' in io.pushes[0][0]
    io.health['Sonarr'] = []
    ah.outage_tick(io, st, T0 + 40 * MIN)
    assert len(io.pushes) == 2 and 'recovered' in io.pushes[1][0] and st['outages'] == {}


def test_short_blip_and_unrelated_health_never_push():
    io, st = FakeIO(), {}
    io.health['Radarr'] = [H('DownloadClientCheck', 'Unable to communicate with Deluge'),
                           H('UpdateCheck', 'update available', 'warning'),
                           H('ServerSideNotificationCheck', 'radarr.servarr.com 521'),
                           H('IndexerStatusCheck', 'info only', 'notice')]
    ah.outage_tick(io, st, T0)
    assert set(st['outages']) == {'Radarr:DownloadClientCheck'}
    io.health['Radarr'] = []
    ah.outage_tick(io, st, T0 + 10 * MIN)
    assert io.pushes == [] and st['outages'] == {}


def test_unreachable_arr_and_deluge_are_outages():
    io, st = FakeIO(), {}
    io.down.add('Radarr')
    io.deluge_up = None
    ah.outage_tick(io, st, T0)
    assert set(st['outages']) == {'Radarr:unreachable', 'Deluge:direct'}
    ah.outage_tick(io, st, T0 + 15 * MIN)
    ah.outage_tick(io, st, T0 + 31 * MIN)
    titles = sorted(p[0] for p in io.pushes)
    assert titles == ['Deluge not answering', 'Radarr not answering']


def test_stale_outage_restarts_its_clock():
    io, st = FakeIO(), {}
    io.deluge_up = False
    ah.outage_tick(io, st, T0)
    # Container was off for hours; the old start time must not count.
    ah.outage_tick(io, st, T0 + 5 * 3600)
    assert io.pushes == [] and st['outages']['Deluge:direct']['since'] == T0 + 5 * 3600


def test_config_off_messages_are_skipped_real_outages_kept():
    items = [H('IndexerRssCheck', 'No indexers available with RSS sync enabled, Sonarr will not grab new releases'),
             H('IndexerSearchCheck', 'No indexers available with Automatic Search enabled, Sonarr will not provide any results'),
             H('IndexerSearchCheck', 'no indexers available with Interactive Search enabled', 'warning'),
             H('IndexerRssCheck', 'All rss-capable indexers are temporarily unavailable due to recent indexer errors')]
    assert ah.health_conditions('Sonarr', items) == {
        'Sonarr:IndexerRssCheck': 'All rss-capable indexers are temporarily unavailable due to recent indexer errors'}
    assert ah.health_conditions('Sonarr', items[:3]) == {}


# ── self-heal ─────────────────────────────────────────────────────────────────

def test_heal_waits_then_fires_once_per_gap():
    io, st = FakeIO(), {}
    io.health['Sonarr'] = [H('IndexerStatusCheck', 'Indexers unavailable due to failures: Torznab')]
    ah.outage_tick(io, st, T0)
    ah.outage_tick(io, st, T0 + (ah.HEAL_AFTER_MIN - 1) * MIN)
    assert io.posts == []
    ah.outage_tick(io, st, T0 + ah.HEAL_AFTER_MIN * MIN)
    assert io.posts == [('Sonarr', '/api/v3/indexer/testall', None),
                        ('Sonarr', '/api/v3/command', {'name': 'RssSync'})]
    t = T0 + ah.HEAL_AFTER_MIN * MIN
    ah.outage_tick(io, st, t + 5 * MIN)
    assert len(io.posts) == 2
    ah.outage_tick(io, st, t + ah.HEAL_GAP)
    assert len(io.posts) == 4
    o = st['outages']['Sonarr:IndexerStatusCheck']
    assert o['heals'] == 2 and o['heal_at'] == t + ah.HEAL_GAP
    assert [r for r in io.records if 'self-heal' in r[1]] == [
        ('arr-health', 'Sonarr indexers failing: self-heal attempt 1'),
        ('arr-health', 'Sonarr indexers failing: self-heal attempt 2')]


def test_heal_endpoints_per_source():
    io, st = FakeIO(), {}
    io.health['Radarr'] = [H('DownloadClientStatusCheck', 'Download clients unavailable due to failures: Deluge')]
    io.health['Sonarr'] = [H('RootFolderCheck', 'Missing root folder: /data/TV')]
    io.deluge_up = False
    io.down = set()
    ah.outage_tick(io, st, T0)
    ah.outage_tick(io, st, T0 + 11 * MIN)
    assert io.posts == [('Radarr', '/api/v3/downloadclient/testall', None)]
    io2, st2 = FakeIO(), {}
    io2.down.add('Radarr')
    ah.outage_tick(io2, st2, T0)
    ah.outage_tick(io2, st2, T0 + 11 * MIN)
    assert io2.posts == []


def test_failing_heal_never_blocks_the_push():
    io, st = FakeIO(), {}
    io.post_fails = True
    io.health['Sonarr'] = [H('IndexerLongTermStatusCheck', 'Indexers unavailable for more than 6 hours: Torznab')]
    for m in (0, 10, 25, 30):
        ah.outage_tick(io, st, T0 + m * MIN)
    assert len(io.pushes) == 1
    assert 'Self-heal attempts so far: 2' in io.pushes[0][1]
    assert 'Torznab' in io.pushes[0][1]


def test_recovery_text_mentions_heals_only_when_there_were_some():
    io, st = FakeIO(), {}
    io.health['Sonarr'] = [H('IndexerStatusCheck', 'down')]
    for m in (0, 10, 30):
        ah.outage_tick(io, st, T0 + m * MIN)
    io.health['Sonarr'] = []
    ah.outage_tick(io, st, T0 + 40 * MIN)
    assert 'recovered after 2 self-heal attempt(s)' in io.pushes[-1][1]
    assert 'recovered after 2 self-heal attempt(s)' in io.records[-1][1]
    io, st = FakeIO(), {}
    io.deluge_up = False
    for m in (0, 30):
        ah.outage_tick(io, st, T0 + m * MIN)
    io.deluge_up = True
    ah.outage_tick(io, st, T0 + 40 * MIN)
    assert 'self-heal' not in io.pushes[-1][1] and 'self-heal' not in io.pushes[0][1]


# ── stuck imports ─────────────────────────────────────────────────────────────

# T0 is 2033-05-18 03:33:20 UTC; the `added` times below are relative to that.


def _rec(i, state='importPending', msg='Not a Custom Format upgrade for existing movie file(s)', added=None):
    return {'id': i, 'title': f'Item {i}', 'trackedDownloadState': state, 'added': added or '2033-05-16T03:00:00Z',
            'statusMessages': [{'title': f'Item {i}', 'messages': [msg]}]}


def test_stuck_pending_picks_only_matching_old_records():
    io, st = FakeIO(), {}
    io.queue['Radarr'] = [
        _rec(1),
        _rec(2, msg='Not an upgrade for existing episode file(s)'),
        _rec(3, state='importBlocked'),
        _rec(4, msg='Unknown movie'),
        _rec(5, added='2033-05-18T02:00:00.1234567Z'),
    ]
    rows = ah.stuck_pending_pass(io, st, T0)
    assert [r['id'] for r in rows] == [1, 2]
    assert io.deletes == [] and all(r['outcome'] == 'dry run' for r in rows)
    assert ('Radarr', '/api/v3/queue', {'pageSize': 200, 'includeUnknownMovieItems': 'false'}) in io.gets
    assert ('Sonarr', '/api/v3/queue', {'pageSize': 200, 'includeUnknownSeriesItems': 'false'}) in io.gets
    assert io.records == []


def test_stuck_pending_apply_deletes_with_blocklist_and_caps():
    io, st = FakeIO(), {}
    io.queue['Radarr'] = [_rec(i) for i in range(10, 15)]
    rows = ah.stuck_pending_pass(io, st, T0, apply=True)
    assert io.deletes == [('Radarr', f'/api/v3/queue/{i}?removeFromClient=false&blocklist=true') for i in (10, 11, 12)]
    assert len(rows) == 5 and rows[3]['outcome'].startswith('waiting')
    assert io.records == [('arr-health', 'Radarr: 3 stuck imports (not an upgrade, 24h+) removed from the queue, torrent kept')]
    assert all('Item' not in r[1] for r in io.records)


def test_stuck_pending_digest_row():
    io, st = FakeIO(), {}
    io.queue['Sonarr'] = [_rec(7)]
    ah.stuck_pending_pass(io, st, T0)
    html = ah.digest_html(st)
    assert 'Stuck imports' in html and 'Item 7' in html and 'dry run' in html


# ── removed from TheTVDB ──────────────────────────────────────────────────────

TRAITORS = H('RemovedSeriesCheck', 'Series The Traitors: New Blood (tvdbid 466894) was removed from TheTVDB')


def test_removed_baseline_is_silent_then_new_ones_push_once():
    io, st = FakeIO(), {}
    ah.removed_tick(io, st, 'Sonarr', [TRAITORS])
    assert io.pushes == [] and 'Sonarr:tvdbid:466894' in st['removed']['seen']
    two = H('RemovedSeriesCheck', 'Series The Traitors: New Blood (tvdbid 466894), Lost Show (tvdbid 12345) were removed from TheTVDB')
    ah.removed_tick(io, st, 'Sonarr', [two])
    ah.removed_tick(io, st, 'Sonarr', [two])
    assert len(io.pushes) == 1
    assert 'Lost Show (tvdbid 12345)' in io.pushes[0][1] and 'TheTVDB' in io.pushes[0][0]


def test_removed_movie_parsed_and_radarr_baselined_separately():
    io, st = FakeIO(), {}
    ah.removed_tick(io, st, 'Sonarr', [TRAITORS])
    ah.removed_tick(io, st, 'Radarr', [])
    ah.removed_tick(io, st, 'Radarr', [H('RemovedMovieCheck', 'Movie Gone Film (tmdbid 777) was removed from TMDb')])
    assert io.pushes == [('Radarr: removed from TMDb', io.pushes[0][1])]
    assert 'Gone Film (tmdbid 777)' in io.pushes[0][1]


def test_removed_entries_ignore_other_sources():
    assert ah.removed_entries([H('IndexerStatusCheck', 'x (tvdbid 1)'), 'junk', None]) == []


# ── broken files ──────────────────────────────────────────────────────────────

def test_log_paths_parsed():
    recs = [err(EP_PATH), err(EP_PATH, t='2026-11-15T12:00:00Z'), err(MOVIE_PATH, tail=''),
            {'message': 'Unable to parse media info from file: relative.mkv: x'}, {'message': 'other'}, None]
    assert ah.mediainfo_error_paths(recs) == {EP_PATH: '2026-11-15T12:00:00Z', MOVIE_PATH: '2026-11-15T10:00:00Z'}


def _pass(io, st, t, apply=False):
    return ah.broken_files_pass(io, st, t, apply=apply)


def test_new_broken_file_is_rescanned_then_confirmed_dry_run_changes_nothing():
    io, st = FakeIO(services=['Sonarr']), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    _pass(io, st, T0)
    assert io.posts == [('Sonarr', '/api/v3/command', {'name': 'RescanSeries', 'seriesId': 5})]
    assert st['broken'][EP_PATH]['state'] == 'rescanned'
    _pass(io, st, T0 + 30 * MIN)    # too soon to confirm
    assert st['broken'][EP_PATH]['state'] == 'rescanned' and len(io.posts) == 1
    rows = _pass(io, st, T0 + 6 * 3600)
    b = st['broken'][EP_PATH]
    assert b['state'] == 'confirmed' and b['outcome'] == 'dry run' and 'delete the file in Sonarr' in b['would']
    assert b['title'] == 'Show A S01E02' and rows[0]['path'] == EP_PATH
    assert io.deletes == [] and io.rechecks == [] and len(io.posts) == 1 and io.pushes == []
    assert any('confirmed' in r[1] for r in io.records)


def test_apply_deletes_and_searches_sonarr_and_radarr():
    io, st = FakeIO(), {}
    io.logs['Sonarr'], io.logs['Radarr'] = [err(EP_PATH)], [err(MOVIE_PATH)]
    _pass(io, st, T0, apply=True)
    _pass(io, st, T0 + 2 * 3600, apply=True)
    assert ('Sonarr', '/api/v3/episodefile/50') in io.deletes and ('Radarr', '/api/v3/moviefile/90') in io.deletes
    assert ('Sonarr', '/api/v3/command', {'name': 'EpisodeSearch', 'episodeIds': [501]}) in io.posts
    assert ('Radarr', '/api/v3/command', {'name': 'MoviesSearch', 'movieIds': [9]}) in io.posts
    assert ('Radarr', '/api/v3/command', {'name': 'RescanMovie', 'movieId': 9}) in io.posts
    assert st['broken'] == {}


def test_a_file_someone_is_playing_waits_and_is_replaced_once_they_stop():
    io, st = FakeIO(services=['Sonarr']), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    io.playing = {EP_PATH}
    io.busy = lambda p: p in io.playing
    _pass(io, st, T0, apply=True)
    _pass(io, st, T0 + 2 * 3600, apply=True)
    assert io.deletes == [] and st['broken'][EP_PATH]['outcome'] == 'waiting: someone is playing it'
    io.playing = set()
    _pass(io, st, T0 + 3 * 3600, apply=True)
    assert io.deletes == [('Sonarr', '/api/v3/episodefile/50')]


def test_source_torrent_in_deluge_is_rechecked_before_any_delete():
    io, st = FakeIO(services=['Sonarr']), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    h = 'ab' * 20
    io.history[('Sonarr', 5)] = [
        {'episodeId': 999, 'downloadId': 'CD' * 20, 'date': '2026-11-14', 'data': {'importedPath': '/x'}},
        {'episodeId': 501, 'downloadId': h.upper(), 'date': '2026-11-01', 'data': {'importedPath': EP_PATH}}]
    io.torrents.add(h)
    _pass(io, st, T0, apply=True)
    _pass(io, st, T0 + 2 * 3600, apply=True)
    assert io.rechecks == [h] and io.deletes == [] and st['broken'][EP_PATH]['state'] == 'rechecked'
    _pass(io, st, T0 + 2.5 * 3600, apply=True)   # too soon after the recheck
    assert io.deletes == []
    _pass(io, st, T0 + 4 * 3600, apply=True)     # recheck didn't fix it
    assert io.rechecks == [h] and io.deletes == [('Sonarr', '/api/v3/episodefile/50')]


def test_recheck_fixes_it_and_nothing_is_deleted():
    io, st = FakeIO(services=['Sonarr']), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    h = 'ab' * 20
    io.history[('Sonarr', 5)] = [{'episodeId': 501, 'downloadId': h, 'date': '2026-11-01', 'data': {}}]
    io.torrents.add(h)
    _pass(io, st, T0, apply=True)
    _pass(io, st, T0 + 2 * 3600, apply=True)
    io.epfiles[5][0]['mediaInfo'] = {'videoCodec': 'x264'}
    _pass(io, st, T0 + 4 * 3600, apply=True)
    assert io.deletes == [] and st['broken'] == {}
    assert any('reads fine again' in r[1] for r in io.records)


def test_readable_file_is_dropped_and_not_looked_up_again_until_a_new_error():
    io, st = FakeIO(services=['Sonarr']), {}
    io.epfiles[5][0]['mediaInfo'] = {'videoCodec': 'h265'}
    io.logs['Sonarr'] = [err(EP_PATH)]
    _pass(io, st, T0)
    assert st['broken'] == {} and io.posts == [] and st['fine'] == {EP_PATH: '2026-11-15T10:00:00Z'}
    n = len(io.gets)
    _pass(io, st, T0 + 6 * 3600)
    assert [g[1] for g in io.gets[n:]] == ['/api/v3/log']
    io.logs['Sonarr'].append(err(EP_PATH, t='2026-11-16T10:00:00Z'))
    io.epfiles[5][0]['mediaInfo'] = {}
    _pass(io, st, T0 + 12 * 3600)
    assert st['broken'][EP_PATH]['state'] == 'rescanned'


def test_file_still_copying_is_left_alone():
    io, st = FakeIO(services=['Sonarr']), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    io.mtimes[EP_PATH] = T0 - 10 * MIN
    _pass(io, st, T0, apply=True)
    assert st['broken'][EP_PATH]['state'] == 'copying' and io.posts == []
    _pass(io, st, T0 + 2 * 3600, apply=True)
    assert st['broken'][EP_PATH]['state'] == 'rescanned' and io.deletes == []


def test_file_gone_from_arr_is_dropped():
    io, st = FakeIO(services=['Sonarr']), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    _pass(io, st, T0)
    io.epfiles[5] = [{'id': 51, 'path': EP_PATH.replace('HDTV-720p.mp4', 'WEBDL-1080p.mkv'), 'mediaInfo': {'videoCodec': 'h265'}}]
    _pass(io, st, T0 + 2 * 3600, apply=True)
    assert st['broken'] == {} and io.deletes == []


def test_unmonitored_is_never_deleted():
    io, st = FakeIO(services=['Sonarr']), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    io.episodes[5][0]['monitored'] = False
    _pass(io, st, T0, apply=True)
    _pass(io, st, T0 + 2 * 3600, apply=True)
    b = st['broken'][EP_PATH]
    assert io.deletes == [] and b['outcome'] == 'left alone (not monitored)' and 'not monitored' in b['would']


def _many(io, n):
    io.series = [{'id': i, 'title': f'S{i}', 'path': f'{TV}/S{i}', 'monitored': True} for i in range(n)]
    io.epfiles = {i: [{'id': 100 + i, 'path': f'{TV}/S{i}/e.mkv', 'mediaInfo': {}}] for i in range(n)}
    io.episodes = {i: [{'id': 200 + i, 'episodeFileId': 100 + i, 'monitored': True}] for i in range(n)}
    io.history = {('Sonarr', i): [] for i in range(n)}
    io.logs['Sonarr'] = [err(f'{TV}/S{i}/e.mkv') for i in range(n)]


def test_mass_breakage_changes_nothing_and_pushes_once():
    io, st = FakeIO(services=['Sonarr']), {}
    _many(io, 8)
    _pass(io, st, T0, apply=True)
    _pass(io, st, T0 + 2 * 3600, apply=True)
    _pass(io, st, T0 + 8 * 3600, apply=True)
    assert io.deletes == [] and len(io.pushes) == 1 and 'nothing was changed' in io.pushes[0][1]
    assert all(b['outcome'] == 'held: too many at once' for b in st['broken'].values())


def test_at_most_three_replacements_per_pass():
    io, st = FakeIO(services=['Sonarr']), {}
    _many(io, 5)
    _pass(io, st, T0, apply=True)
    _pass(io, st, T0 + 2 * 3600, apply=True)
    assert len(io.deletes) == 3 and len(st['broken']) == 2
    assert all(b['outcome'].startswith('waiting') for b in st['broken'].values())
    _pass(io, st, T0 + 8 * 3600, apply=True)
    assert len(io.deletes) == 5 and st['broken'] == {}
    _pass(io, st, T0 + 14 * 3600, apply=True)   # old log errors for replaced files don't come back
    assert st['broken'] == {} and len(io.deletes) == 5


def test_log_read_failure_keeps_entries():
    io, st = FakeIO(services=['Sonarr']), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    _pass(io, st, T0)
    io.down.add('Sonarr')
    _pass(io, st, T0 + 2 * 3600)
    assert EP_PATH in st['broken']


def test_digest_html_lists_outages_and_files():
    io, st = FakeIO(services=['Sonarr']), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    _pass(io, st, T0)
    io.deluge_up = False
    ah.outage_tick(io, st, T0)
    html = ah.digest_html(st)
    assert 'Broken library files: 1' in html and 'Show A S01E02' in html and 'dry run' in html
    assert 'Down right now: 1' in html and 'Deluge not answering' in html
    assert ah.digest_html({}) == ''


# ── webhook wiring ────────────────────────────────────────────────────────────

def _load_webhook(tmp):
    os.environ['ACTIVITY_LOG'] = os.path.join(tmp, 'activity.jsonl')
    os.environ['ARR_HEALTH_STATE'] = os.path.join(tmp, 'arr_health_state.json')
    spec = importlib.util.spec_from_file_location(
        'arr_webhook_health', os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'arr-webhook.py'))
    aw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(aw)
    return aw


def test_tick_persists_state_and_runs_broken_pass_on_its_own_interval():
    tmp = tempfile.mkdtemp()
    aw = _load_webhook(tmp)
    assert aw.ARR_HEALTH_APPLY is False
    io = FakeIO(services=['Sonarr'])
    io.logs['Sonarr'] = [err(EP_PATH)]
    io.health['Sonarr'] = [TRAITORS]
    st = aw.arr_health_tick(now=T0, io=io)
    assert st['broken'][EP_PATH]['state'] == 'rescanned' and st['removed']['baselined'] == ['Sonarr']
    n = len(io.posts)
    aw.arr_health_tick(now=T0 + 5 * MIN, io=io)          # broken pass waits for ARR_BROKEN_INTERVAL
    assert len(io.posts) == n
    st = aw.arr_health_tick(now=T0 + 6 * 3600, io=io)
    assert st['broken'][EP_PATH]['state'] == 'confirmed' and io.deletes == []
    assert aw._arr_health_load()['broken'][EP_PATH]['outcome'] == 'dry run'
    assert 'Broken library files: 1' in aw._digest_arr_health_html()


class OffloadedIO(FakeIO):
    """Every library file is an offloaded symlink into tierfs (the probe fails when tierfs is unhealthy)."""

    def is_offloaded(self, path):
        return True


def test_offloaded_broken_file_is_never_deleted_in_apply_mode():
    io, st = OffloadedIO(), {}
    io.logs['Sonarr'], io.logs['Radarr'] = [err(EP_PATH)], [err(MOVIE_PATH)]
    _pass(io, st, T0, apply=True)
    _pass(io, st, T0 + 2 * 3600, apply=True)
    _pass(io, st, T0 + 9 * 3600, apply=True)
    assert io.deletes == []
    assert not [p for p in io.posts if p[2]['name'] in ('EpisodeSearch', 'MoviesSearch')]
    assert st['broken'][EP_PATH]['outcome'] == 'offloaded: left to tiering'
    assert st['broken'][MOVIE_PATH]['outcome'] == 'offloaded: left to tiering'


def test_is_offloaded_that_raises_fails_closed():
    class Boom(FakeIO):
        def is_offloaded(self, path):
            raise OSError('io error')
    io, st = Boom(services=['Sonarr']), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    _pass(io, st, T0, apply=True)
    _pass(io, st, T0 + 2 * 3600, apply=True)
    assert io.deletes == []


def test_regular_file_is_still_replaced_when_io_says_not_offloaded():
    class Regular(FakeIO):
        def is_offloaded(self, path):
            return False
    io, st = Regular(services=['Sonarr']), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    _pass(io, st, T0, apply=True)
    _pass(io, st, T0 + 2 * 3600, apply=True)
    assert io.deletes == [('Sonarr', '/api/v3/episodefile/50')]


class SwitchIO(FakeIO):
    """Offloaded until `off` is cleared (a promote or restore turns the symlink into a real file)."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.off = True

    def is_offloaded(self, path):
        return self.off


def _searches(io):
    return [p for p in io.posts if p[2]['name'] in ('EpisodeSearch', 'MoviesSearch')]


def test_offloaded_then_restored_broken_file_is_rescanned_then_confirmed_before_any_replace():
    io, st = SwitchIO(services=['Sonarr']), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    _pass(io, st, T0, apply=True)
    assert st['broken'][EP_PATH]['state'] == 'offloaded' and io.posts == []
    io.off = False
    _pass(io, st, T0 + 3600, apply=True)
    assert st['broken'][EP_PATH]['state'] == 'rescanned' and 'since' in st['broken'][EP_PATH]
    assert io.posts == [('Sonarr', '/api/v3/command', {'name': 'RescanSeries', 'seriesId': 5})]
    assert io.deletes == []
    _pass(io, st, T0 + 9 * 3600, apply=True)
    assert io.deletes == [('Sonarr', '/api/v3/episodefile/50')]


def test_rescanned_then_offloaded_then_restored_gets_a_fresh_rescan_not_a_delete():
    io, st = SwitchIO(services=['Sonarr']), {}
    io.off = False
    io.logs['Sonarr'] = [err(EP_PATH)]
    _pass(io, st, T0, apply=True)
    assert st['broken'][EP_PATH]['state'] == 'rescanned'
    io.off = True
    _pass(io, st, T0 + 2 * 3600, apply=True)
    assert st['broken'][EP_PATH]['state'] == 'offloaded'
    io.off = False
    n = len(io.posts)
    _pass(io, st, T0 + 9 * 3600, apply=True)
    assert io.deletes == [] and not _searches(io)
    assert len(io.posts) == n + 1 and st['broken'][EP_PATH]['state'] == 'rescanned'
    assert st['broken'][EP_PATH]['since'] == T0 + 9 * 3600


def test_offloaded_entry_is_dropped_when_its_error_leaves_the_log():
    io, st = SwitchIO(services=['Sonarr']), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    _pass(io, st, T0)
    assert EP_PATH in st['broken']
    io.logs['Sonarr'] = []
    _pass(io, st, T0 + 3600)
    assert st['broken'] == {}


def test_unknown_offload_state_never_deletes_even_for_hours():
    class Unknown(FakeIO):
        def is_offloaded(self, path):
            return None
    io, st = Unknown(services=['Sonarr']), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    for dt in (0, 2 * 3600, 9 * 3600, 30 * 3600):
        _pass(io, st, T0 + dt, apply=True)
    assert io.deletes == [] and io.posts == []


def test_real_io_is_offloaded_checks_the_link_itself():
    tmp = tempfile.mkdtemp()
    aw = _load_webhook(tmp)
    root = os.path.join(tmp, 'data')
    os.makedirs(os.path.join(root, 'Media'))
    aw.RELINK_DATA_ROOT = root
    io = aw.ArrHealthIO.__new__(aw.ArrHealthIO)
    os.symlink(os.path.join(tmp, 'nowhere'), os.path.join(root, 'Media', 'dead.mkv'))
    target = os.path.join(tmp, 'live.bin')
    open(target, 'w').close()
    os.symlink(target, os.path.join(root, 'Media', 'live.mkv'))
    open(os.path.join(root, 'Media', 'reg.mkv'), 'w').close()
    assert io.is_offloaded('/data/Media/dead.mkv') is True
    assert io.is_offloaded('/data/Media/live.mkv') is True
    assert io.is_offloaded('/data/Media/reg.mkv') is False
    assert io.is_offloaded('/data/Media/missing.mkv') is False
    assert io.is_offloaded('/mnt/other/x.mkv') is None
    aw.RELINK_DATA_ROOT = os.path.join(tmp, 'not-mounted')
    assert io.is_offloaded('/data/Media/reg.mkv') is None


# ── offloaded while busy() waited, unknown kept apart, a mount-wide outage ────

class OffloadsWhileBusy(FakeIO):
    """Not offloaded when the pass starts; the file is offloaded while busy() is answering."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.off = False

    def busy(self, path):
        self.off = True   # the offload lands during the wait
        return False

    def is_offloaded(self, path):
        return self.off


def test_a_file_offloaded_while_busy_waited_is_not_deleted_in_the_arr():
    io, st = OffloadsWhileBusy(services=['Sonarr']), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    _pass(io, st, T0, apply=True)
    _pass(io, st, T0 + 2 * 3600, apply=True)
    assert io.deletes == [] and not _searches(io)
    assert st['broken'][EP_PATH]['state'] == 'offloaded'


def test_a_file_offloaded_while_busy_waited_is_not_rechecked_in_deluge():
    io, st = OffloadsWhileBusy(services=['Sonarr']), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    h = 'ab' * 20
    io.history[('Sonarr', 5)] = [{'episodeId': 501, 'downloadId': h, 'date': '2026-11-01',
                                  'data': {'importedPath': EP_PATH}}]
    io.torrents.add(h)
    _pass(io, st, T0, apply=True)
    _pass(io, st, T0 + 2 * 3600, apply=True)
    assert io.rechecks == [] and io.deletes == []


def test_an_unknown_answer_keeps_a_confirmed_state_instead_of_overwriting_it():
    class Flaky(FakeIO):
        answer = False

        def is_offloaded(self, path):
            return self.answer
    io, st = Flaky(services=['Sonarr']), {}
    io.logs['Sonarr'] = [err(EP_PATH)]
    _pass(io, st, T0)
    _pass(io, st, T0 + 2 * 3600)
    assert st['broken'][EP_PATH]['state'] == 'confirmed'
    io.answer = None
    _pass(io, st, T0 + 3 * 3600, apply=True)
    b = st['broken'][EP_PATH]
    assert b['state'] == 'confirmed' and b['outcome'] == 'unknown: left alone' and io.deletes == []
    io.answer = False   # the mount answers again: the confirmed file is acted on without a new rescan
    _pass(io, st, T0 + 4 * 3600, apply=True)
    assert io.deletes == [('Sonarr', '/api/v3/episodefile/50')]


def _many_files(n):
    return {f'{TV}/Show A/Season 01/Show A - S01E{i:02d}.mkv': i for i in range(1, n + 1)}


class ManyIO(FakeIO):
    def __init__(self, n, answer):
        super().__init__(services=['Sonarr'])
        self.files = _many_files(n)
        self.answer = answer
        self.logs['Sonarr'] = [err(p) for p in self.files]
        self.epfiles = {5: [{'id': 100 + i, 'path': p, 'mediaInfo': {}} for p, i in self.files.items()]}
        self.episodes = {5: [{'id': 500 + i, 'episodeFileId': 100 + i, 'seasonNumber': 1, 'episodeNumber': i,
                              'monitored': True} for i in self.files.values()]}

    def is_offloaded(self, path):
        return self.answer


def test_many_offloaded_files_unreadable_at_once_push_once_that_the_mount_is_down():
    io, st = ManyIO(ah.MASS_LIMIT + 1, True), {}
    _pass(io, st, T0, apply=True)
    _pass(io, st, T0 + 2 * 3600, apply=True)
    assert [t for t, _ in io.pushes] == ['Library mount may be down']
    assert 'mount is down' in io.pushes[0][1] and EP_PATH not in io.pushes[0][1]
    assert io.deletes == [] and not _searches(io) and io.rechecks == []


def test_a_few_offloaded_files_unreadable_push_nothing():
    io, st = ManyIO(ah.MASS_LIMIT, True), {}
    _pass(io, st, T0, apply=True)
    assert io.pushes == []


def test_unknown_offload_state_on_many_files_is_no_mount_outage_and_replaces_nothing_of_them():
    io, st = ManyIO(ah.MASS_LIMIT + 1, None), {}
    for dt in (0, 2 * 3600, 9 * 3600):
        _pass(io, st, T0 + dt, apply=True)
    assert io.pushes == [] and io.deletes == []


def test_many_unknown_answers_do_not_hold_a_regular_broken_file():
    class Mixed(ManyIO):
        def is_offloaded(self, path):
            return False if path == EP_PATH else None
    io, st = Mixed(ah.MASS_LIMIT + 1, None), {}
    io.files[EP_PATH] = 99
    io.logs['Sonarr'].append(err(EP_PATH))
    io.epfiles[5].append({'id': 50, 'path': EP_PATH, 'mediaInfo': {}})
    io.episodes[5].append({'id': 501, 'episodeFileId': 50, 'seasonNumber': 1, 'episodeNumber': 2, 'monitored': True})
    for dt in (0, 2 * 3600, 9 * 3600):
        _pass(io, st, T0 + dt, apply=True)
    assert not any(t == 'Library mount may be down' for t, _ in io.pushes)
    assert io.deletes, 'the regular broken file was replaced'


def test_a_mount_outage_holds_the_regular_files_replace_too():
    class Mixed(ManyIO):
        def is_offloaded(self, path):
            return path != EP_PATH
    io, st = Mixed(ah.MASS_LIMIT + 2, True), {}
    io.files[EP_PATH] = 99
    io.logs['Sonarr'].append(err(EP_PATH))
    io.epfiles[5].append({'id': 50, 'path': EP_PATH, 'mediaInfo': {}})
    io.episodes[5].append({'id': 501, 'episodeFileId': 50, 'seasonNumber': 1, 'episodeNumber': 2, 'monitored': True})
    _pass(io, st, T0, apply=True)
    _pass(io, st, T0 + 2 * 3600, apply=True)
    assert io.deletes == [] and st['broken'][EP_PATH]['outcome'] == 'held: the mount may be down'


# ── the real ArrHealthIO.is_offloaded on a read error and a vanished folder ───

def test_real_io_is_offloaded_is_unknown_on_an_io_error(monkeypatch):
    import errno
    tmp = tempfile.mkdtemp()
    aw = _load_webhook(tmp)
    root = os.path.join(tmp, 'data')
    os.makedirs(os.path.join(root, 'Media'))
    aw.RELINK_DATA_ROOT = root
    io = aw.ArrHealthIO.__new__(aw.ArrHealthIO)
    real = os.lstat

    def lstat(p, *a, **k):
        if str(p).endswith('eio.mkv'):
            raise OSError(errno.EIO, 'Input/output error')
        return real(p, *a, **k)
    monkeypatch.setattr(os, 'lstat', lstat)
    assert io.is_offloaded('/data/Media/eio.mkv') is None


def test_real_io_is_offloaded_is_unknown_when_the_folder_is_gone_too():
    tmp = tempfile.mkdtemp()
    aw = _load_webhook(tmp)
    root = os.path.join(tmp, 'data')
    os.makedirs(os.path.join(root, 'Media'))
    aw.RELINK_DATA_ROOT = root
    io = aw.ArrHealthIO.__new__(aw.ArrHealthIO)
    assert io.is_offloaded('/data/Media/Gone Show/Season 01/x.mkv') is None
    assert io.is_offloaded('/data/Media/x.mkv') is False   # the folder is there: the file is just missing
