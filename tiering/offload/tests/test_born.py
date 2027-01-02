"""Born-offloaded import (offload.born): the NZB checks, the import with no old row, the deferred
hash and the rollback of a failed probe. The substitute's fakes (test_substitute.world) stand in
for AltMount and the providers; the stub, manifest, row and library link are real."""
import contextlib
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import time  # noqa: E402

import pytest  # noqa: E402
import test_substitute_round2 as R2  # noqa: E402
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


def born_world(tmp_path, monkeypatch, raw=GOOD, stat="ok", blockers=None, base=TS.world, **kw):
    from offload import stitch
    w = base(tmp_path, monkeypatch, **kw)
    w.stat[raw] = stat
    w.importer.remote = REMOTE
    w.reader.files[REMOTE] = TS.DATA
    w.notified = []
    w.deps.notify = lambda row, share: w.notified.append((row["id"], share))
    w.checked = []
    monkeypatch.setattr(stitch, "rebuild_blockers", lambda p, **kw: w.checked.append((type(p).__name__, kw)) or blockers)
    w.pairs = [("/movies", str(tmp_path / "lib"))]
    w.movie = {**MOVIE, "path": "/movies"}  # the share folder is the test's lib dir
    w.raw = raw
    return w


def run(w, apply=True, title="Movie.2000.2160p.Remux"):
    from offload import born
    return born.born_import(w.db, w.raw, title, w.movie, w.pairs, w.deps, apply=apply)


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
    (nzb("Movie.part01.rar", "Movie.part02.rar", "Movie.mkv"), "RAR parts with other files"),
    (nzb("Movie.7z.001"), "7z, zip"),
    (nzb("Movie.7z"), "7z, zip"),
    (nzb("Movie.zip"), "7z, zip"),
    (nzb("Movie.001", "Movie.002"), "7z, zip"),
    (nzb("a.mkv", "a.sample.mkv", "b.mkv"), "2 posted files"),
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


@pytest.mark.parametrize("raw", [
    nzb("Movie.part01.rar", "Movie.part02.rar", "Movie.par2"),
    nzb("Movie.rar", "Movie.r00", "Movie.r01"),
    nzb("Movie.part01.rar", "Movie.nfo", "Movie.srr", "Movie.sfv"),
    nzb("Movie.mkv", "Movie.nfo", "Sample-Movie.mkv"),
    nzb("d41d8cd98f00b204e9800998ecf8427e"),
])
def test_nzb_accepts(raw):
    from offload import born
    assert born.reject(raw) is None


RARS = nzb("Movie.part01.rar", "Movie.part02.rar")


def test_a_passworded_rar_set_is_rejected_before_stat(tmp_path, monkeypatch):
    w = born_world(tmp_path, monkeypatch, raw=RARS)
    w.deps.peek = lambda raw: "encrypted"
    w.deps.stat_raw = lambda raw: pytest.fail("stat_raw called")
    r = run(w)
    assert not r.ok and r.reason == "rejected: passworded RAR"
    assert not w.importer.calls


@pytest.mark.parametrize("word", ["unknown", "clear"])
def test_an_unpeeked_rar_set_goes_on(tmp_path, monkeypatch, word):
    w = born_world(tmp_path, monkeypatch, raw=RARS)
    w.deps.peek = lambda raw: word
    r = run(w, apply=False)
    assert r.ok and r.reason.startswith("would import")


def test_an_mkv_is_not_peeked(tmp_path, monkeypatch):
    w = born_world(tmp_path, monkeypatch)
    w.deps.peek = lambda raw: pytest.fail("peeked")
    assert run(w, apply=False).ok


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


def test_import_of_a_film_that_has_no_file_yet_goes_to_the_disk_its_folder_is_on(tmp_path, monkeypatch):
    # as on the server: the share path is mapped onto disks, and nothing is in the folder (12-31: every such import was refused)
    w = born_world(tmp_path, monkeypatch)
    w.deps.path_map = [("/share", str(tmp_path / "lib")), ("/share", str(tmp_path / "disk9"))]
    w.pairs = [("/movies", "/share")]  # Radarr's path to the share path
    r = run(w)
    assert r.ok, r.reason
    (nid,), = w.db.execute("SELECT id FROM files WHERE id!='aaaaaaaaaaaaaaaa'").fetchall()
    assert w.st.get(w.db, nid)["lib_path"] == "/share/Born.2000.Remux.mkv"
    assert os.path.islink(tmp_path / "lib" / "Born.2000.Remux.mkv") and not (tmp_path / "disk9").exists()


@pytest.mark.parametrize("probed,frac,play_ms", [({"duration_s": 7200.0}, 1 / 6, 7200000), ({}, 0.20, None)])
def test_a_born_head_is_the_smaller_of_twenty_minutes_and_twenty_percent_of_the_new_files_play(
        tmp_path, monkeypatch, probed, frac, play_ms):
    from offload import ops
    w = born_world(tmp_path, monkeypatch)
    w.deps.probe = lambda head: probed
    assert run(w).ok
    row = w.st.get(w.db, w.db.execute("SELECT id FROM files WHERE id!='aaaaaaaaaaaaaaaa'").fetchone()[0])
    assert row["head_len"] == ops.plan_layout("x", TS.SIZE, frac).head_len
    assert row["play_ms"] == play_ms


def test_a_failed_probe_discards_the_import(tmp_path, monkeypatch):
    w = born_world(tmp_path, monkeypatch, blockers="video codec V_MPEG2")
    r = run(w)
    assert not r.ok and "video codec V_MPEG2" in r.reason
    nothing_left(w)


def test_a_release_no_rebuild_can_fill_is_refused_before_its_head_is_fetched(tmp_path, monkeypatch):
    w = born_world(tmp_path, monkeypatch, blockers="a full enhancement layer")
    r = run(w)
    assert r.reason == "cannot be rebuilt from another release (a full enhancement layer)"  # the final words, not a read fault's
    assert w.checked == [("RangeFile", {})] and w.reader.reads == []
    nothing_left(w)


def test_the_stub_is_judged_without_the_middle_it_never_had(tmp_path, monkeypatch):
    w = born_world(tmp_path, monkeypatch)
    assert run(w).ok
    assert w.checked == [("RangeFile", {}), ("str", {"middle": False})]


