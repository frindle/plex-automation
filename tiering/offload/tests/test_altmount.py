import hashlib
import itertools
import os

import pytest

from fakes_intake import APIKEY, FakeAltMount, FakeDav, make_nzb
from tiering.offload import altmount as am

DATA = os.urandom(300_000)
MOVIE = "/movies/Movie.2020/Movie.2020.mkv"


@pytest.fixture
def dav():
    d = FakeDav({MOVIE: DATA, "/movies/Movie.2020/info.nfo": b"x"})
    yield d
    d.close()


def reader(dav, **kw):
    return am.WebDavReader(dav.url, kw.get("user", "u"), kw.get("password", "p"))


def test_read_range_uses_range_header(dav):
    r = reader(dav)
    assert r.read_range(MOVIE, 10, 100) == DATA[10:110]
    assert dav.range_requests == 1
    assert r.read_range(MOVIE, len(DATA) - 5, 100) == DATA[-5:]  # clipped at the end
    assert r.read_range(MOVIE, len(DATA) + 10, 5) == b""


def test_sha256_full_and_size(dav):
    r = reader(dav)
    assert r.sha256_full(MOVIE) == hashlib.sha256(DATA).hexdigest()
    assert r.size(MOVIE) == len(DATA)


def test_bad_password_is_auth_error_without_leaking(dav):
    r = reader(dav, password="wrong")
    with pytest.raises(am.AltMountAuthError) as e:
        r.read_range(MOVIE, 0, 10)
    assert "wrong" not in str(e.value) and "127.0.0.1" not in str(e.value)


def test_missing_file_is_error(dav):
    with pytest.raises(am.AltMountError):
        reader(dav).sha256_full("/nope.mkv")


def test_find_media_picks_largest_file_in_folder(dav):
    r = reader(dav)
    assert r.find_media("/movies/Movie.2020") == MOVIE
    assert r.find_media(MOVIE) == MOVIE


def test_find_media_prefers_the_file_of_the_wanted_size(dav):
    dav.files["/movies/Movie.2020/Other.mkv"] = os.urandom(len(DATA) * 2)  # the largest
    r = reader(dav)
    assert r.find_media("/movies/Movie.2020") == "/movies/Movie.2020/Other.mkv"
    assert r.find_media("/movies/Movie.2020", len(DATA)) == MOVIE
    assert r.find_media("/movies/Movie.2020", 12345) == "/movies/Movie.2020/Other.mkv"  # none of that size


def test_env_config(monkeypatch, dav):
    monkeypatch.setenv("TIERFS_REMOTE_BASE", dav.url)
    monkeypatch.setenv("TIERFS_REMOTE_USER", "u")
    monkeypatch.setenv("TIERFS_REMOTE_PASS", "p")
    assert am.WebDavReader().read_range(MOVIE, 0, 4) == DATA[:4]


def importer(server, dav=None, **kw):
    return am.ImportClient(server.url, kw.pop("key", APIKEY),
                           reader=reader(dav) if dav else None,
                           mount_path="/mnt/am", poll_interval=0, sleep=lambda s: None, **kw)


def test_import_polls_until_done_and_resolves_media(dav):
    s = FakeAltMount("/mnt/am/movies/Movie.2020", pending_polls=2)
    try:
        path = importer(s, dav).import_nzb(make_nzb(["a@x"]), "Movie 2020/odd name")
    finally:
        s.close()
    assert path == MOVIE
    name, body = s.uploads[0]
    assert name.endswith(".nzb") and "/" not in name
    assert b"a@x" in body
    (job,) = s.jobs.values()
    assert job["polls"] == 3


def test_import_without_reader_returns_stripped_path():
    s = FakeAltMount("/mnt/am/movies/Movie.2020/Movie.2020.mkv", pending_polls=0)
    try:
        assert importer(s).import_nzb(make_nzb(["a@x"]), "n") == MOVIE
    finally:
        s.close()


def test_import_failed():
    s = FakeAltMount("", pending_polls=0, fail=True)
    try:
        with pytest.raises(am.ImportFailed):
            importer(s).import_nzb(make_nzb(["a@x"]), "n")
    finally:
        s.close()


