"""Born-offloaded import (offload.born): the NZB checks, the import with no old row, the deferred
hash and the rollback of a failed probe. The substitute's fakes (test_substitute.world) stand in
for AltMount and the providers; the stub, manifest, row and library link are real."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_substitute as TS  # noqa: E402
import test_substitute_real_path as RP  # noqa: E402

_forget_lazy_imports = RP._forget_lazy_imports

REMOTE = "/new/Born.2000.Remux.mkv"
MOVIE = {"id": 7, "title": "Movie", "year": 2000, "imdbId": "tt1", "path": "/movies/Movie (2000)"}


def nzb(*names):
    files = "".join(f'<file subject="x &quot;{n}&quot; yEnc (1/2)"><segments>'
                    f'<segment bytes="10" number="1">{n}@a</segment></segments></file>' for n in names)
    return f'<?xml version="1.0"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">{files}</nzb>'.encode()


GOOD = nzb("Movie.2000.2160p.Remux.mkv", "Movie.2000.2160p.Remux.par2")


class Radarr:
    def get(self, path):
        assert path == "/api/v3/movie/7"
        return MOVIE


def born_world(tmp_path, monkeypatch, raw=GOOD, stat="ok", blockers=None, **kw):
    from offload import stitch
    w = TS.world(tmp_path, monkeypatch, **kw)
    w.stat[raw] = stat
    w.importer.remote = REMOTE
    w.reader.files[REMOTE] = TS.DATA
    w.notified = []
    w.deps.notify = lambda row, share: w.notified.append((row["id"], share))
    monkeypatch.setattr(stitch, "rebuild_blockers", lambda p: blockers)
    w.pairs = [("/movies", str(tmp_path / "lib"))]
    w.movie = {**MOVIE, "path": "/movies"}  # the share folder is the test's lib dir
    w.raw = raw
    return w


def run(w, apply=True):
    from offload import born
    return born.born_import(w.db, w.raw, "Movie.2000.2160p.Remux", w.movie, w.pairs, w.deps, apply=apply)


def nothing_left(w):
    assert os.listdir(w.tmp / "stubs") == ["aaaaaaaaaaaaaaaa.mkv"]
    assert os.listdir(w.tmp / "man") == []
    assert os.listdir(w.tmp / "lib") == ["Movie.mkv"]  # the old row's link only
    assert w.db.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
    assert not w.notified


def test_dry_run_checks_and_changes_nothing(tmp_path, monkeypatch):
    w = born_world(tmp_path, monkeypatch)
    r = run(w, apply=False)
    assert r.ok and r.reason.startswith("would import")
    assert not w.importer.calls
    nothing_left(w)


def test_a_movie_that_already_has_a_file_is_refused(tmp_path, monkeypatch):
    w = born_world(tmp_path, monkeypatch)
    w.movie["hasFile"] = True
    r = run(w)
    assert not r.ok and r.reason == "the movie already has a file"
    assert not w.importer.calls
    nothing_left(w)


def test_dry_run_from_the_command_line(tmp_path, monkeypatch, caplog):
    from offload import born
    w = born_world(tmp_path, monkeypatch)
    h = RP.hand(tmp_path, monkeypatch, w)
    h.env["TIERING_ARR_PATH_MAP"] = f"/movies={tmp_path / 'lib'}"
    p = tmp_path / "Movie.nzb"
    p.write_bytes(GOOD)
    with caplog.at_level("INFO"):
        rc = born.main(["--nzb", str(p), "--movie-id", "7", "--dry-run"], env=h.env, deps=w.deps,
                       radarrs=[Radarr()])
    assert rc == 0 and "dry run: would import" in caplog.text
    assert not w.importer.calls


@pytest.mark.parametrize("raw,why", [
    (nzb("a.mkv", "b.mkv"), "2 posted files"),
    (nzb("Movie.part01.rar", "Movie.part02.rar"), "RAR"),
    (nzb("Movie.r00"), "RAR"),
    (nzb("Movie.7z.001"), "RAR"),
    (nzb("Movie.zip"), "RAR"),
    (nzb("Movie.mp4"), "not .mkv"),
    (nzb("Movie.par2"), "0 posted files"),
    (b"not xml", "not an NZB"),
])
def test_nzb_rejects(tmp_path, monkeypatch, raw, why):
    w = born_world(tmp_path, monkeypatch, raw=raw)
    r = run(w)
    assert not r.ok and why in r.reason and r.reason.startswith("rejected")
    assert not w.importer.calls  # nothing was fetched
    nothing_left(w)


def test_an_article_that_is_gone_rejects_before_any_import(tmp_path, monkeypatch):
    w = born_world(tmp_path, monkeypatch, stat="missing")
    r = run(w)
    assert not r.ok and "articles missing" in r.reason and not w.importer.calls
    nothing_left(w)


def test_an_imported_file_that_is_not_mkv_is_discarded(tmp_path, monkeypatch):
    w = born_world(tmp_path, monkeypatch)
    w.importer.remote = "/new/Born.mp4"
    w.reader.files["/new/Born.mp4"] = TS.DATA
    r = run(w)
    assert not r.ok and "not .mkv" in r.reason
    nothing_left(w)


def test_import_makes_a_born_row_and_defers_its_hash(tmp_path, monkeypatch):
    w = born_world(tmp_path, monkeypatch)
    r = run(w)
    assert r.ok, r.reason
    new = w.db.execute("SELECT id FROM files WHERE id!='aaaaaaaaaaaaaaaa'").fetchall()
    assert len(new) == 1
    row = w.st.get(w.db, new[0][0])
    share = str(tmp_path / "lib" / "Born.2000.Remux.mkv")
    assert row["state"] == "offloaded" and row["kind"] == "movie" and row["imdb_id"] == "tt1"
    assert row["lib_path"] == share and os.path.islink(share)
    m = TS.man(w, row["id"])
    assert m["born"] is True and m["pending"] is True
    assert os.stat(row["stub_path"]).st_blocks * 512 < TS.SIZE  # a hole, not the file
    assert not w.bg  # no hash build was started
    assert w.notified == [(row["id"], row["lib_path"])]  # Radarr is asked to rescan
    assert [e["kind"] for e in w.st.events(w.db, row["id"])].count("born") == 1


def test_a_failed_probe_discards_the_import(tmp_path, monkeypatch):
    w = born_world(tmp_path, monkeypatch, blockers="video codec V_MPEG2")
    r = run(w)
    assert not r.ok and "video codec V_MPEG2" in r.reason
    nothing_left(w)


def _born_row(tmp_path, monkeypatch):
    w = born_world(tmp_path, monkeypatch)
    assert run(w).ok
    h = RP.hand(tmp_path, monkeypatch, w)
    w.deps.spawn = w.bg.append
    row = w.st.get(w.db, w.db.execute("SELECT id FROM files WHERE id!='aaaaaaaaaaaaaaaa'").fetchone()[0])
    return w, h, row


def test_the_runner_skips_a_born_rows_hash_unless_asked(tmp_path, monkeypatch):
    w, h, row = _born_row(tmp_path, monkeypatch)
    monkeypatch.delenv("TIERING_BORN_HASH", raising=False)
    n = len(w.reader.reads)
    run_ = h.runner.Runner(h.runner.Config.from_env(h.env), h.deps)
    run_._resume_hashes()
    run_.join()
    assert len(w.reader.reads) == n and not run_.hash_resumed
    assert TS.man(w, row["id"])["pending"] is True
    monkeypatch.setenv("TIERING_BORN_HASH", "1")
    run_._resume_hashes()
    run_.join()
    assert "pending" not in TS.man(w, row["id"]) and w.st.get(w.db, row["id"])["sha256"]
