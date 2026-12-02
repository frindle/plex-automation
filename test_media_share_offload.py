"""media_share.safe_join and the download route with offloaded titles.

An offloaded library file is a symlink to a file on the tierfs mount, outside the library
root. It must download like a local file; every traversal must still be refused."""
import os

import pytest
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
