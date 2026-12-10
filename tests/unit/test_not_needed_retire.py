"""check_import_blocked: a held download the library already has is retired, not pushed as stuck. Synthetic data."""
import pytest

aw = __import__('arr-webhook')

NOT_UP = 'Not an upgrade for existing movie file(s). Existing quality: Bluray-2160p.'


class _Resp:
    def __init__(self, p):
        self._p = p

    def json(self):
        return self._p

    def raise_for_status(self):
        pass


def rec(state='importBlocked', proto='torrent', client='deluge', msgs=(NOT_UP,), did='ABCDEF01'):
    return {'id': 7, 'downloadId': did, 'movieId': 4, 'title': 'Synthetic.Movie.2001', 'trackedDownloadState': state,
            'protocol': proto, 'downloadClient': client, 'statusMessages': [{'title': 'f.mkv', 'messages': list(msgs)}]}


@pytest.fixture
def world(monkeypatch):
    w = {'q': [], 'pushes': [], 'acts': [], 'superseded': [], 'drops': [], 'resolved': [],
         'detail': aw.IMPORT_NOT_NEEDED + ': the library already has it (1 file(s) not an upgrade or already imported)',
         'drop_ok': True}

    def get(url, **k):
        return _Resp({'records': w['q']} if url.endswith('/queue') else [])

    def resolver(r):
        w['resolved'].append(r['downloadId'])
        return False, w['detail']

    def drop(source, download_id, remove_from_client, tries=None):
        w['drops'].append((source, download_id, remove_from_client))
        return w['drop_ok']
    monkeypatch.setattr(aw, 'RADARR_API_KEY', 'rk')
    monkeypatch.setattr(aw, 'SONARR_API_KEY', '')
    monkeypatch.setattr(aw, '_ib_seen', {})
    monkeypatch.setattr(aw, 'NOT_NEEDED_RETIRE', True)
    monkeypatch.setattr(aw, 'REMOTE_DOWNLOAD_CLIENTS', {'seedbox-deluge'})
    monkeypatch.setattr(aw, 'requests', type('R', (), {'get': staticmethod(get)})())
    monkeypatch.setattr(aw, 'send_pushover', lambda title, message, url=None: w['pushes'].append(title))
    monkeypatch.setattr(aw, 'record_activity', lambda kind, msg, *a, **k: w['acts'].append(kind))
    monkeypatch.setattr(aw, '_llm_mode', lambda kind=None: 'off')
    monkeypatch.setattr(aw, '_try_radarr_manual_import', resolver)
    monkeypatch.setattr(aw, 'supersede_torrent', lambda h, resume=True: w['superseded'].append(h))
    monkeypatch.setattr(aw, '_arr_queue_drop', drop)
    return w


def test_home_torrent_is_superseded_not_dropped_or_pushed(world):
    world['q'] = [rec()]
    aw.check_import_blocked()
    assert world['superseded'] == ['abcdef01'] and world['drops'] == []
    assert world['pushes'] == [] and world['acts'] == ['import-not-needed']


def test_seedbox_torrent_leaves_the_queue_with_its_data(world):
    world['q'] = [rec(client='Seedbox-Deluge')]
    aw.check_import_blocked()
    assert world['drops'] == [('Radarr', 'ABCDEF01', False)] and world['superseded'] == []
    assert world['pushes'] == [] and world['acts'] == ['import-not-needed']


def test_pending_usenet_not_upgrade_is_retired(world):
    world['q'] = [rec(state='importPending', proto='usenet', client='sab')]
    aw.check_import_blocked()
    assert world['drops'] == [('Radarr', 'ABCDEF01', False)] and world['pushes'] == []


def test_pending_with_other_messages_is_left_alone(world):
    world['q'] = [rec(state='importPending', msgs=(NOT_UP, 'No files found are eligible for import')),
                  rec(state='importPending', msgs=()), rec(state='downloading')]
    aw.check_import_blocked()
    assert world['resolved'] == [] and world['drops'] == [] and world['pushes'] == []


def test_pending_never_pushed_when_the_resolver_disagrees(world):
    world['q'] = [rec(state='importPending')]
    world['detail'] = 'no clean candidate (0 total, none matched movieId 4)'
    aw.check_import_blocked()
    assert world['resolved'] == ['ABCDEF01'] and world['drops'] == [] and world['pushes'] == []


def test_failed_retire_falls_back_to_the_push(world):
    world['q'] = [rec(client='seedbox-deluge')]
    world['drop_ok'] = False
    aw.check_import_blocked()
    assert world['pushes'] == ['Radarr import stuck'] and world['acts'] == ['import-stuck']


def test_switch_off_keeps_the_old_push(world, monkeypatch):
    monkeypatch.setattr(aw, 'NOT_NEEDED_RETIRE', False)
    world['q'] = [rec()]
    aw.check_import_blocked()
    assert world['superseded'] == [] and world['pushes'] == ['Radarr import stuck']


def test_unknown_protocol_is_not_retired(world):
    world['q'] = [rec(proto='unknown')]
    aw.check_import_blocked()
    assert world['superseded'] == [] and world['drops'] == [] and world['pushes'] == ['Radarr import stuck']


@pytest.mark.parametrize('msgs,want', [
    ((NOT_UP,), True),
    (('Not a Custom Format upgrade for existing movie file(s)',), True),
    ((NOT_UP, 'Sample'), False),
    ((), False),
])
def test_only_not_needed_messages(msgs, want):
    assert aw._only_not_needed_messages(rec(msgs=msgs)) is want