def test_a_shutdown_during_that_check_is_deferred_not_a_failed_try(tmp_path, monkeypatch):
    from offload import stitch, substitute
    w = born_world(tmp_path, monkeypatch)

    def stopped(p, **kw):
        substitute.STOP.set()
        try:
            p.read(1)
        except substitute._Stopping:
            return "not Matroska stitch can read"
    monkeypatch.setattr(stitch, "rebuild_blockers", stopped)
    try:
        assert run(w).reason == substitute.STOPPED
    finally:
        substitute.STOP.clear()
    nothing_left(w)


def test_a_failed_read_during_that_check_is_no_verdict_on_the_release(tmp_path, monkeypatch):
    from offload import stitch
    w = born_world(tmp_path, monkeypatch)

    def gone(*_a):
        raise OSError("away")

    def blind(p, **kw):
        monkeypatch.setattr(w.reader, "read_range", gone)
        try:
            p.read(1)
        except OSError:
            return "not Matroska stitch can read"
    monkeypatch.setattr(stitch, "rebuild_blockers", blind)
    r = run(w)
    assert r.reason == "the new release cannot be imported or read (OSError: away)"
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


# ---- an upgrade of the movie's own file: the ordinary swap, no hash, held for the grace days

OLD = "aaaaaaaaaaaaaaaa"


def has_file(w, path="/movies/Movie.mkv"):
    w.movie.update(hasFile=True, movieFile={"path": path})


def upgraded(tmp_path, monkeypatch, **kw):
    w = born_world(tmp_path, monkeypatch, **kw)
    has_file(w)
    w.deps.spawn = w.bg.append
    return w


def swapped_ago(w, nid, days):
    u = w.sub.undo_all(w.db)[nid]
    w.sub._put(w.db, w.sub.UNDO_KEY, nid, {**u, "swapped": time.time() - days * 86400})
    with w.db:  # the orphan cleanup's own clock must not be what holds it
        w.db.execute("UPDATE files SET updated_ts=? WHERE id=?", (time.time() - days * 86400, OLD))


def test_upgrade_of_an_offloaded_row_is_held_for_the_grace_days(tmp_path, monkeypatch):
    monkeypatch.delenv("TIERING_BORN_HASH", raising=False)
    w = upgraded(tmp_path, monkeypatch)
    r = run(w)
    assert r.ok and r.reason == f"upgraded {OLD}", r.reason
    nid = w.st.by_path(w.db, str(tmp_path / "lib" / "Movie.mkv"))["id"]
    assert nid != OLD and w.st.get(w.db, OLD)["state"] == "failed"
    assert os.path.basename(os.readlink(w.lib)) == f"{nid}.mkv"
    assert not w.bg and "sha256" in w.st.get(w.db, nid) and not w.st.get(w.db, nid)["sha256"]
    m = TS.man(w, nid)
    assert m["born"] is True and m["pending"] is True
    u = w.sub.undo_all(w.db)[nid]
    assert u["nohash"] is True and u["swapped"] > 0
    w.sub._del(w.db, w.sub.ARR_KEY, nid)  # the arr took the new file
    assert w.sub.original_held(w.db, OLD) is True
    swapped_ago(w, nid, 3)
    assert w.sub.original_held(w.db, OLD) is True
    swapped_ago(w, nid, 8)
    assert w.sub.original_held(w.db, OLD) is False


def test_swap_original_names_the_original_of_an_undo_record_even_when_proven(tmp_path, monkeypatch):
    w = upgraded(tmp_path, monkeypatch)
    assert run(w).ok
    assert w.sub.swap_original(w.db, OLD) is True
    assert w.sub.swap_original(w.db, "bbbbbbbbbbbbbbbb") is False
    nid = w.st.by_path(w.db, str(tmp_path / "lib" / "Movie.mkv"))["id"]
    swapped_ago(w, nid, 30)
    w.sub._del(w.db, w.sub.ARR_KEY, nid)
    assert w.sub.original_held(w.db, OLD) is False and w.sub.swap_original(w.db, OLD) is True


def test_the_arr_not_taking_an_upgrade_keeps_the_original_past_the_grace_days(tmp_path, monkeypatch):
    w = upgraded(tmp_path, monkeypatch)
    assert run(w).ok
    nid = w.st.by_path(w.db, str(tmp_path / "lib" / "Movie.mkv"))["id"]
    swapped_ago(w, nid, 30)
    w.sub._put(w.db, w.sub.ARR_KEY, nid, {"since": 1})
    assert w.sub.original_held(w.db, OLD) is True


def test_upgrade_of_a_local_row_keeps_the_hold_until_the_grace_days(tmp_path, monkeypatch):
    w = upgraded(tmp_path, monkeypatch, base=R2.local_world)
    assert run(w).ok
    nid = w.st.by_path(w.db, str(tmp_path / "lib" / "Movie.mkv"))["id"]
    assert not w.bg and not w.st.get(w.db, nid)["sha256"]
    assert os.stat(w.held).st_ino == w.ino
    w.sub._del(w.db, w.sub.ARR_KEY, nid)
    swapped_ago(w, nid, 3)
    assert w.sub.prune_holds(w.db, w.deps) == 0 and os.path.lexists(w.held)
    swapped_ago(w, nid, 8)
    assert w.sub.prune_holds(w.db, w.deps) == 1
    assert not os.path.lexists(w.held) and nid not in w.sub.undo_all(w.db)


def test_born_hash_setting_turns_the_upgrade_back_into_a_hashed_swap(tmp_path, monkeypatch):
    monkeypatch.setenv("TIERING_BORN_HASH", "1")
    w = upgraded(tmp_path, monkeypatch)
    assert run(w).ok
    nid = w.st.by_path(w.db, str(tmp_path / "lib" / "Movie.mkv"))["id"]
    assert len(w.bg) == 1 and "born" not in TS.man(w, nid)
    assert not w.sub.undo_all(w.db)[nid].get("nohash")


