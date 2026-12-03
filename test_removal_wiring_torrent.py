"""Frozen tests: remove_torrent writes one audit entry per torrent actually removed,
attributed to the calling function. Run: python3 test_removal_wiring_torrent.py"""
import json
import os
import sys
import tempfile

import requests

_TMP = tempfile.mkdtemp()
os.environ['ACTIVITY_LOG'] = os.path.join(_TMP, 'activity.jsonl')
os.environ['REMOVAL_LOG'] = os.path.join(_TMP, 'removal-audit.jsonl')
aw = __import__('arr-webhook')   # alias assigned only here

def calls():
    """Audit entries written so far, read back from the audit file."""
    try:
        with open(os.environ['REMOVAL_LOG']) as f:
            rows = [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return []
    return [{'fn_name': r.pop('fn'), 'hash': r.pop('hash'), 'name': r.pop('name'),
             'reason': r.pop('reason'), 'extra': r} for r in rows]
RPC = []        # (method, params) sent to the fake Deluge
STATE = {'status': {}, 'fail_remove': False}


class Resp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        pass


def fake_post(self, url, json=None, timeout=None, **kw):
    method, params = json['method'], json.get('params')
    RPC.append((method, params))
    if method == 'core.remove_torrent' and STATE['fail_remove']:
        raise requests.ConnectionError('deluge down')
    if method == 'core.get_torrent_status':
        return Resp({'result': dict(STATE['status'])})
    return Resp({'result': None})


requests.Session.post = fake_post


def setup(status=None, fail_remove=False):
    if os.path.exists(os.environ['REMOVAL_LOG']):
        os.remove(os.environ['REMOVAL_LOG'])
    del RPC[:]
    STATE['status'] = dict({'time_since_upload': 30 * 86400, 'label': 'radarr'}, **(status or {}))
    STATE['fail_remove'] = fail_remove


def cleanup_probe(*args, **kwargs):
    """Stands in for a real caller such as cleanup_superseded."""
    return aw.remove_torrent(*args, **kwargs)


OLD_ENOUGH = 60 * 86400
DOWNLOADS = '/data/Downloads/Complete'


def test_logs_removal_with_caller_name_hash_and_reason():
    setup({'save_path': DOWNLOADS, 'seeding_time': OLD_ENOUGH})
    cleanup_probe('HASH1')
    assert [m for m, p in RPC if m == 'core.remove_torrent'] == ['core.remove_torrent'], RPC
    assert len(calls()) == 1, calls()
    c = calls()[0]
    assert c['fn_name'] == 'cleanup_probe', c
    assert c['hash'] == 'HASH1', c
    assert c['extra'].get('remove_data') is True, c
    assert isinstance(c['reason'], str) and c['reason'], c


def test_seed_floor_deferral_removes_and_logs_nothing():
    setup({'save_path': DOWNLOADS, 'seeding_time': 3600, 'progress': 100, 'total_uploaded': 5, 'is_finished': True})
    assert cleanup_probe('HASH2') == aw.DEFERRED
    assert [m for m, p in RPC if m == 'core.remove_torrent'] == [], RPC
    assert calls() == [], calls()


def test_name_comes_from_caller_supplied_info():
    setup()
    info = {'name': 'Some.Movie.2020.1080p', 'save_path': DOWNLOADS, 'seeding_time': OLD_ENOUGH, 'label': 'radarr'}
    cleanup_probe('HASH3', info=info)
    assert len(calls()) == 1, calls()
    assert calls()[0]['name'] == 'Some.Movie.2020.1080p', calls()[0]
    setup({'save_path': DOWNLOADS, 'seeding_time': OLD_ENOUGH})
    cleanup_probe('HASH4')
    assert calls()[0]['name'] is None, calls()[0]


def test_remove_data_false_still_checks_seed_time_and_logs_name():
    setup({'name': 'Show.S01E01', 'seeding_time': OLD_ENOUGH})
    assert cleanup_probe('HASH5', remove_data=False) is True
    assert [m for m, p in RPC if m == 'core.get_torrent_status'] != [], RPC
    assert len(calls()) == 1, calls()
    assert calls()[0]['hash'] == 'HASH5' and calls()[0]['extra'].get('remove_data') is False, calls()[0]
    assert calls()[0]['name'] == 'Show.S01E01', calls()[0]


def test_failed_removal_is_not_logged():
    setup({'save_path': DOWNLOADS, 'seeding_time': OLD_ENOUGH}, fail_remove=True)
    raised = False
    try:
        cleanup_probe('HASH6')
    except requests.ConnectionError:
        raised = True
    assert raised, 'the Deluge failure must still reach the caller'
    assert calls() == [], calls()


TESTS = [
    test_logs_removal_with_caller_name_hash_and_reason,
    test_seed_floor_deferral_removes_and_logs_nothing,
    test_name_comes_from_caller_supplied_info,
    test_remove_data_false_still_checks_seed_time_and_logs_name,
    test_failed_removal_is_not_logged,
]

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
    print(f'{len(order) - failed} passed, {failed} failed')
    sys.exit(1 if failed else 0)
