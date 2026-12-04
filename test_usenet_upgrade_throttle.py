"""The upgrade throttle on Usenet: an upgrade grabbed into SABnzbd shares the weekly quota and the lane with Deluge,
runs at Low priority, and is removed (never blocklisted) when there is no room. SABnzbd, the *arrs and Deluge are
faked; ids are made up."""
import logging

import pytest

import sab_hold

aw = __import__('arr-webhook')

NZO = 'sabnzbd_nzo_ab12cd'
NZO2 = 'sabnzbd_nzo_ef34gh'
GB = 1024 ** 3
SECRET_KEY = 'k3y-should-never-appear'
SECRET_URL = 'http://sab.invalid:8080'
TITLE = 'Some.Distinct.Title.2001.2160p.WEB-DL-GRP'


class FakeSab:
    """SABnzbd's queue as 4.5.3 behaves (nzbqueue.__set_priority): a priority change on a Paused job sets it Queued;
    an unchanged priority changes nothing; a queue delete removes the slot."""
    PRIO = {-1: 'Low', 0: 'Normal', 1: 'High', 2: 'Force'}

    def __init__(self, slots=None, fail=False):
        self.slots = list(slots if slots is not None else [])
        self.fail = fail
        self.calls = []

    def queue(self):
        if self.fail:
            raise sab_hold.SabError('queue failed: ConnectionError')
        return [dict(s) for s in self.slots]

    def _slot(self, h):
        return next((s for s in self.slots if str(s.get('nzo_id') or '').lower() == str(h).lower()), None)

    def set_priority(self, h, prio):
        self.calls.append(('priority', h, prio))
        s = self._slot(h)
        name = self.PRIO.get(prio, str(prio))
        if s is not None and s.get('priority') != name:
            s['priority'] = name
            if s.get('status') == 'Paused':
                s['status'] = 'Queued'

    def change_cat(self, h, cat):
        self.calls.append(('change_cat', h, cat))
        s = self._slot(h)
        if s is not None:
            s['cat'] = cat

    def resume(self, h):
        self.calls.append(('resume', h))
        s = self._slot(h)
        if s is not None:
            s['status'] = 'Queued'

    def pause(self, h):
        self.calls.append(('pause', h))
        s = self._slot(h)
        if s is not None:
            s['status'] = 'Paused'

    def delete(self, h):
        self.calls.append(('delete', h))
        self.slots = [s for s in self.slots if str(s.get('nzo_id') or '').lower() != str(h).lower()]


class Resp:
    def __init__(self, payload=None):
        self._p = payload

    def json(self):
        return self._p

    def raise_for_status(self):
        return None


class FakeArr:
    """The *arr's queue and delete endpoints. `appears_after` = number of reads that come back empty first."""

    def __init__(self, appears_after=0, never=False):
        self.reads, self.appears_after, self.never = 0, appears_after, never
        self.deletes = []

    def get(self, url, headers=None, params=None, timeout=None, **kw):
        self.reads += 1
        if self.never or self.reads <= self.appears_after:
            return Resp({'records': []})
        return Resp({'records': [{'id': 77, 'downloadId': NZO.upper().replace('SABNZBD', 'SABnzbd'), 'title': TITLE}]})

    def delete(self, url, headers=None, params=None, timeout=None, **kw):
        self.deletes.append((url, dict(params or {})))
        return Resp({})