@pytest.mark.parametrize("born_hash", [None, "1"])
def test_an_upgrade_is_not_refused_by_the_written_head_check(tmp_path, monkeypatch, born_hash):
    # 12-22 review: the stub head probe (same_cut, class_kept) refused every upgrade of another quality and
    # marked its release bad; an upgrade is meant to differ from the old file
    if born_hash:
        monkeypatch.setenv("TIERING_BORN_HASH", born_hash)
    else:
        monkeypatch.delenv("TIERING_BORN_HASH", raising=False)
    w = upgraded(tmp_path, monkeypatch)
    w.deps.probe = lambda head: {"duration_s": 7200.0, "height": 2160, "audio_tracks": [{"lang": "eng", "channels": 6}]}
    monkeypatch.setattr(w.sub, "same_cut", lambda *a, **k: "another cut: test")
    r = run(w)
    assert r.ok and r.reason == f"upgraded {OLD}", r.reason
    assert w.sub.bad_releases(w.db, OLD) == []


def test_a_movie_whose_file_is_not_a_row_is_refused(tmp_path, monkeypatch):
    w = upgraded(tmp_path, monkeypatch)
    has_file(w, "/movies/Other.mkv")
    r = run(w)
    assert not r.ok and r.reason == "the movie's file is not a tiering row"
    assert not w.importer.calls
    nothing_left(w)


def test_a_row_in_another_state_is_refused(tmp_path, monkeypatch):
    w = upgraded(tmp_path, monkeypatch)
    with w.db:
        w.db.execute("UPDATE files SET state='promoting' WHERE id=?", (OLD,))
    r = run(w)
    assert not r.ok and "promoting" in r.reason and not w.importer.calls


def test_dry_run_of_an_upgrade_changes_nothing(tmp_path, monkeypatch):
    w = upgraded(tmp_path, monkeypatch)
    r = run(w, apply=False)
    assert r.ok and r.reason.startswith(f"would upgrade {OLD}")
    assert not w.importer.calls and not w.sub.undo_all(w.db)
    nothing_left(w)


def test_a_failed_probe_leaves_the_upgraded_file_alone(tmp_path, monkeypatch):
    w = upgraded(tmp_path, monkeypatch, blockers="video codec V_MPEG2")
    r = run(w)
    assert not r.ok and "video codec V_MPEG2" in r.reason
    assert os.path.basename(os.readlink(w.lib)) == f"{OLD}.mkv" and not w.sub.undo_all(w.db)
    assert w.st.get(w.db, OLD)["state"] == "offloaded"


def test_radarr_option_picks_the_instance(tmp_path, monkeypatch, caplog):
    from offload import born
    w = born_world(tmp_path, monkeypatch)
    h = RP.hand(tmp_path, monkeypatch, w)
    h.env["TIERING_ARR_PATH_MAP"] = f"/movies={tmp_path / 'lib'}"
    p = tmp_path / "Movie.nzb"
    p.write_bytes(GOOD)

    class Named:
        def __init__(self, title, asked):
            self.title, self.asked = title, asked

        def get(self, path):
            self.asked.append(self.title)
            return {**MOVIE, "title": self.title, "path": "/movies"}

    asked = []
    two = [Named("First", asked), Named("Second", asked)]
    args = ["--nzb", str(p), "--movie-id", "7", "--dry-run"]
    with caplog.at_level("INFO"):
        assert born.main(args + ["--radarr", "1"], env=h.env, deps=w.deps, radarrs=two) == 0
        assert asked == ["Second"]
        assert born.main(args + ["--radarr", "2"], env=h.env, deps=w.deps, radarrs=two) == 2
    assert "--radarr 2: 2 Radarr" in caplog.text and asked == ["Second"]


# ---- the moviefile's quality, set after a good import

REL = {"quality": {"quality": {"id": 30, "name": "Remux-1080p"}, "revision": {"version": 1}},
       "releaseGroup": "GRP", "edition": ""}


class QRadarr:
    def __init__(self, statuses=("queued", "completed"), put_error=None):
        self.statuses, self.put_error = list(statuses), put_error
        self.posts, self.puts = [], []

    def get(self, path):
        if path == "/api/v3/movie/7":
            return {**MOVIE, "path": "/movies", "movieFile": {"id": 11}}
        if path == "/api/v3/command/5":
            return {"status": self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]}
        assert path == "/api/v3/moviefile/11", path
        return {"id": 11, "edition": "x", "quality": "old"}

    def post(self, path, body):
        self.posts.append((path, body))
        return {"id": 5}

    def put(self, path, body):
        if self.put_error:
            raise self.put_error
        self.puts.append((path, body))


def qmain(tmp_path, monkeypatch, radarr, *extra, sidecar=REL, dry=False):
    import json
    from offload import born
    w = born_world(tmp_path, monkeypatch)
    h = RP.hand(tmp_path, monkeypatch, w)
    h.env["TIERING_ARR_PATH_MAP"] = f"/movies={tmp_path / 'lib'}"
    p = tmp_path / "Movie.nzb"
    p.write_bytes(GOOD)
    if sidecar is not None:
        (tmp_path / "Movie.json").write_text(json.dumps(sidecar))
    naps = []
    args = ["--nzb", str(p), "--movie-id", "7", *extra] + (["--dry-run"] if dry else [])
    clock = iter(range(0, 100000, 5))
    rc = born.main(args, env=h.env, deps=w.deps, radarrs=[radarr], sleep=naps.append,
                   clock=lambda: next(clock))
    return rc, w, naps


def test_quality_is_set_after_our_own_rescan_completes(tmp_path, monkeypatch):
    r = QRadarr()
    rc, w, naps = qmain(tmp_path, monkeypatch, r)
    assert rc == 0 and w.importer.calls
    assert r.posts == [("/api/v3/command", {"name": "RescanMovie", "movieId": 7})] and naps == [5.0]
    (path, body), = r.puts
    assert path == "/api/v3/moviefile/11" and body["quality"] == REL["quality"]
    assert body["releaseGroup"] == "GRP" and body["edition"] == "x"  # empty values are not applied


def test_the_row_takes_the_releases_own_name_not_the_nzb_files(tmp_path, monkeypatch):
    # a batch saves the NZB under its own key; the name every quality check reads is in the release file
    name = "Movie.2000.2160p.UHD.BluRay.Remux.HEVC-GRP"
    rc, w, _ = qmain(tmp_path, monkeypatch, QRadarr(), sidecar={**REL, "sceneName": name})
    assert rc == 0 and w.importer.calls[0][1] == name
    assert [r[0] for r in w.db.execute("SELECT release_name FROM files WHERE id != ?", (OLD,))] == [name]


