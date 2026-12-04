"""media_share.safe_join and the download route with offloaded titles.

An offloaded library file is a symlink to a file on the tierfs mount, outside the library
root. It must download like a local file; every traversal must still be refused."""
import os
import sqlite3
import time
import zipfile
from datetime import datetime, timedelta

import pytest
import yaml
from flask import Flask

import media_share as ms


@pytest.fixture
def tree(tmp_path, monkeypatch):
    lib = tmp_path / 'movies'
    tier = tmp_path / 'tierfs' / 'fs'
    outside = tmp_path / 'secret'
    for d in (lib / 'Film (2020)', tier, outside):
        d.mkdir(parents=True)
    (lib / 'Film (2020)' / 'local.mkv').write_bytes(b'local')
    (tier / 'abc.mkv').write_bytes(b'offloaded-bytes')
    os.symlink(tier / 'abc.mkv', lib / 'Film (2020)' / 'Film.mkv')
    (outside / 'passwd').write_bytes(b'nope')
    os.symlink(outside / 'passwd', lib / 'Film (2020)' / 'evil.mkv')
    os.symlink(outside, lib / 'Film (2020)' / 'evildir')
    os.symlink(tmp_path / 'tierfs' / 'fs' / 'gone.mkv', lib / 'Film (2020)' / 'dangling.mkv')
    monkeypatch.setenv('TIERFS_MOUNT', str(tmp_path / 'tierfs'))
    monkeypatch.delenv('SHARE_OFFLOAD_ROOTS', raising=False)
    return lib


def test_local_file_still_resolves(tree):
    assert ms.safe_join(str(tree), 'Film (2020)/local.mkv') == os.path.realpath(tree / 'Film (2020)' / 'local.mkv')
    assert ms.safe_join(str(tree), '') == os.path.realpath(tree)


def test_offloaded_symlink_is_served_by_its_library_path(tree):
    got = ms.safe_join(str(tree), 'Film (2020)/Film.mkv')
    assert os.path.basename(got) == 'Film.mkv'
    assert open(got, 'rb').read() == b'offloaded-bytes'


@pytest.mark.parametrize('rel', [
    '../secret/passwd', 'Film (2020)/../../secret/passwd', '/etc/passwd',
    'Film (2020)/evil.mkv',            # a symlink to a file outside the library and the mount
    'Film (2020)/evildir/passwd',      # a directory symlink out of the library
])
def test_traversal_still_refused(tree, rel):
    with pytest.raises(ValueError):
        ms.safe_join(str(tree), rel)


def test_extra_offload_root_from_env(tree, monkeypatch, tmp_path):
    monkeypatch.setenv('SHARE_OFFLOAD_ROOTS', str(tmp_path / 'secret'))
    assert ms.safe_join(str(tree), 'Film (2020)/evil.mkv').endswith('evil.mkv')


def test_download_route_serves_offloaded_file(tree, monkeypatch):
    monkeypatch.setitem(ms.LIBRARIES, 'movies', str(tree))
    monkeypatch.setattr(ms, '_require_auth', lambda: ('admin', None))
    monkeypatch.setattr(ms, '_is_admin', lambda e: True)
    app = Flask(__name__)
    app.register_blueprint(ms.share_bp)
    c = app.test_client()
    r = c.get('/share/download/movies', query_string={'path': 'Film (2020)/Film.mkv'})
    assert r.status_code == 200
    assert r.data == b'offloaded-bytes'
    assert 'Film.mkv' in r.headers['Content-Disposition']
    r = c.get('/share/download/movies', query_string={'path': 'Film (2020)/Film.mkv'},
              headers={'Range': 'bytes=10-'})
    assert r.status_code == 206 and r.data == b'bytes'
    assert c.get('/share/download/movies', query_string={'path': 'Film (2020)/evil.mkv'}).status_code == 400
    assert c.get('/share/download/movies', query_string={'path': 'Film (2020)/dangling.mkv'}).status_code == 400


def test_library_root_symlink_target_is_still_accepted(tmp_path, monkeypatch):
    """A link whose target is the library root itself was accepted before offload support."""
    lib = tmp_path / 'movies'
    lib.mkdir()
    os.symlink(lib, lib / 'self')
    monkeypatch.delenv('TIERFS_MOUNT', raising=False)
    assert ms.safe_join(str(lib), 'self') == os.path.realpath(lib)


# ------------------------------------------------------------ token link, upload, zip

@pytest.fixture
def client(tree, tmp_path, monkeypatch):
    monkeypatch.setitem(ms.LIBRARIES, 'movies', str(tree))
    monkeypatch.setattr(ms, 'DB_PATH', str(tmp_path / 'share.db'))
    ms.init_db()
    monkeypatch.setattr(ms, '_require_auth', lambda: ('admin', None))
    monkeypatch.setattr(ms, '_is_admin', lambda e: True)
    app = Flask(__name__)
    app.register_blueprint(ms.share_bp)
    return app.test_client()


