"""remove_torrent's active-seeding guard: past the seed floor, a torrent that uploaded within SEED_ACTIVE_DAYS is
deferred. Exempt: never-seeded partials, tracker-unregistered torrents, active_ok=True, SEED_ACTIVE_DAYS=0.
All hashes and names are made up; Deluge is a fake session."""
import json
import os
import tempfile

import pytest
import requests

_TMP = tempfile.mkdtemp()
os.environ['ACTIVITY_LOG'] = os.path.join(_TMP, 'activity.jsonl')
os.environ['REMOVAL_LOG'] = os.path.join(_TMP, 'removal-audit.jsonl')
os.environ['UNPACK_STATE_PATH'] = os.path.join(_TMP, 'unpack.json')
os.environ['SEED_STATE_PATH'] = os.path.join(_TMP, 'seed.json')
aw = __import__('arr-webhook')

DAY = 86400


class Resp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        pass


@pytest.fixture
def deluge(monkeypatch):
    box = {'rpc': [], 'one': {}, 'fail': False}

    def fake_post(self, url, json=None, timeout=None, **kw):
        method, params = json['method'], json.get('params')
        box['rpc'].append((method, params))
        if method == 'core.get_torrent_status':
            if box['fail']:
                raise requests.ConnectionError('deluge down')
            return Resp({'result': dict(box['one'].get(params[0], {}))})
        return Resp({'result': None})

    monkeypatch.setattr(requests.Session, 'post', fake_post)
    monkeypatch.setattr(aw, 'SEED_ACTIVE_DAYS', 14)
    aw._snapshots.clear()
    return box


def removed(box):
    return [p[0] for m, p in box['rpc'] if m == 'core.remove_torrent']


def fetches(box):
    return [p for m, p in box['rpc'] if m == 'core.get_torrent_status' and 'time_since_upload' in p[1]]


def info(tsu, **kw):
    d = {'name': 'Some.Show.S01E01.1080p', 'seeding_time': 30 * DAY, 'progress': 100.0, 'total_uploaded': 5_000_000,
         'is_finished': True, 'save_path': '/data/Downloads/Complete', 'time_since_upload': tsu,
         'tracker_status': 'Announce OK', 'label': 'radarr'}
    d.update(kw)
    return d


def test_active_torrent_is_deferred(deluge):
    assert aw.remove_torrent('A1', remove_data=False, info=info(3 * DAY)) == aw.DEFERRED
    assert removed(deluge) == []
    rows = [json.loads(line) for line in open(os.environ['ACTIVITY_LOG']) if line.strip()]
    assert 'seed-active' in [r['category'] for r in rows]
    assert all('Some.Show' not in r['summary'] for r in rows if r['category'] == 'seed-active')


def test_active_boundary(deluge):
    assert aw.remove_torrent('A2', remove_data=False, info=info(14 * DAY - 1)) == aw.DEFERRED
    assert aw.remove_torrent('A2', remove_data=False, info=info(14 * DAY)) is True
    assert removed(deluge) == ['A2']


def test_just_uploaded_is_deferred(deluge):
    assert aw.remove_torrent('A3', remove_data=False, info=info(0)) == aw.DEFERRED
    assert removed(deluge) == []


def test_idle_torrent_passes(deluge):
    assert aw.remove_torrent('I1', remove_data=False, info=info(40 * DAY)) is True
    assert removed(deluge) == ['I1']
    assert fetches(deluge) == []


def test_never_uploaded_passes(deluge):
    assert aw.remove_torrent('I2', remove_data=False, info=info(-1, total_uploaded=0)) is True
    assert removed(deluge) == ['I2']


def test_minus_one_with_uploads_defers(deluge):
    # -1 is "never uploaded" only when total_uploaded is 0; with 5 MB uploaded it is unknown, so defer
    assert aw.remove_torrent('I3', remove_data=False, info=info(-1)) == aw.DEFERRED
    assert removed(deluge) == []


def test_guard_off_with_zero_days(deluge, monkeypatch):
    monkeypatch.setattr(aw, 'SEED_ACTIVE_DAYS', 0)
    assert aw.remove_torrent('Z1', remove_data=False, info=info(DAY)) is True
    assert removed(deluge) == ['Z1']


def test_unregistered_passes(deluge):
    t = info(DAY, tracker_status='Error: Unregistered torrent')
    assert aw.remove_torrent('U1', remove_data=False, info=t) is True
    assert removed(deluge) == ['U1']


def test_account_error_is_not_unregistered(deluge):
    t = info(DAY, tracker_status='Error: Unregistered passkey')
    assert aw.remove_torrent('U2', remove_data=False, info=t) == aw.DEFERRED


def test_never_seeded_partial_passes(deluge):
    t = info(-1, seeding_time=0, progress=12.0, total_uploaded=0, is_finished=False)
    assert aw.remove_torrent('N1', remove_data=False, info=t) is True
    assert removed(deluge) == ['N1']


def test_active_ok_passes(deluge):
    assert aw.remove_torrent('K1', remove_data=False, info=info(DAY), active_ok=True) is True
    assert removed(deluge) == ['K1']


def test_missing_field_triggers_fetch_and_passes_when_idle(deluge):
    t = info(None)
    del t['time_since_upload']
    deluge['one']['F1'] = {'time_since_upload': 30 * DAY, 'tracker_status': 'Announce OK'}
    assert aw.remove_torrent('F1', remove_data=False, info=t) is True
    assert fetches(deluge) == [['F1', ['time_since_upload', 'total_uploaded', 'tracker_status']]]
    assert removed(deluge) == ['F1']