def test_a_release_file_without_a_name_keeps_the_nzb_files_name(tmp_path, monkeypatch):
    rc, w, _ = qmain(tmp_path, monkeypatch, QRadarr(), sidecar={**REL, "sceneName": " "})
    assert rc == 0 and w.importer.calls[0][1] == "Movie"


def test_no_sidecar_sets_nothing(tmp_path, monkeypatch, caplog):
    r = QRadarr()
    rc, w, _ = qmain(tmp_path, monkeypatch, r, sidecar=None)
    assert rc == 0 and w.importer.calls and not r.posts and not r.puts
    assert "quality not set" in caplog.text


@pytest.mark.parametrize("kw", [{"statuses": ["failed"]}, {"statuses": ["queued"]},
                                {"put_error": "ArrError"}])
def test_a_failed_quality_step_returns_3_and_keeps_the_import(tmp_path, monkeypatch, kw):
    from offload import register
    if kw.get("put_error"):
        kw = {"put_error": register.ArrError("arr status 500")}
    rc, w, _ = qmain(tmp_path, monkeypatch, QRadarr(**kw))
    assert rc == 3 and len(w.importer.calls) == 1
    assert w.db.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 2


def test_quality_only_sets_the_quality_without_a_second_import(tmp_path, monkeypatch):
    r = QRadarr()
    rc, w, _ = qmain(tmp_path, monkeypatch, r, "--quality-only")
    assert rc == 0 and not w.importer.calls and len(r.puts) == 1


def test_dry_run_does_not_rescan_or_put(tmp_path, monkeypatch):
    r = QRadarr()
    rc, w, _ = qmain(tmp_path, monkeypatch, r, dry=True)
    assert rc == 0 and not r.posts and not r.puts


def test_release_json_overrides_the_sidecar(tmp_path, monkeypatch):
    import json
    other = {"quality": {"quality": {"id": 7, "name": "Bluray-1080p"}}}
    (tmp_path / "other.json").write_text(json.dumps(other))
    r = QRadarr()
    rc, _, _ = qmain(tmp_path, monkeypatch, r, "--release-json", str(tmp_path / "other.json"))
    assert rc == 0 and r.puts[0][1]["quality"] == other["quality"]


def test_pending_manifest_carries_cue_gap(tmp_path, monkeypatch):
    from offload import stitch
    w = born_world(tmp_path, monkeypatch)
    monkeypatch.setattr(stitch, "cue_keys", lambda stub, head, chunk, end: {"cue_gap": 4321, "cue_next": "AQI="})
    assert run(w).ok
    new = w.db.execute("SELECT id FROM files WHERE id!='aaaaaaaaaaaaaaaa'").fetchall()
    got = TS.man(w, new[0][0])
    assert (got["cue_gap"], got["cue_next"]) == (4321, "AQI=")


# ---- an episode of a show with the tag 2160p in Sonarr (--episode-id)

OURS = {"duration_s": 3000.0, "res": 1080, "vcodec": "hevc", "hdr": ["pq"], "audio": ["eng"], "subs": ["eng", "spa"],
        "subs_forced": ["spa"], "audio_tracks": [{"lang": "eng", "channels": 6, "objects": True}]}
UHD = {**OURS, "duration_s": 3004.0, "res": 2160, "hdr": ["pq", "dv"], "subs": ["eng"], "subs_forced": []}


class Sonarr(QRadarr):
    """Episode 7 of show 3; its file 11 is the library file of the test's row."""
    def __init__(self, tags=(5,), file=11, other=12, **kw):
        super().__init__(**kw)
        self.tags, self.file, self.other = list(tags), file, other

    def get(self, path, **q):
        f = {"episodeFileId": self.file, **({"episodeFile": {"id": self.file, "path": "/movies/Movie.mkv"}} if self.file else {})}
        got = {"/api/v3/episode/7": {"id": 7, "seriesId": 3, "seasonNumber": 2, **f},
               "/api/v3/series/3": {"id": 3, "path": "/movies", "tags": self.tags},
               "/api/v3/tag": [{"id": 4, "label": "other"}, {"id": 5, "label": "2160P"}],
               "/api/v3/episode": [{"id": 7, "episodeFileId": self.file}, {"id": 8, "episodeFileId": self.other}],
               "/api/v3/episodefile/11": {"id": 11, "quality": "old"}}
        return got[path] if path in got else super().get(path)


def episode(tmp_path, monkeypatch, sonarr, *extra, new=UHD, proven=None, sound=None, base=R2.local_world, name="Show.S02E07.2160p-GRP"):
    import json
    from offload import born, classgate, switch_live
    w = born_world(tmp_path, monkeypatch, base=base)
    h = RP.hand(tmp_path, monkeypatch, w)
    h.env["TIERING_ARR_PATH_MAP"] = f"/movies={tmp_path / 'lib'}"
    with w.db:
        w.db.execute("UPDATE files SET kind='episode', play_ms=3000000")
    w.deps.probe = lambda b: new if b and TS.DATA.startswith(b[:9]) else OURS
    monkeypatch.setattr(classgate, "file_why", lambda stub: proven)
    monkeypatch.setattr(switch_live, "default_map", lambda *a: sound or {"ok": True, "new_s": 304.0, "why": "ok"})
    (tmp_path / "e.nzb").write_bytes(GOOD)
    (tmp_path / "e.json").write_text(json.dumps({**REL, "sceneName": name}))
    rc = born.main(["--nzb", str(tmp_path / "e.nzb"), "--sonarr", "0", "--episode-id", "7", *extra], env=h.env, deps=w.deps,
                   radarrs=[sonarr], sleep=lambda s: None)
    return rc, w


def ours_untouched(w):
    assert os.listdir(w.tmp / "lib") in (["Movie.mkv"], ["Movie.mkv", "Movie.en.srt"], ["Movie.en.srt", "Movie.mkv"])
    assert open(w.lib, "rb").read() == b"the local original" and w.st.get(w.db, OLD)["state"] == "whole"
    assert os.listdir(w.tmp / "stubs") == [] and os.listdir(w.tmp / "man") == [] and not w.sub.undo_all(w.db)