def add_link(rel):
    db = sqlite3.connect(ms.DB_PATH)
    db.execute('INSERT INTO share_links (token, library, rel_path, label, expires_at, max_downloads, created_at) '
               'VALUES (?,?,?,?,?,?,?)',
               ('tok-' + str(abs(hash(rel))), 'movies', rel, 'l',
                (datetime.utcnow() + timedelta(hours=1)).isoformat(), 0, datetime.utcnow().isoformat()))
    db.commit()
    db.close()
    return 'tok-' + str(abs(hash(rel)))


def test_token_link_serves_offloaded_file(client):
    tok = add_link('Film (2020)/Film.mkv')
    r = client.get(f'/share/dl/{tok}')
    assert r.status_code == 200 and r.data == b'offloaded-bytes'
    r = client.get(f'/share/dl/{tok}', headers={'Range': 'bytes=10-'})
    assert r.status_code == 206 and r.data == b'bytes'


def wait_zip(tok):
    for _ in range(100):
        with ms._zip_jobs_lock:
            job = dict(ms._zip_jobs.get(tok) or {})
        if job.get('status') in ('ready', 'error'):
            return job
        time.sleep(0.05)
    raise AssertionError('zip never finished')


def drop_bad_links(tree):
    for n in ('evil.mkv', 'evildir', 'dangling.mkv'):
        os.unlink(tree / 'Film (2020)' / n)


def test_folder_zip_includes_offloaded_file(client, tree):
    drop_bad_links(tree)
    tok = add_link('Film (2020)')
    client.get(f'/share/dl/{tok}')
    job = wait_zip(tok)
    assert job['status'] == 'ready', job
    with zipfile.ZipFile(job['tmp_path']) as z:
        assert z.read('Film (2020)/Film.mkv') == b'offloaded-bytes'


def test_folder_zip_fails_when_a_file_cannot_be_read(client, tree):
    """A dangling offload link (mount down) must fail the zip, not ship it without the file."""
    drop_bad_links(tree)
    os.symlink(tree.parent / 'tierfs' / 'fs' / 'gone.mkv', tree / 'Film (2020)' / 'dangling.mkv')
    tok = add_link('Film (2020)')
    client.get(f'/share/dl/{tok}')
    job = wait_zip(tok)
    assert job['status'] == 'error', job


def test_upload_of_offloaded_file_and_unreadable_folder(client, tree, monkeypatch):
    started = []
    monkeypatch.setattr(ms, 'get_friend_config', lambda e: {'host': 'h'})
    monkeypatch.setattr(ms, '_check_title_access', lambda *a: True)
    monkeypatch.setattr(ms.threading, 'Thread',
                        lambda target, args, daemon: type('T', (), {'start': lambda s: started.append(args)})())
    r = client.post('/share/upload', data={'library': 'movies', 'rel_path': 'Film (2020)/Film.mkv'})
    assert r.status_code == 302 and started
    db = sqlite3.connect(ms.DB_PATH)
    assert db.execute('select bytes_total from uploads').fetchone()[0] == len(b'offloaded-bytes')
    # perform_upload resolves the same path and lists the file to send
    sent = []
    monkeypatch.setattr(ms, '_upload_sftp', lambda cfg, files, top, uid, db: sent.append(files) or 0)
    ms.perform_upload(started[0][0], {'host': 'h'}, str(tree), 'Film (2020)/Film.mkv')
    assert sent and sent[0][0][0].endswith('Film.mkv')
    # a folder with a dangling link is refused instead of uploaded without it
    drop_bad_links(tree)
    os.symlink(tree.parent / 'tierfs' / 'fs' / 'gone.mkv', tree / 'Film (2020)' / 'dangling.mkv')
    r = client.post('/share/upload', data={'library': 'movies', 'rel_path': 'Film (2020)'})
    assert r.status_code == 503


def test_compose_gives_arr_webhook_the_tierfs_mount_env():
    """safe_join only follows an offload link into TIERFS_MOUNT, so the container needs it."""
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    with open(os.path.join(here, 'docker-compose.tiering.yml')) as fh:
        svc = yaml.safe_load(fh)['services']['arr-webhook']
    env = svc.get('environment') or {}
    if isinstance(env, list):
        env = dict(e.split('=', 1) for e in env)
    assert 'TIERFS_MOUNT' in env and 'TIERFS_MOUNT' in env['TIERFS_MOUNT']
    assert any(str(v).startswith('${TIERFS_MOUNT') for v in svc['volumes'])