@pytest.fixture
def world(monkeypatch, tmp_path, request):
    # The arr-webhook copy the requesting test file's own functions use (its module-level `aw`): conftest gives
    # each test file its own copy, and test_offload_regrab borrows this fixture. When test_offload_regrab imports
    # this file first, both files share one copy and conftest records none for this file, so sys.modules can hold
    # another file's copy at run time; patching that one would leave the tests' copy unpatched.
    aw = getattr(request.module, 'aw', None) or __import__('arr-webhook')
    w = type('W', (), {})()
    w.state_path = tmp_path / 'upgrade_state.json'
    monkeypatch.setattr(aw, 'UPGRADE_STATE_PATH', str(w.state_path))
    monkeypatch.setattr(aw, '_usenet_deciding', {})
    monkeypatch.setattr(aw, '_usenet_pending_mem', {})
    monkeypatch.setattr(aw, '_usenet_warned', {})
    w.sab = FakeSab([{'nzo_id': 'SABnzbd_nzo_ab12cd', 'cat': 'radarr', 'status': 'Queued', 'priority': 'Normal'}])
    monkeypatch.setattr(aw, '_sab_client', w.sab)
    monkeypatch.setattr(aw, 'SABNZBD_URL', SECRET_URL)
    monkeypatch.setattr(aw, 'SABNZBD_API_KEY', SECRET_KEY)
    monkeypatch.delenv('USENET_UPGRADE_THROTTLE', raising=False)
    monkeypatch.setattr(aw, 'UPGRADE_LANE_MAX', 3)
    monkeypatch.setattr(aw, 'WEEKLY_UPGRADE_QUOTA', 5)
    monkeypatch.setattr(aw, 'RADARR_API_KEY', SECRET_KEY)
    monkeypatch.setattr(aw, 'SONARR_API_KEY', SECRET_KEY)
    monkeypatch.setattr(aw, 'GRAB_DEDUPE_TRIES', 4)
    monkeypatch.setattr(aw, 'GRAB_DEDUPE_DELAY', 0)
    monkeypatch.setattr(aw.time, 'sleep', lambda s: None)
    monkeypatch.setattr(aw, 'deluge_login', lambda: None)
    w.deluge = {}
    monkeypatch.setattr(aw, 'get_all_torrents', lambda fields=None, force=False: dict(w.deluge))
    monkeypatch.setattr(aw, 'record_activity', lambda *a, **k: None)
    monkeypatch.setattr(aw, '_start_grab_identity_check', lambda d, s: None)
    w.arr = FakeArr()
    monkeypatch.setattr(aw, 'requests', w.arr)
    w.upgrade = True
    monkeypatch.setattr(aw, 'is_upgrade_radarr', lambda data: 'upgrade' if w.upgrade else None)
    monkeypatch.setattr(aw, 'is_upgrade_sonarr', lambda data: w.upgrade)
    return w


def state(w):
    return aw._load_upgrade_state()


def grab(size_gb=40, dl='SABnzbd_nzo_ab12cd'):
    return {'downloadId': dl, 'movie': {'id': 1, 'folderPath': '/data/media/m/x'}, 'episodes': [{'id': 5, 'seasonNumber': 1, 'episodeNumber': 1}],
            'series': {'path': '/data/media/tv/x'},
            'release': {'releaseTitle': TITLE, 'size': int(size_gb * GB)}}


def deluge_lane(w, n):
    for i in range(n):
        w.deluge[f'hash{i}'] = {'label': aw.RADARR_UPG_LABEL, 'progress': 10.0}


def test_upgrade_with_room_is_counted_once_low_priority_and_tracked(world):
    aw.handle_grab(grab(), 'Radarr')
    st = state(world)
    assert st['quota']['count'] == 1
    assert list(st['usenet_lane']) == [NZO]
    assert world.sab.calls == [('priority', NZO, -1)]
    assert world.arr.deletes == []
    assert aw.usenet_lane_count() == 1


def test_double_webhook_never_double_counts(world):
    aw.handle_grab(grab(), 'Radarr')
    aw.handle_grab(grab(dl='SABnzbd_nzo_AB12CD'), 'Radarr')
    st = state(world)
    assert st['quota']['count'] == 1 and len(st['usenet_lane']) == 1
    assert len(world.sab.calls) == 1


def test_lane_full_upgrade_is_removed_without_blocklist(world):
    deluge_lane(world, 3)
    aw.handle_grab(grab(), 'Radarr')
    assert world.arr.deletes == [(f'{aw.RADARR_URL}/api/v3/queue/77',
                                  {'removeFromClient': True, 'blocklist': False, 'skipRedownload': True})]
    assert state(world).get('quota') is None and not state(world).get('usenet_lane')
    assert not state(world).get('usenet_pending_drop')
    assert world.sab.calls == [('pause', NZO)]       # paused before the drop, never set Low


def test_quota_spent_upgrade_is_removed_without_blocklist(world):
    aw._save_upgrade_state({'quota': {'count': 5, 'week_start': aw.datetime.now(aw.timezone.utc).replace(tzinfo=None).isoformat()}})
    aw.handle_grab(grab(), 'Sonarr')
    assert world.arr.deletes == [(f'{aw.SONARR_URL}/api/v3/queue/77',
                                  {'removeFromClient': True, 'blocklist': False, 'skipRedownload': True})]
    assert state(world)['quota']['count'] == 5
    assert world.sab.calls == [('pause', NZO)]


def test_non_upgrade_is_untouched_and_logs_no_warning(world, caplog, monkeypatch, tmp_path):
    world.upgrade = False
    monkeypatch.setattr(aw, 'RELINK_DATA_ROOT', str(tmp_path))
    (tmp_path / 'media' / 'm').mkdir(parents=True)      # root folders mounted; the item folders do not exist yet
    (tmp_path / 'media' / 'tv').mkdir(parents=True)
    with caplog.at_level(logging.DEBUG):
        aw.handle_grab(grab(), 'Radarr')
        aw.handle_grab(grab(), 'Sonarr')
    assert world.sab.calls == [] and world.arr.deletes == [] and state(world) == {}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert 'never registered in Deluge' not in caplog.text