@pytest.mark.parametrize("base", [R2.local_world, TS.world])
def test_an_episode_is_replaced_and_sonarr_gets_the_quality(tmp_path, monkeypatch, base):
    s = Sonarr()
    rc, w = episode(tmp_path, monkeypatch, s, base=base)
    new = TS.new_row(w)
    assert rc == 0 and new["id"] != OLD and new["kind"] == "episode" and new["release_name"] == "Show.S02E07.2160p-GRP"
    assert s.posts == [("/api/v3/command", {"name": "RescanSeries", "seriesId": 3})]
    (path, body), = s.puts
    assert path == "/api/v3/episodefile/11" and body["quality"] == REL["quality"]


@pytest.mark.parametrize("new,why", [
    ({"vcodec": "av1"}, "not HEVC 2160"),
    ({"res": 1080}, "not HEVC 2160"),
    ({"audio": ["fra", "eng"], "audio_tracks": [{"lang": "fra", "channels": 6}, *OURS["audio_tracks"]]}, "not English 5.1"),
    ({"audio_tracks": [{"lang": "eng", "channels": 2, "objects": True}]}, "not English 5.1"),
    ({"audio_tracks": [{"lang": "eng", "channels": 8}]}, "lacks the Atmos"),
    ({"hdr": ["dv"]}, "lacks the HDR10"),
    ({"duration_s": 2900.0}, "another cut"),
    ({"subs": []}, "fewer subtitle tracks"),
])
def test_an_episode_release_that_is_not_better_is_refused_on_its_first_bytes(tmp_path, monkeypatch, new, why):
    rc, w = episode(tmp_path, monkeypatch, Sonarr(), new={**UHD, **new})
    ours_untouched(w)
    said = [e["detail"]["reason"] for e in w.st.events(w.db, OLD) if e["kind"] == "substitute_failed"]
    assert rc == 1 and len(said) == 1 and said[0].startswith(w.sub.UNFIT) and why in said[0]
    assert sum(n for _, _, n in w.reader.reads) <= w.deps.probe_len


def film(tmp_path, monkeypatch, new, ours=lambda: OURS, play_ms=3000000):
    """An upgrade of a film row (local file): `new` is what the release's first bytes give."""
    w = upgraded(tmp_path, monkeypatch, base=R2.local_world)
    with w.db:
        w.db.execute("UPDATE files SET kind='movie', play_ms=?", (play_ms,))
    w.deps.probe = lambda b: {**OURS, **new} if b and TS.DATA.startswith(b[:9]) else ours()
    return w


@pytest.mark.parametrize("new,why", [
    ({"duration_s": 2900.0}, "another cut"),
    ({"audio_tracks": [{"lang": "eng", "channels": 2}]}, "fewer channels"),
    ({"hdr": []}, "lacks the HDR10"),
])
def test_a_film_upgrade_that_proof_a_would_undo_is_refused_on_its_first_bytes(tmp_path, monkeypatch, new, why):
    w = film(tmp_path, monkeypatch, new)
    r = run(w)
    ours_untouched(w)
    said = [e["detail"]["reason"] for e in w.st.events(w.db, OLD) if e["kind"] == "substitute_failed"]
    assert not r.ok and said == [r.reason] and r.reason.startswith(w.sub.OTHER_FILM) and why in r.reason
    assert sum(n for _, _, n in w.reader.reads) <= w.deps.probe_len and not w.st.kv_get(w.db, "swap_bytes")


def test_a_film_upgrade_is_not_refused_because_our_own_file_cannot_be_probed(tmp_path, monkeypatch):
    w = film(tmp_path, monkeypatch, {"duration_s": 2900.0}, ours=lambda: {}["no probe result"], play_ms=None)
    r = run(w)
    assert r.ok and r.reason == f"upgraded {OLD}", r.reason


@pytest.mark.parametrize("kw,why", [
    ({"proven": "format not proven: x"}, "format not proven"),
    ({"sound": {"ok": False, "new_s": None, "why": "no_match"}}, "not our episode's"),
])
def test_an_episode_whose_file_is_not_proven_or_another_one_is_taken_back(tmp_path, monkeypatch, kw, why):
    rc, w = episode(tmp_path, monkeypatch, Sonarr(), **kw)
    ours_untouched(w)
    assert rc == 1 and why in w.st.events(w.db, OLD)[-1]["detail"]["reason"]


def test_a_subtitle_file_beside_the_episode_needs_the_same_start(tmp_path, monkeypatch):
    from offload import paths
    disk = tmp_path / "disk2"
    disk.mkdir()
    (disk / "Movie.en.srt").write_text("x")
    monkeypatch.setattr(paths, "disk_paths", lambda p, pairs: [str(tmp_path / "lib"), str(disk)])  # the share's folder on two disks
    rc, w = episode(tmp_path, monkeypatch, Sonarr())
    ours_untouched(w)
    assert rc == 1 and "another second" in w.st.events(w.db, OLD)[-1]["detail"]["reason"]


@pytest.mark.parametrize("sonarr,why", [
    ({"tags": [4]}, "does not have the tag 2160p"),
    ({"file": 0}, "it has no file"),
    ({"other": 11}, "holds several episodes"),
])
def test_no_episode_without_the_tag_a_file_or_with_two_in_one_file(tmp_path, monkeypatch, caplog, sonarr, why):
    rc, w = episode(tmp_path, monkeypatch, Sonarr(**sonarr))
    ours_untouched(w)
    assert rc == 1 and why in caplog.text and not w.importer.calls


def test_quality_only_for_an_episode_whose_tag_is_gone(tmp_path, monkeypatch):
    s = Sonarr(tags=[])
    rc, w = episode(tmp_path, monkeypatch, s, "--quality-only")
    assert rc == 0 and len(s.puts) == 1 and not w.importer.calls