def test_a_history_poll_that_fails_is_asked_again_and_only_a_run_of_them_ends_the_wait():
    s = FakeAltMount("/mnt/am/movies/Movie.2020/Movie.2020.mkv", pending_polls=1)
    try:
        c = importer(s)
        real, plan = c._history, []

        def flaky(job_id):
            e = plan.pop(0) if plan else None
            if e is not None:
                raise e
            return real(job_id)
        c._history = flaky
        # AltMount drops two polls (a restart, a reset connection): the import it accepted is still waited for
        plan[:] = [am.AltMountError("request failed"), am.AltMountError("bad response")]
        assert c.import_nzb(make_nzb(["a@x"]), "n") == MOVIE
        assert len(s.uploads) == 1 and plan == []
        plan[:] = [am.AltMountError("request failed")] * am.POLL_FAILS + [None]
        with pytest.raises(am.AltMountError):
            c.import_nzb(make_nzb(["a@x"]), "n")
        assert plan == [None]  # gave up at the last of the run, not later
        plan[:] = [am.AltMountAuthError("altmount auth refused (401)"), None]
        with pytest.raises(am.AltMountAuthError):  # a refused key is never waited out
            c.import_nzb(make_nzb(["a@x"]), "n")
        assert plan == [None]
    finally:
        s.close()


def test_import_timeout():
    s = FakeAltMount("/mnt/am/x.mkv", pending_polls=10**9)
    tick = itertools.count()
    try:
        c = am.ImportClient(s.url, APIKEY, poll_interval=0, timeout=5, sleep=lambda x: None,
                            clock=lambda: next(tick))
        with pytest.raises(am.ImportTimeout):
            c.import_nzb(make_nzb(["a@x"]), "n")
    finally:
        s.close()


def test_work_that_can_wait_waits_for_an_import_no_longer_than_it_says_or_until_it_stops():
    s = FakeAltMount("/mnt/am/x.mkv", pending_polls=10**9)
    now, asked = [0.0], []
    try:
        c = am.ImportClient(s.url, APIKEY, poll_interval=1, sleep=lambda x: now.__setitem__(0, now[0] + x), clock=lambda: now[0])
        with pytest.raises(am.ImportTimeout):
            c.within(180, lambda: False).import_nzb(make_nzb(["a@x"]), "n")
        assert now[0] == 180
        with pytest.raises(am.ImportTimeout):
            c.within(180, lambda: asked.append(1) or len(asked) > 5).import_nzb(make_nzb(["a@x"]), "n")
        assert now[0] == 185
        with pytest.raises(am.ImportTimeout):
            c.import_nzb(make_nzb(["a@x"]), "n")
        assert now[0] == 185 + 1800  # everybody else waits as before
    finally:
        s.close()


@pytest.mark.parametrize("ends", ["timeout", "kill", "not taken"])
def test_an_import_that_was_left_behind_is_gone_on_with_and_made_only_once(tmp_path, ends):
    from tiering.offload import backups, state as st
    s, db = FakeAltMount("/mnt/am/x.mkv", pending_polls=3), st.open_db(tmp_path / "t.db")
    raw, late = make_nzb(["a@x"]), backups.Late(db, 1000.0)
    late.rid = "r"

    def sleep(_s):
        raise KeyboardInterrupt
    try:
        with pytest.raises((am.AltMountError, KeyboardInterrupt)):
            am.ImportClient(s.url, APIKEY if ends != "not taken" else "wrong", mount_path="/mnt/am",
                            sleep=sleep).within(0 if ends != "kill" else 9, late=late).import_nzb(raw, "n")
        assert [v[1:] for v in late.all().values()] == ([["r", 1000.0, 1000.0]] if ends != "not taken" else [])
        c = am.ImportClient(s.url, APIKEY, mount_path="/mnt/am", poll_interval=0, sleep=lambda x: None)
        path = c.within(9, late=backups.Late(db, 2000.0)).import_nzb(raw, "n")
        assert path == "/x.mkv" and len(s.uploads) == len(s.jobs) == 1 and c.job_of(path) in s.jobs and late.all() == {}
    finally:
        s.close()


def test_wrong_key_does_not_leak_key():
    s = FakeAltMount("x")
    try:
        with pytest.raises(am.AltMountAuthError) as e:
            importer(s, key="z" * 32).import_nzb(make_nzb(["a@x"]), "n")
    finally:
        s.close()
    assert "z" * 32 not in str(e.value)


def test_missing_env_raises(monkeypatch):
    monkeypatch.delenv("ALTMOUNT_URL", raising=False)
    monkeypatch.delenv("ALTMOUNT_API_KEY", raising=False)
    with pytest.raises(am.AltMountError):
        am.ImportClient()


def test_failed_import_is_removed_from_history():
    s = FakeAltMount("", pending_polls=0, fail=True, )
    s.fail_message = "no media files found"
    try:
        with pytest.raises(am.ImportFailed):
            importer(s).import_nzb(make_nzb(["a@x"]), "n")
        assert s.deleted == [next(iter(s.jobs))]
    finally:
        s.close()