def test_small_upgrade_runs_unthrottled_like_deluge(world):
    aw.handle_grab(grab(size_gb=4), 'Radarr')
    assert world.sab.calls == [] and state(world) == {}


def test_queue_record_appearing_late_is_still_removed(world):
    deluge_lane(world, 3)
    world.arr.appears_after = 2
    aw.handle_grab(grab(), 'Radarr')
    assert world.arr.reads == 3 and len(world.arr.deletes) == 1


def test_queue_record_never_appearing_fails_closed(world, caplog):
    """No queue record: nothing is deleted blind. The drop stays pending: paused, never counted, in the lane."""
    deluge_lane(world, 3)
    world.arr.never = True
    with caplog.at_level(logging.DEBUG):
        aw.handle_grab(grab(), 'Radarr')
    assert world.arr.deletes == []
    assert world.sab.calls == [('pause', NZO)]
    st = state(world)
    assert st.get('quota') is None and not st.get('usenet_lane')
    assert list(st['usenet_pending_drop']) == [NZO] and st['usenet_pending_drop'][NZO]['paused_by_gate']
    assert aw.usenet_lane_count() == 1
    assert NZO in caplog.text


def test_lane_count_mixes_deluge_and_sab_and_unreadable_is_none(world):
    deluge_lane(world, 2)
    aw._save_upgrade_state({'usenet_lane': {NZO: 'x', NZO2: 'x'}})
    world.sab.slots = [{'nzo_id': 'SABnzbd_nzo_ab12cd'}, {'nzo_id': 'SABnzbd_nzo_ef34gh'}]
    assert aw.upgrade_lane_count() == 4
    world.sab.fail = True
    assert aw.upgrade_lane_count() is None


def test_scheduler_searches_missing_only_when_sab_unreadable(world, monkeypatch):
    """Lane unreadable: the upgrade half fails closed, the missing half still runs (N9)."""
    aw._save_upgrade_state({'usenet_lane': {NZO: 'x'}})
    world.sab.fail = True
    ran = []
    monkeypatch.setattr(aw, 'monthly_upgrade_cycle',
                        lambda svc, limit=None, missing_only=False: ran.append((svc, limit, missing_only)))

    class Stop(Exception):
        pass

    def stop(_):
        raise Stop
    monkeypatch.setattr(aw.time, 'sleep', stop)
    with pytest.raises(Stop):
        aw.monthly_search_scheduler()
    assert ran == [('radarr', None, True)]
    world.sab.fail = False
    deluge_lane(world, 1)
    with pytest.raises(Stop):
        aw.monthly_search_scheduler()
    # The missing half runs first, uncapped; then the upgrade half: 3 cap - 1 deluge - 1 usenet; the services alternate
    assert ran[1:] == [('sonarr', None, True), ('sonarr', 1, False)]


def test_finished_job_leaves_the_lane(world):
    aw.handle_grab(grab(), 'Radarr')
    assert aw.usenet_lane_count() == 1
    world.sab.slots = []           # finished or failed: in SABnzbd's history, not its queue
    assert aw.usenet_lane_count() == 0
    assert state(world)['usenet_lane'] == {}
    assert state(world)['quota']['count'] == 1      # still counted for the week


def test_kill_switch_turns_everything_off(world, monkeypatch):
    monkeypatch.setenv('USENET_UPGRADE_THROTTLE', '0')
    deluge_lane(world, 3)
    aw.handle_grab(grab(), 'Radarr')
    assert world.sab.calls == [] and world.arr.deletes == [] and state(world) == {}
    aw._save_upgrade_state({'usenet_lane': {NZO: 'x'}})
    assert aw.upgrade_lane_count() == 3


def test_not_configured_is_off(world, monkeypatch):
    monkeypatch.setattr(aw, '_sab_client', None)
    monkeypatch.setattr(aw, 'SABNZBD_URL', '')
    aw.handle_grab(grab(), 'Radarr')
    assert state(world) == {}


def test_watch_hold_job_is_not_moved_or_resumed(world):
    """A Paused job gets no priority call (in SABnzbd that would resume it); Low follows when the watch hold
    resumes it."""
    world.sab.slots = [{'nzo_id': 'SABnzbd_nzo_ab12cd', 'cat': sab_hold.HOLD_LABEL, 'status': 'Paused',
                        'priority': 'Normal'}]
    aw.handle_grab(grab(), 'Radarr')
    assert world.sab.calls == []
    assert world.sab.slots[0]['status'] == 'Paused'
    assert aw.usenet_lane_count() == 1      # a held job stays in the lane while it is queued