@pytest.mark.parametrize("spot,state", [("ok", "offloaded"), ("bad", "whole")])
def test_the_swap_proof_covers_an_episode(tmp_path, monkeypatch, spot, state):
    from offload import swapproof
    rc, w = episode(tmp_path, monkeypatch, Sonarr())
    nid, seen, alerts, t = TS.new_row(w)["id"], [], [], time.time()
    w.deps.stat_verdict = lambda path: "ok"
    for n in range(3):  # a place that does not decode is tried three times, an hour apart
        swapproof.sweep(w.db, w.deps, lambda n: True, lambda kind, id, **kw: alerts.append(kind), t + n * 3601,
                        decode=lambda path, at: seen.append(at) or spot)
    assert rc == 0 and w.st.by_path(w.db, w.lib)["state"] == state
    if spot == "ok":
        assert len(seen) == 12 and not alerts and swapproof.get(w.db, nid)["a"] and not swapproof.get(w.db, nid).get("b")
        swapped_ago(w, nid, 6)
        swapproof.sweep(w.db, w.deps, lambda n: True, lambda *a, **kw: None, t + 9000)
        assert swapproof.get(w.db, nid)["b"]
    else:
        assert alerts == ["swap_proof_failed"] and open(w.lib, "rb").read() == b"the local original"


# ---- the ends of the local head and tail at a video cue, as an offload leaves them

def _cued(w, tmp_path, n=40, size=2_000_000):
    """The release as a Matroska file with a cue for each cluster; its cue positions."""
    from test_seams import make_mkv
    cues = make_mkv(str(tmp_path / "release.mkv"), [size] * n)
    w.reader.files[REMOTE] = (tmp_path / "release.mkv").read_bytes()
    return cues


def _new(w):
    return w.st.get(w.db, w.db.execute("SELECT id FROM files WHERE id!='aaaaaaaaaaaaaaaa'").fetchone()[0])


def _ends_right(w, row, cues):
    from offload import ops
    data, stub = w.reader.files[REMOTE], open(row["stub_path"], "rb").read()
    head, end, lo, hi = row["head_len"], row["size"] - row["tail_len"], row["punch_lo"], row["punch_hi"]
    assert (lo, hi) == (min(c for c in cues if c >= head), max(c for c in cues if c <= end)) and head < lo < hi < end
    assert stub[:lo] == data[:lo] and stub[hi:] == data[hi:] and not any(stub[lo:hi])
    assert row["seams_b3"] == ops.seams_b3(row["stub_path"], row["size"], head, row["tail_len"], lo, hi)
    assert os.stat(row["stub_path"]).st_mtime_ns == row["mtime_ns"]


def test_an_import_keeps_its_ends_up_to_a_video_cue(tmp_path, monkeypatch):
    w = born_world(tmp_path, monkeypatch)
    cues = _cued(w, tmp_path)
    r = run(w)
    assert r.ok, r.reason
    row = _new(w)
    _ends_right(w, row, cues)
    asked = [(off, off + n) for remote, off, n in w.reader.reads if remote == REMOTE]
    assert not any(a < row["punch_hi"] and row["punch_lo"] < b for a, b in asked)  # nothing of the middle was fetched