def test_a_completed_import_with_no_usable_path_is_removed_from_history():
    s = FakeAltMount("", pending_polls=0)  # completed, and nothing the caller could read or remove later
    try:
        with pytest.raises(am.ImportFailed):
            importer(s).import_nzb(make_nzb(["a@x"]), "n")
        assert s.deleted == [next(iter(s.jobs))]
    finally:
        s.close()


def test_a_completed_import_whose_folder_could_not_be_listed_is_kept():
    s = FakeAltMount("/mnt/am/movies/Movie.2020", pending_polls=0)

    class Down:
        def find_media(self, path, want_size=None):
            raise am.AltMountError("webdav down")  # says nothing about the import: a row may read that path
    try:
        c = am.ImportClient(s.url, APIKEY, reader=Down(), mount_path="/mnt/am", poll_interval=0, sleep=lambda x: None)
        with pytest.raises(am.AltMountError):
            c.import_nzb(make_nzb(["a@x"]), "n")
        assert s.deleted == []
    finally:
        s.close()


def test_failed_removal_still_raises_import_failed():
    s = FakeAltMount("", pending_polls=0, fail=True)
    s.fail_message, s.refuse_delete = "no media files found", True
    try:
        with pytest.raises(am.ImportFailed):
            importer(s).import_nzb(make_nzb(["a@x"]), "n")
        assert len(s.deleted) == 1
    finally:
        s.close()


def test_timed_out_import_is_not_removed():
    s = FakeAltMount("/mnt/am/x.mkv", pending_polls=10**9)
    tick = itertools.count()
    try:
        c = am.ImportClient(s.url, APIKEY, poll_interval=0, timeout=5, sleep=lambda x: None,
                            clock=lambda: next(tick))
        with pytest.raises(am.ImportTimeout):
            c.import_nzb(make_nzb(["a@x"]), "n")
        assert s.deleted == []
    finally:
        s.close()


BAD_VOLUME = 'failed to iterate RAR archive "x.part01.rar": rardecode: bad volume number'


def _retry_rig(fix):
    bad, good = make_nzb(["a@x"]), make_nzb(["b@x"])
    s = FakeAltMount("/mnt/am/x.mkv", pending_polls=0)
    s.fail_by_nzb[bad] = BAD_VOLUME
    return s, bad, good, importer(s, fix_nzb=fix)


def test_rar_unreadable_import_is_retried_once_with_the_volumes_in_header_order():
    s, bad, good, c = _retry_rig(None)
    calls = []

    def fix(raw):
        calls.append(raw)
        return good, {"changed": True, "volumes": 2}
    try:
        c._fix = fix
        assert c.import_nzb(bad, "n") == "/x.mkv"
        assert calls == [bad] and len(s.uploads) == 2
    finally:
        s.close()


def test_rar_unreadable_import_is_not_retried_when_the_fix_changes_nothing_or_fails():
    for fix in (lambda raw: (raw, {"changed": False}), lambda raw: 1 / 0, None):
        s, bad, good, c = _retry_rig(fix)
        try:
            with pytest.raises(am.ImportFailed) as e:
                c.import_nzb(bad, "n")
            assert e.value.reason == "rar_unreadable" and len(s.uploads) == 1
        finally:
            s.close()


def test_other_failures_are_never_retried():
    s = FakeAltMount("", pending_polls=0, fail=True)
    s.fail_message = "no media files found"
    try:
        c = importer(s, fix_nzb=lambda raw: (b"x", {"changed": True}))
        with pytest.raises(am.ImportFailed):
            c.import_nzb(make_nzb(["a@x"]), "n")
        assert len(s.uploads) == 1
    finally:
        s.close()


def test_the_relabelled_nzb_is_kept_and_imported_first_the_next_time(tmp_path):
    s, bad, good, c = _retry_rig(None)
    try:
        c._fix, c._fixed_dir = (lambda raw: (good, {"changed": True})), str(tmp_path / "fixed")
        assert c.import_nzb(bad, "n") == "/x.mkv" and len(s.uploads) == 2
        assert c.import_nzb(bad, "n") == "/x.mkv" and len(s.uploads) == 3  # one upload: the failed first is not made again
    finally:
        s.close()


def test_the_kept_relabelled_nzbs_are_pruned_after_a_month(tmp_path):
    import os
    import time
    s, bad, good, c = _retry_rig(None)
    try:
        d = tmp_path / "fixed"
        d.mkdir()
        (d / "old.nzb").write_bytes(b"x")
        os.utime(d / "old.nzb", (time.time() - 40 * 86400,) * 2)
        c._fix, c._fixed_dir = (lambda raw: (good, {"changed": True})), str(d)
        c.import_nzb(bad, "n")
        assert sorted(p.name.endswith(".nzb") for p in d.iterdir()) == [True] and not (d / "old.nzb").exists()
    finally:
        s.close()