def test_set_priority_only_sets_priority():
    seen = []

    class Http:
        def get(self, url, params=None, timeout=None):
            seen.append(params)
            return Resp({'status': True})

    sab_hold.Sab('http://x.invalid', 'k', http=Http()).set_priority('sabnzbd_nzo_ab12cd', -1)
    assert seen[0]['mode'] == 'queue' and seen[0]['name'] == 'priority'
    assert seen[0]['value'] == 'SABnzbd_nzo_ab12cd' and seen[0]['value2'] == -1


def test_cycle_summary_counts_usenet_upgrades(world, monkeypatch, caplog):
    monkeypatch.setattr(aw, 'purge_stalled_upgrade_torrents', lambda label: None)
    monkeypatch.setattr(aw, 'radarr_bulk_search', lambda limit=None: aw.handle_grab(grab(), 'Radarr'))
    monkeypatch.setattr(aw, 'relabel_radarr_upgrades', lambda: 0)
    monkeypatch.setattr(aw, 'enforce_upgrade_lane_cap', lambda *a, **k: {})
    with caplog.at_level(logging.INFO):
        aw.monthly_upgrade_cycle('radarr', wait_before_search=0, wait_before_relabel=0)
    assert '1 upgrade(s) confirmed queued' in caplog.text
    assert state(world)['quota']['count'] == 1      # not added a second time


def test_logs_carry_no_titles_urls_or_keys(world, caplog):
    deluge_lane(world, 3)
    world.arr.never = True
    with caplog.at_level(logging.DEBUG):
        aw.handle_grab(grab(), 'Radarr')
        world.arr.never = False
        aw.handle_grab(grab(dl='SABnzbd_nzo_ef34gh'), 'Radarr')
        world.sab.fail = True
        aw.upgrade_lane_count()
    for needle in (TITLE, SECRET_KEY, SECRET_URL, 'sab.invalid'):
        assert needle not in caplog.text


# ── state file: no lost writes, priority after a category change ────────────

def test_concurrent_usenet_write_survives_a_slow_bulk_search(world, monkeypatch):
    """The bulk search reads the state, waits in refresh_and_confirm, then saves: a Usenet grab counted in
    between (quota, lane, counted) must still be there afterwards."""
    monkeypatch.setattr(aw, 'sonarr_lane_series_ids', lambda: set())
    monkeypatch.setattr(aw, '_sonarr_wanted_series_ids', lambda: {1})

    class Arr:
        def get(self, url, **kw):
            return Resp([{'id': 1, 'monitored': True, 'year': 2000, 'path': '/data/media/tv/none'}])

        def post(self, url, **kw):
            return Resp({})

    monkeypatch.setattr(aw, 'requests', Arr())

    def slow_refresh(service, ids):
        assert aw._usenet_track(NZO) == 'tracked'     # a Usenet grab lands while the search waits
        return list(ids)

    monkeypatch.setattr(aw, 'refresh_and_confirm', slow_refresh)
    aw.sonarr_bulk_search()
    st = state(world)
    assert st['quota']['count'] == 1
    assert list(st['usenet_lane']) == [NZO] and NZO in st['usenet_counted']
    assert 'cursor' in st['sonarr']                   # and the search's own write is there too


def test_record_upgrades_found_keeps_a_concurrent_usenet_write(world):
    stale = aw._load_upgrade_state()                  # read early, as a cycle does
    aw._usenet_track(NZO)
    aw.record_upgrades_found(stale, 2)
    st = state(world)
    assert st['quota']['count'] == 3 and list(st['usenet_lane']) == [NZO]


def test_lane_prune_keeps_a_grab_tracked_during_the_sab_read(world, monkeypatch):
    aw._usenet_track(NZO)
    real = world.sab.queue

    def queue():
        world.sab.slots = []                          # NZO has left the queue
        out = real()
        aw._usenet_track(NZO2)                        # tracked while the SAB call is in flight
        return out

    monkeypatch.setattr(world.sab, 'queue', queue)
    aw.usenet_lane_count()
    assert list(state(world)['usenet_lane']) == [NZO2]


def test_category_change_of_a_tracked_upgrade_reasserts_low(world):
    aw._usenet_track(NZO)
    io = aw.WatchIO.__new__(aw.WatchIO)
    world.sab.calls.clear()
    io.set_label(NZO, 'watch-hold')
    assert world.sab.calls == [('change_cat', NZO, 'watch-hold'), ('priority', NZO, -1)]
    world.sab.calls.clear()
    io.set_label(NZO2, 'watch-hold')                  # not a tracked upgrade: priority left alone
    assert world.sab.calls == [('change_cat', NZO2, 'watch-hold')]