def test_missing_field_fetch_finds_active_and_defers(deluge):
    t = info(None)
    del t['time_since_upload']
    deluge['one']['F2'] = {'time_since_upload': DAY, 'tracker_status': 'Announce OK'}
    assert aw.remove_torrent('F2', remove_data=False, info=t) == aw.DEFERRED
    assert removed(deluge) == []


def test_failed_fetch_defers(deluge):
    t = info(None)
    del t['time_since_upload']
    deluge['fail'] = True
    assert aw.remove_torrent('F3', remove_data=False, info=t) == aw.DEFERRED
    assert removed(deluge) == []


def test_field_missing_from_fetch_defers(deluge):
    t = info(None)
    del t['time_since_upload']
    deluge['one']['F4'] = {'tracker_status': 'Announce OK'}
    assert aw.remove_torrent('F4', remove_data=False, info=t) == aw.DEFERRED
    assert removed(deluge) == []


def test_active_below_floor_still_reports_floor(deluge):
    assert aw.remove_torrent('S1', remove_data=False, info=info(DAY, seeding_time=2 * DAY)) == aw.DEFERRED
    assert removed(deluge) == []


def test_idle_at_15_days_is_deferred_even_with_active_ok(deluge):
    t = info(40 * DAY, seeding_time=15 * DAY)
    assert aw.remove_torrent('R1', remove_data=False, info=t) == aw.DEFERRED
    assert aw.remove_torrent('R1', remove_data=False, info=t, active_ok=True) == aw.DEFERRED
    assert removed(deluge) == []


def test_keep_label_never_removed_by_any_path(deluge):
    for kw in ({}, {'active_ok': True}):
        assert aw.remove_torrent('L1', remove_data=False, info=info(40 * DAY, label='Adult'), **kw) == aw.DEFERRED
    # not exempted by unregistered or by never-seeded
    t = info(40 * DAY, label='adult', tracker_status='Error: Unregistered torrent')
    assert aw.remove_torrent('L2', remove_data=False, info=t) == aw.DEFERRED
    p = info(-1, label='adult', seeding_time=0, progress=12.0, total_uploaded=0, is_finished=False)
    assert aw.remove_torrent('L3', remove_data=False, info=p) == aw.DEFERRED
    assert removed(deluge) == []
    rows = [json.loads(line) for line in open(os.environ['ACTIVITY_LOG']) if line.strip()]
    assert 'keep-label' in [r['category'] for r in rows]


def test_keep_label_fetched_when_missing(deluge):
    t = info(40 * DAY)
    del t['label']
    deluge['one']['L4'] = {'label': 'adult', 'time_since_upload': 40 * DAY, 'total_uploaded': 5, 'tracker_status': 'x'}
    assert aw.remove_torrent('L4', remove_data=False, info=t) == aw.DEFERRED
    assert removed(deluge) == []


def test_label_fetch_failure_defers(deluge):
    t = info(40 * DAY)
    del t['label']
    deluge['fail'] = True
    assert aw.remove_torrent('L5', remove_data=False, info=t) == aw.DEFERRED
    assert removed(deluge) == []


def test_other_label_fetched_and_removed(deluge):
    t = info(40 * DAY)
    del t['label']
    deluge['one']['L6'] = {'label': 'radarr', 'time_since_upload': 40 * DAY, 'total_uploaded': 5, 'tracker_status': 'x'}
    assert aw.remove_torrent('L6', remove_data=False, info=t) is True


def test_fetch_failure_log_has_no_exception_text(deluge, caplog):
    t = info(None)
    del t['time_since_upload']
    deluge['fail'] = True
    with caplog.at_level('WARNING'):
        aw.remove_torrent('F9', remove_data=False, info=t)
    assert 'deluge down' not in ' '.join(caplog.messages)


def test_reply_without_label_key_defers_info_none(deluge):
    # Deluge answers without a label key (Label plugin off): unknown, never "no label"
    deluge['one']['N1'] = {'name': 'x', 'seeding_time': 40 * DAY, 'progress': 100.0, 'total_uploaded': 5,
                           'is_finished': True, 'save_path': '/data/Downloads/Complete',
                           'time_since_upload': 40 * DAY, 'tracker_status': 'Announce OK'}
    assert aw.remove_torrent('N1', remove_data=False) == aw.DEFERRED
    assert aw.remove_torrent('N1', remove_data=True) == aw.DEFERRED
    assert removed(deluge) == []


def test_reply_without_label_key_defers_caller_info(deluge):
    t = info(40 * DAY)
    del t['label']
    deluge['one']['N2'] = {'time_since_upload': 40 * DAY, 'total_uploaded': 5, 'tracker_status': 'Announce OK'}
    assert aw.remove_torrent('N2', remove_data=False, info=t) == aw.DEFERRED
    assert removed(deluge) == []


def test_empty_label_is_known_and_removable(deluge):
    t = info(40 * DAY, label='')
    assert aw.remove_torrent('N3', remove_data=False, info=t) is True


def test_status_fetch_failure_log_has_no_exception_text(deluge, caplog):
    deluge['fail'] = True
    with caplog.at_level('WARNING'):
        aw.remove_torrent('N4', remove_data=False)
        aw.remove_torrent('N5', remove_data=True)
    assert 'deluge down' not in ' '.join(caplog.messages)