def test_an_import_whose_ends_lack_an_article_is_rolled_back(tmp_path, monkeypatch):
    w = born_world(tmp_path, monkeypatch)
    cues = _cued(w, tmp_path)
    real = w.reader.read_range
    head = -(-len(w.reader.files[REMOTE]) // 5 // TS.MIB) * TS.MIB

    def read(remote, off, n):
        raw = real(remote, off, n)
        return bytes(n) if off == head else raw
    w.reader.read_range = read
    assert head not in cues
    r = run(w)
    assert not r.ok and "missing segments" in r.reason
    assert w.db.execute("SELECT count(*) FROM files").fetchone()[0] == 1


@pytest.fixture
def old(tmp_path, monkeypatch):
    """A movie imported before imports got those ends."""
    from offload import substitute
    w = born_world(tmp_path, monkeypatch)
    w.cues = _cued(w, tmp_path)
    with monkeypatch.context() as m:
        m.setattr(substitute, "fetch_seams", lambda *a: {})
        assert run(w).ok
    w.new = _new(w)
    assert w.new["punch_lo"] is None
    w.reader.reads.clear()
    w.add = lambda room=None: substitute.add_seams(w.db, w.new["id"], w.reader, str(tmp_path / "man"), room)
    return w


def test_its_ends_are_booked_before_they_are_fetched(old):
    asked = []
    assert not old.add(lambda n: asked.append(n)).ok and _new(old)["punch_lo"] is None
    assert not [x for x in old.reader.reads if x[0] == REMOTE]
    assert old.add(lambda n: asked.append(n) or True).ok
    row = _new(old)
    assert asked == [row["size"] - row["head_len"] - row["tail_len"] - (row["punch_hi"] - row["punch_lo"])] * 2


def test_a_row_without_them_gets_them_without_its_middle(old):
    man = TS.man(old, old.new["id"])
    r = old.add()
    assert r.ok, r.reason
    _ends_right(old, _new(old), old.cues)
    assert sum(n for _r, _o, n in old.reader.reads) < 2 * 2_100_000
    assert TS.man(old, old.new["id"]) == man and "needs none" in old.add().reason
    assert [e["kind"] for e in old.st.events(old.db, old.new["id"])].count("seams_added") == 1


@pytest.mark.parametrize("how", ["state", "fill", "stub", "fault", "no cues", "too much"])
def test_a_row_that_cannot_have_them_stays_as_it_was(old, tmp_path, monkeypatch, how):
    from offload import ops, substitute
    row, stub = old.new, old.new["stub_path"]
    if how == "state":
        old.st.update_if(old.db, row["id"], "offloaded", state="promoting")
    elif how == "fill":
        open(ops.fill_path(str(tmp_path / "man"), row["id"]), "w").close()
    elif how == "stub":
        os.link(stub, stub + ".other")
    elif how == "fault":
        old.reader.read_range = lambda remote, off, n: bytes(n)
    elif how == "no cues":
        monkeypatch.setattr(ops, "seam_cut", lambda *a: None)
    else:
        monkeypatch.setattr(substitute, "SEAMS_MAX", 1000)
    before = {k: v for k, v in _new(old).items() if k != "updated_ts"}
    r = old.add()
    assert not r.ok and r.reason
    assert {k: v for k, v in _new(old).items() if k != "updated_ts"} == before
    assert os.stat(stub).st_mtime_ns == row["mtime_ns"]
    assert how not in ("state", "fill", "stub", "no cues", "too much") or not old.reader.reads


def test_a_crash_before_the_row_changes_is_made_good_by_the_next_try(old, monkeypatch):
    from offload import state
    with monkeypatch.context() as m:
        m.setattr(state, "update_if", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        m.setattr(os, "utime", lambda *a, **k: None)
        with pytest.raises(KeyboardInterrupt):
            old.add()
    assert _new(old)["punch_lo"] is None
    assert old.add().ok
    _ends_right(old, _new(old), old.cues)


def test_the_service_passes_its_reader_and_manifests(tmp_path, monkeypatch):
    from offload import altmount, runner, substitute, wiring
    monkeypatch.delenv("TIERING_QUALIFY_FACTORY", raising=False)
    for f in ("qualify_from_env", "weekly_from_env", "check"):
        monkeypatch.setattr(wiring, f, lambda env=None: None)
    monkeypatch.setattr(altmount, "WebDavReader", lambda: "reader")
    monkeypatch.setattr(substitute, "add_seams", lambda *a: a)
    deps = runner.load_deps(runner.Config(db=str(tmp_path / "t.db"), manifests="man", gate_path_map=[("/a", "/b")]))
    assert deps.seams("db", "i", "room") == ("db", "i", "reader", "man", "room")


# ---- a new release that comes in with only its smallest part (TIERING_FULLY_REMOTE)

def _small(tmp_path, monkeypatch, others=3, **sc):
    """A missing movie whose search finds `others` more uploads; each proof says right, the grabs are counted."""
    import test_usenet_read as TU
    from offload import backups, substitute
    from test_substitute_swap import facts
    monkeypatch.setattr(backups, "DEFAULT_DAY", (100, 300))
    w = born_world(tmp_path, monkeypatch)
    w.cues = _cued(w, tmp_path)
    half = -(-len(w.reader.files[REMOTE]) // 2)  # an article each: the proof compares the sizes
    w.raw = TU.nzb_of(("m.mkv", ["o1", "o2"], half))
    up = [TU.nzb_of(("m.mkv", [f"u{k}", f"v{k}"], half)) for k in range(others)]
    w.stat.update(dict.fromkeys([w.raw, *up], "ok"))
    w.up, w.both = up, {}  # both: what a provider that lacks an article of it makes of an upload
    w.deps.stat_both = lambda raw: w.both.get(raw, "ok")
    w.store, w.proved, w.indexers = {}, [], type("Ix", (), {"grabs": 7})()
    counts = []
    w.indexers.counted = lambda count: counts.append(count) or contextlib.nullcontext()
    w.deps.archive = lambda raw, title: w.store.setdefault(f"/arch/{len(w.store)}", raw) and list(w.store)[-1]
    w.deps.read_nzb = lambda p: w.store[p]
    w.deps.indexers, w.deps.small, w.deps.swap_day_bytes = w.indexers, True, 10 ** 12
    w.deps.probe = lambda head: facts(width=3840, height=2160)

    def score(row, ix, own, stop_at=None, verify=None, fit=None):
        from offload import backups
        from offload.qualify import source_resolution
        backups.grabbed(w.db, w.deps.clock(), 5)  # the nightly top-up runs beside it, with the same client
        ix.grabs += 5
        assert own == w.deps.ids_of(w.raw) and os.path.getsize(row["stub_path"]) == row["size"]
        assert source_resolution(row) == 2160  # what is asked for is as good as the new release, by its own name
        for _ in range(others):
            counts[-1](False)
            counts[-1](True)
        return {"candidates": [{"nzb": u, "title": f"T{k}", "resolution": 2160} for k, u in enumerate(up) if verify(u)], **sc}
    w.deps.score = score
    real = substitute.prove_backup
    monkeypatch.setattr(substitute, "prove_backup", lambda db, row, d, path: w.proved.append(path) or (
        real(db, row, d, path) if w.really else (  # a real proof of a movie leaves its import standing
            substitute._put(db, substitute.WARM_KEY, row["id"], {"remote": "r", "path": path, "stand": True}) or {"ok": True, "crc": True})))
    w.really = False
    return w


@pytest.mark.parametrize("really", [False, True])
def test_an_import_with_three_whole_copies_downloads_only_its_smallest_part(tmp_path, monkeypatch, really):
    """`really`: the copies are opened by the real proof, against the start just written."""
    from offload import backups, ops
    w = _small(tmp_path, monkeypatch)
    w.really, w.deps.spot_check = really, lambda raw, size: ""
    r = run(w)
    assert r.ok, r.reason
    row = _new(w)
    _ends_right(w, row, w.cues)
    assert row["head_len"] <= w.cues[0] + ops.SMALL_START + 2 * ops.MIB and ops.is_small(w.deps.manifest_dir, row["id"])
    es = backups.load(w.db, row)
    from offload.substitute import SMALL_MORE
    assert [n for _, n in w.st.kv_get(w.db, "swap_bytes")] == [row["head_len"] + row["tail_len"] + SMALL_MORE]
    assert len(es) == 3 and w.proved == [e["nzb"] for e in es][:2] and row["nzb_path2"] == es[0]["nzb"]
    assert w.st.kv_get(w.db, backups.GRABBED)[1] == 3 + 5
    got = sum(n for remote, _off, n in w.reader.reads if remote == REMOTE)
    assert got < row["head_len"] + row["tail_len"] + (48 if really else 16) * ops.MIB


@pytest.mark.parametrize("case", ["two copies", "one is not whole", "no search", "no grabs left", "no index", "a hole"])
def test_without_three_whole_copies_an_import_does_not_start_small(tmp_path, monkeypatch, case):
    """`NOT_SMALL`: born's caller takes today's head, also when a site gave no answer or the day's NZBs are used up. What was
    downloaded stays booked."""
    from offload import backups, substitute
    w = _small(tmp_path, monkeypatch, others=1 if case != "one is not whole" else 2, **({"unsure": True} if case == "no search" else {}))
    if case == "one is not whole":
        w.both[w.up[-1]] = "missing"  # one provider has it all: not enough
    if case == "no grabs left":
        w.st.kv_set(w.db, backups.GRABBED, [w.deps.clock(), backups.NIGHT_GRABS])
    if case == "no index":
        w.reader.files[REMOTE] = b"\1" * len(w.reader.files[REMOTE])
    if case == "a hole":
        w.reader.files[REMOTE] = bytes(len(w.reader.files[REMOTE]))
    r = run(w)
    assert not r.ok and (substitute.NOT_SMALL in r.reason) is (case != "a hole")
    nothing_left(w)
    booked = [n for _, n in w.st.kv_get(w.db, "swap_bytes") or []]
    assert booked == [] if case in ("no index", "a hole") else booked[0] > substitute.SMALL_MORE  # those two end before it
    assert w.db.execute("SELECT count(*) FROM files").fetchone()[0] == 1
    assert not w.db.execute("SELECT count(*) FROM kv WHERE key LIKE 'backups:%' AND key!='backups:aaaaaaaaaaaaaaaa'").fetchone()[0]


@pytest.mark.parametrize("comes, stats, proofs", [("search", 0, 0), ("proof", 3, 1), ("last check", 3, 2)])
def test_a_viewer_who_comes_ends_the_checks_of_a_small_start(tmp_path, monkeypatch, comes, stats, proofs):
    """The swap holds the old row's lock: it ends before the next copy is looked at, as a deferral, not as a release without
    copies, also when he stops again at once."""
    from offload import substitute
    w = _small(tmp_path, monkeypatch)
    asked, seen = [], []
    w.deps.stat_both = lambda raw: asked.append(raw) or "ok"

    def idle():
        seen.append({"search": w.indexers.grabs > 7, "proof": len(w.proved) == 1, "last check": len(w.proved) == 2}[comes])
        return not seen[-1] or seen.count(True) > 1
    w.deps.plex_idle = idle
    r = run(w)
    assert r.reason == substitute.LOCAL_OPEN and (len(asked), len(w.proved)) == (stats, proofs)
    nothing_left(w)


def test_a_kill_during_the_proofs_leaves_no_record_of_the_copies(tmp_path, monkeypatch):
    from offload import substitute
    w = _small(tmp_path, monkeypatch)
    monkeypatch.setattr(substitute, "prove_backup", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        run(w)
    left = lambda: w.db.execute("SELECT count(*) FROM kv WHERE key LIKE 'backups:%'").fetchone()[0]  # noqa: E731
    n = left()
    assert substitute.recover_swaps(w.db, w.deps)["back"] == 1 and left() == n - 1


@pytest.mark.parametrize("case", ["imported", "fails", "killed", "a spent day", "a lost film waits", "ends wait", "the queue's"])
def test_a_new_copy_is_booked_before_its_download_and_stays_booked_when_it_fails(tmp_path, monkeypatch, case):
    from offload import substitute
    w = born_world(tmp_path, monkeypatch)
    cap, now = 10 ** 9, w.deps.clock()
    w.deps.swap_day_bytes = None if case == "the queue's" else cap  # the queue booked it before it called born
    if case == "a spent day":
        w.st.kv_set(w.db, "swap_bytes", [[now, cap - 1]])
    if case == "a lost film waits":
        w.st.kv_set(w.db, "lost_pending", {"x": {"needs": cap - 1}})
    if case == "ends wait":
        w.st.kv_set(w.db, "ends_wait", [now, cap - 1])
    booked = lambda: [n for _, n in w.st.kv_get(w.db, "swap_bytes", None) or []]  # noqa: E731
    before, seen, real = booked(), [], substitute._write_region

    def write(*a):
        seen.append(booked())
        if case == "killed":
            raise KeyboardInterrupt
        if case == "fails":
            raise OSError("gone")
        return real(*a)
    monkeypatch.setattr(substitute, "_write_region", write)
    assert not w.deps.fetched
    if case == "killed":
        with pytest.raises(KeyboardInterrupt):
            run(w)
        assert booked() == seen[0] and substitute.recover_swaps(w.db, w.deps)["back"] == 1  # the runner's next pass
    else:
        r = run(w)
        assert r.ok is (case in ("imported", "the queue's"))
    assert w.deps.fetched is bool(seen)
    if case == "imported":
        assert seen[0] == booked() == [_new(w)["head_len"] + _new(w)["tail_len"]]
    elif case in ("fails", "killed"):
        assert seen[0] and booked() == seen[0]
    elif case == "the queue's":
        assert seen and booked() == []
    else:
        assert r.reason == substitute.NO_ROOM and not seen and booked() == before
        nothing_left(w)


@pytest.mark.parametrize("case", ["watched", "off", "not small", "no room"])
def test_the_command_says_when_a_movie_cannot_start_small(tmp_path, monkeypatch, case):
    import types
    from offload import born, shortstart, substitute
    w = born_world(tmp_path, monkeypatch)
    h = RP.hand(tmp_path, monkeypatch, w)
    h.env.update(TIERING_ARR_PATH_MAP=f"/movies={tmp_path / 'lib'}", TIERING_FULLY_REMOTE="" if case == "off" else "1")
    monkeypatch.setattr(shortstart, "unquiet", lambda *a: "watched" if case == "watched" else "")
    asked = []
    monkeypatch.setattr(born, "born_import", lambda db, raw, title, movie, pairs, d, apply: asked.append(d.small)
                        or substitute.ops.Result(False, None, 0, substitute.NO_ROOM if case == "no room" else
                                                 f"{substitute.NOT_SMALL}: 2 of 3 copies are whole"))
    (tmp_path / "Movie.nzb").write_bytes(GOOD)
    movie = {**MOVIE, "path": "/movies", "hasFile": True}
    r = types.SimpleNamespace(get=lambda path, **kw: movie)
    assert born.main(["--nzb", str(tmp_path / "Movie.nzb"), "--movie-id", "7", "--small"], env=h.env, deps=w.deps,
                     radarrs=[r]) == (born.NO_ROOM_RC if case == "no room" else born.NOT_SMALL_RC)
    assert asked == ([True] if case in ("not small", "no room") else [])


def test_a_movie_does_not_start_fully_remote_without_a_standing_alternative(tmp_path, monkeypatch):
    """The gate itself: the proofs are answered but leave no import standing (a fake of the proof that writes the record
    would not show this)."""
    from offload import substitute
    w = _small(tmp_path, monkeypatch)
    monkeypatch.setattr(substitute, "prove_backup", lambda db, row, d, path: w.proved.append(path) or {"ok": True, "crc": True})
    r = run(w)
    assert not r.ok and "no alternative stands" in r.reason
    nothing_left(w)
