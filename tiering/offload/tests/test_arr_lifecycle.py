"""Arr upgrade and delete of an offloaded file: the retire of a superseded row, the cleanup of a
deleted title, the demote skip while a grab is queued, and L taken away before an arr import
(recycle bin on and off). Fakes only (World, FakeState, the fake arr on a socket)."""
import dataclasses
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import test_runner as T  # noqa: E402
from fakes_intake import FakeArr  # noqa: E402
from offload import runner as R  # noqa: E402
from offload import redownload as RD  # noqa: E402
from offload.register import ArrClient  # noqa: E402

World, NIGHT, DAY = T.World, T.NIGHT, 86400.0


class FakeArrs:
    def __init__(self, loc=None, boom=False, waiting=()):
        self.loc, self.boom, self.waiting, self.asked = loc, boom, set(waiting), []

    def locate(self, row):
        self.asked.append(row["id"])
        if self.boom:
            raise RuntimeError("arr down")
        return self.loc

    def import_waiting(self):
        return list(self.waiting)


def loc(*paths, has_file=True, queued=False):
    return {"paths": list(paths), "has_file": has_file, "queued": queued}


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    st = world.state
    st.COLUMNS = st.COLUMNS + ("twin_nzb_path",)
    st.by_path = lambda db, p: next((dict(r) for r in st.rows.values() if r["lib_path"] == p), None)
    st.note_only_follow = lambda db, old, new: None
    world.arrs = FakeArrs()
    world.runner.deps = dataclasses.replace(world.runner.deps, arrs=lambda: world.arrs,
                                            open_holders=lambda p: [])
    world.runner._gone_due, world.runner._gone_overdue = [], 0
    (tmp_path / "nzb").mkdir()
    return world


def db(w):
    return w.runner._open()


def offloaded(w, id, name, **kw):
    """An offloaded row: L (a link into the mount), a stub, manifest, chunk list, fill file, NZB."""
    p = str(w.tmp / "lib" / name)
    stub = str(w.tmp / f"{id}.mkv")
    open(stub, "wb").write(b"s" * 10)
    for ext in (".json", ".chunks", ".fill"):
        (w.tmp / f"{id}{ext}").write_text(json.dumps({"id": id, "stub_path": stub}))
    nzb = str(w.tmp / "nzb" / f"{id}.nzb")
    open(nzb, "w").write("x")
    w.row(id, kw.pop("rk", 1), p, "offloaded", stub_path=stub, nzb_path=nzb, **kw)
    return p, stub, nzb


def artifacts(w, id):
    return [str(w.tmp / f"{id}{e}") for e in (".mkv", ".json", ".chunks", ".fill")] + \
        [str(w.tmp / "nzb" / f"{id}.nzb")]


def none_left(w, id):
    return not any(os.path.lexists(p) for p in artifacts(w, id))


def all_left(w, id):
    return all(os.path.lexists(p) for p in artifacts(w, id))


# ---------------------------------------------------------------- U10: upgrade at a new name


def test_upgrade_at_a_new_name_retires_the_row_and_keeps_the_new_file(w):
    old, _stub, _nzb = offloaded(w, "a1", "Film.720p.mkv")
    offloaded(w, "b2", "Other.mkv", rk=2)  # a neighbour in the same folder
    new = str(w.tmp / "lib" / "Film.1080p.mkv")
    open(new, "w").write("new bytes")
    os.unlink(old)  # the arr removed the old link and imported the new file
    w.arrs.loc = loc(new)
    used = w.runner._l_gone(db(w), w.state.get(None, "a1"), NIGHT, [10])
    assert used is True
    row = w.state.rows["a1"]
    assert row["state"] == "failed" and row["restore_note"] == "orphan cleaned"
    assert row["lib_path"] is None and row["nzb_path"] is None
    assert none_left(w, "a1")
    assert open(new).read() == "new bytes"
    assert all_left(w, "b2") and w.state.rows["b2"]["state"] == "offloaded"
    assert os.path.islink(str(w.tmp / "lib" / "Other.mkv"))
    assert "l_superseded" in [e[1] for e in w.state.evlog]


def test_a_substitute_not_linked_yet_is_never_taken_for_an_upgrade(w):
    """A local swap's new row is offloaded with no L until the swap links it. The arr's file is
    then the original's own local file: never an upgrade that replaced the new row."""
    p = str(w.tmp / "lib" / "Film.mkv")
    w.row("a1", 1, p, "whole")
    open(p, "w").write("the local original")
    w.state.rows["n1"] = dict(id="n1", rating_key="1", lib_path=None, state="offloaded",
                              size=T.GB, sha256=None, updated_ts=0)
    w.arrs.loc = loc(p)
    assert w.runner._l_superseded(db(w), w.state.get(None, "n1"), loc(p)) is False
    w.run()
    assert w.state.rows["n1"]["state"] == "offloaded" and w.state.rows["a1"]["state"] == "whole"
    assert "l_superseded" not in [e[1] for e in w.state.evlog]
    assert open(p).read() == "the local original"
    assert ("promote", "n1") not in w.calls and ("demote", "n1") not in w.calls


@pytest.mark.parametrize("what", ["link", "missing", "empty"])
def test_a_path_that_is_no_real_file_does_not_retire_the_row(w, what):
    old, *_ = offloaded(w, "a1", "Film.720p.mkv")
    new = str(w.tmp / "lib" / "Film.1080p.mkv")
    if what == "link":
        os.symlink("/tfs/zz.mkv", new)
    elif what == "empty":
        open(new, "w").close()
    os.unlink(old)
    w.arrs.loc = loc(new)
    w.runner._l_gone(db(w), w.state.get(None, "a1"), NIGHT, [10])
    assert w.state.rows["a1"]["state"] == "offloaded" and all_left(w, "a1")


def test_superseded_dry_run_changes_nothing(w):
    old, *_ = offloaded(w, "a1", "Film.720p.mkv")
    new = str(w.tmp / "lib" / "Film.1080p.mkv")
    open(new, "w").write("n")
    os.unlink(old)
    w.runner.cfg = dataclasses.replace(w.runner.cfg, apply=False)
    w.arrs.loc = loc(new)
    w.runner._l_gone(db(w), w.state.get(None, "a1"), NIGHT, [10])
    assert w.state.rows["a1"]["state"] == "offloaded" and all_left(w, "a1")


def test_superseded_nzb_shared_with_another_row_is_kept(w):
    old, _s, nzb = offloaded(w, "a1", "Film.720p.mkv")
    offloaded(w, "b2", "Other.mkv", rk=2)
    w.state.rows["b2"]["nzb_path2"] = nzb
    new = str(w.tmp / "lib" / "Film.1080p.mkv")
    open(new, "w").write("n")
    os.unlink(old)
    w.arrs.loc = loc(new)
    w.runner._l_gone(db(w), w.state.get(None, "a1"), NIGHT, [10])
    assert os.path.exists(nzb)
    assert not os.path.exists(str(w.tmp / "a1.mkv"))


# ---------------------------------------------------------------- delete in the arr or in Plex


def make_gone(w, id, name, age_days=8, **kw):
    old, stub, nzb = offloaded(w, id, name, **kw)
    os.unlink(old)
    w.state.rows[id].update(state="failed", restore_note=R.GONE_NOTE,
                            updated_ts=NIGHT - age_days * DAY)
    return old


def test_deleted_title_stub_nzb_manifest_are_removed_after_the_grace(w):
    make_gone(w, "a1", "Film.mkv")
    offloaded(w, "b2", "Neighbour.mkv", rk=2)  # same folder, still offloaded
    w.arrs.loc = loc(has_file=False)
    w.run()
    assert none_left(w, "a1")
    assert w.state.rows["a1"]["restore_note"] == "orphan cleaned"
    assert all_left(w, "b2") and os.path.islink(str(w.tmp / "lib" / "Neighbour.mkv"))
    assert w.state.rows["b2"]["state"] == "offloaded"


def _dead_row(w):
    nzb = str(w.tmp / "nzb" / "n1.nzb")
    open(nzb, "w").write("x")
    w.row("n1", 1, str(w.tmp / "lib" / ".dead-n1-Film.mkv"), "failed", stub_path=None, nzb_path=nzb,
          restore_note=R.RESTORED_NOTE)
    w.state.rows["n1"]["updated_ts"] = NIGHT - 8 * DAY
    return nzb


def test_an_undone_promoted_substitute_row_is_cleaned_without_a_stub(w):
    nzb = _dead_row(w)
    w.runner.deps.swap_original = lambda db, id: False
    w.run()
    row = w.state.rows["n1"]
    assert row["restore_note"] == "orphan cleaned" and row["lib_path"] is None and row["nzb_path"] is None
    assert not os.path.exists(nzb)


@pytest.mark.parametrize("dep", [lambda db, id: True, None])
def test_a_swapped_out_original_looking_the_same_is_kept_while_its_undo_may_run(w, dep):
    # a local original's row is failed / restored / .dead- too, while its hold waits for an undo
    nzb = _dead_row(w)
    w.runner.deps.swap_original = dep
    w.run()
    row = w.state.rows["n1"]
    assert row["restore_note"] == R.RESTORED_NOTE and row["lib_path"].endswith(".dead-n1-Film.mkv")
    assert row["nzb_path"] == nzb and os.path.exists(nzb)


def test_deleted_title_is_kept_inside_the_grace(w):
    make_gone(w, "a1", "Film.mkv", age_days=3)
    w.arrs.loc = loc(has_file=False)
    w.run()
    assert all_left(w, "a1")


@pytest.mark.parametrize("answer", [loc("/x/y.mkv"), loc(has_file=True), loc(has_file=False, queued=True), "boom"])
def test_deleted_title_is_kept_unless_the_arr_confirms_nothing_is_there(w, answer):
    make_gone(w, "a1", "Film.mkv")
    if answer == "boom":
        w.arrs.boom = True
    else:
        w.arrs.loc = answer
    w.run()
    assert all_left(w, "a1") and w.state.rows["a1"]["restore_note"] == R.GONE_NOTE


# ---------------------------------------------------------------- U11: queued grab


def test_demote_skips_an_item_with_a_queued_grab(w):
    w.row("a", 1, w.movie(1), "whole")
    w.arrs.loc = loc(queued=True)
    w.run()
    assert w.ops("demote") == [] and w.ops("qualify") == []


def test_demote_skips_when_the_arr_does_not_answer(w):
    w.row("a", 1, w.movie(1), "whole")
    w.arrs.boom = True
    w.run()
    assert w.ops("demote") == []


def test_demote_goes_on_with_nothing_queued(w):
    w.row("a", 1, w.movie(1), "whole")
    w.arrs.loc = loc(queued=False)
    w.run()
    assert w.ops("demote") == ["a"]


# ---------------------------------------------------------------- C21: arr import and the recycle bin

IMDB = "tt0000001"


def movie_row(w, id, name, **kw):
    p, *_ = offloaded(w, id, name, kind="movie", imdb_id=IMDB, **kw)
    w.arr_path = p
    return p


@pytest.fixture
def arr(tmp_path):
    a = FakeArr(movies=[{"id": 1, "imdbId": IMDB, "title": "x", "hasFile": True,
                         "movieFile": {"id": 10, "path": "/share/lib/old.mkv"}}])
    yield a
    a.close()


def real_arrs(arr):
    return RD.Arrs([ArrClient(arr.url, arr.key, allow_http=True)], [])


def wire(w, arr, monkeypatch, healthy=True):
    arr.movies[0]["movieFile"]["path"] = w.arr_path
    w.arrs = real_arrs(arr)
    w.runner.deps = dataclasses.replace(w.runner.deps, arrs=lambda: w.arrs)
    monkeypatch.setattr(w.runner, "_tierfs_ok", lambda: healthy)


def waiting_entry(state="importPending"):
    return {"movieId": 1, "trackedDownloadState": state, "downloadId": "dl1",
            "movie": {"imdbId": IMDB}}


@pytest.mark.parametrize("bin_on", [True, False])
def test_l_is_detached_before_an_arr_import_so_the_recycle_bin_cannot_500(w, arr, monkeypatch, bin_on):
    p = movie_row(w, "a1", "old.mkv")
    wire(w, arr, monkeypatch)
    # the live arr answers 500 when it recycles a link it cannot move; with no bin it just deletes
    arr.delete_fails_if = (lambda: os.path.lexists(p)) if bin_on else None
    arr.queue = [waiting_entry()]
    w.run()
    assert not os.path.lexists(p)  # L is away
    assert all_left(w, "a1") and w.state.rows["a1"]["state"] == "offloaded"
    ent = w.state.kv["arr_detached"]["a1"]
    assert ent["path"] == p
    # the arr's import now deletes the old file record: no 500
    ArrClient(arr.url, arr.key, allow_http=True).delete("/api/v3/moviefile/10")
    assert arr.deleted == ["/api/v3/moviefile/10"]
    assert ("DELETE-500", "/api/v3/moviefile/10", None) not in arr.requests


def test_without_the_detach_the_bin_answers_500(w, arr):
    p = movie_row(w, "a1", "old.mkv")
    arr.delete_fails_if = lambda: os.path.lexists(p)
    with pytest.raises(Exception):
        ArrClient(arr.url, arr.key, allow_http=True).delete("/api/v3/moviefile/10")


def test_l_is_put_back_when_no_import_came(w, arr, monkeypatch):
    p = movie_row(w, "a1", "old.mkv")
    wire(w, arr, monkeypatch)
    arr.queue = [waiting_entry()]
    w.run()
    assert not os.path.lexists(p)
    arr.queue = []  # the grab was removed; the arr still lists the old file
    w.clock.t += R.ARR_IMPORT_EVERY + R.ARR_RELINK_AFTER
    w.run()
    assert os.path.islink(p) and os.readlink(p) == "/tfs/a1.mkv"
    assert "arr_import_relinked" in [e[1] for e in w.state.evlog]
    assert "a1" not in w.state.kv["arr_detached"]


def test_l_stays_away_while_tierfs_is_down(w, arr, monkeypatch):
    p = movie_row(w, "a1", "old.mkv")
    wire(w, arr, monkeypatch, healthy=False)
    arr.queue = [waiting_entry()]
    w.run()
    arr.queue = []
    w.clock.t += R.ARR_IMPORT_EVERY + R.ARR_RELINK_AFTER
    w.run()
    assert not os.path.lexists(p)


def test_an_import_at_a_new_name_after_the_detach_retires_the_row(w, arr, monkeypatch):
    movie_row(w, "a1", "old.mkv")
    wire(w, arr, monkeypatch)
    arr.queue = [waiting_entry()]
    w.run()
    new = str(w.tmp / "lib" / "new.mkv")
    open(new, "w").write("new bytes")
    arr.queue = []
    arr.movies[0]["movieFile"] = {"id": 11, "path": new}
    w.clock.t += R.ARR_IMPORT_EVERY + 1
    monkeypatch.setattr(w.runner.cfg, "path_map", [], raising=False)
    w.run()
    w.clock.t += R.GONE_LOOKUP_EVERY + 1
    w.run()
    assert none_left(w, "a1") and open(new).read() == "new bytes"
    assert w.state.rows["a1"]["state"] == "failed"


def test_a_row_without_a_waiting_import_keeps_its_l(w, arr, monkeypatch):
    p = movie_row(w, "a1", "old.mkv")
    wire(w, arr, monkeypatch)
    arr.queue = [waiting_entry("downloading")]
    w.run()
    assert os.path.islink(p)


def test_import_waiting_reads_radarr_and_sonarr_queues(arr):
    arr.queue = [waiting_entry(), waiting_entry("downloading")]
    got = real_arrs(arr).import_waiting()
    assert [(g["key"], g["item"], g["dl"], g["path"]) for g in got] == [
        (("movie", IMDB), 1, "dl1", "/share/lib/old.mkv")]


# ---------------------------------------------------------------- round 2: the review's repros


@pytest.fixture
def arr4k():
    a = FakeArr(movies=[{"id": 7, "imdbId": IMDB, "title": "x", "hasFile": True,
                         "movieFile": {"id": 70, "path": "/share/4k/film.mkv"}}])
    yield a
    a.close()


def test_a_second_arr_instance_having_a_real_file_never_retires_the_row(w):
    """R1: L is briefly missing, one instance lists the row's own path, another a real file."""
    old, *_ = offloaded(w, "a1", "Film.720p.mkv")
    other = str(w.tmp / "lib" / "Film.2160p.mkv")
    open(other, "w").write("4k bytes")
    os.unlink(old)
    w.arrs.loc = loc(old, other)
    w.runner._l_gone(db(w), w.state.get(None, "a1"), NIGHT, [10])
    assert w.state.rows["a1"]["state"] == "offloaded" and all_left(w, "a1")


def test_an_import_waiting_in_the_other_instance_does_not_detach_this_l(w, arr, arr4k, monkeypatch):
    """R2: the 4K arr has the import; the HD arr's file is L. L stays, and nothing is dropped later."""
    p = movie_row(w, "a1", "old.mkv")
    arr.movies[0]["movieFile"]["path"] = p
    arr4k.movies[0]["movieFile"]["path"] = str(w.tmp / "lib" / "film.4k.mkv")
    arr4k.queue = [dict(waiting_entry(), movieId=7)]
    w.arrs = RD.Arrs([ArrClient(arr.url, arr.key, allow_http=True),
                      ArrClient(arr4k.url, arr4k.key, allow_http=True)], [])
    w.runner.deps = dataclasses.replace(w.runner.deps, arrs=lambda: w.arrs)
    monkeypatch.setattr(w.runner, "_tierfs_ok", lambda: True)
    for _ in range(4):
        w.run()
        w.clock.t += R.ARR_IMPORT_EVERY + R.ARR_RELINK_AFTER
    assert os.path.islink(p) and "a1" not in (w.state.kv.get("arr_detached") or {})
    assert w.state.rows["a1"]["state"] == "offloaded" and all_left(w, "a1")


def test_a_detached_l_is_put_back_when_an_arr_rescan_cleared_the_file(w, arr, monkeypatch):
    """R3: the arr lost its file record while L was away. 20 days on, the row is intact."""
    p = movie_row(w, "a1", "old.mkv")
    wire(w, arr, monkeypatch)
    arr.queue = [waiting_entry()]
    w.run()
    assert not os.path.lexists(p)
    arr.queue = []
    arr.movies[0].update(hasFile=False, movieFile=None)  # the rescan found nothing at L
    w.clock.t += R.ARR_IMPORT_EVERY + R.ARR_RELINK_AFTER
    w.run()
    assert os.path.islink(p)
    for _ in range(20):
        w.clock.t += DAY
        w.run()
    assert w.state.rows["a1"]["state"] == "offloaded" and all_left(w, "a1")


def test_a_lingering_import_entry_detaches_l_only_once(w, arr, monkeypatch):
    """R4: an importBlocked entry that never goes away: one detach, one put back, then an alert."""
    p = movie_row(w, "a1", "old.mkv")
    wire(w, arr, monkeypatch)
    arr.queue = [waiting_entry("importBlocked")]
    away = 0
    for _ in range(60):
        w.run()
        away += not os.path.lexists(p)
        w.clock.t += R.ARR_IMPORT_EVERY
    assert os.path.islink(p)
    assert [e[1] for e in w.state.evlog].count("arr_import_detach") == 1
    assert away <= R.ARR_RELINK_GIVE_UP // R.ARR_IMPORT_EVERY + 2
    assert list(w.state.kv["arr_import_stuck"]) == ["dl1"]
    arr.queue = []  # the entry went: a later one may be handled again
    w.clock.t += R.ARR_IMPORT_EVERY
    w.run()
    assert w.state.kv["arr_import_stuck"] == {}


def test_the_detach_is_recorded_before_l_is_unlinked(w, arr, monkeypatch):
    """R5: the record exists when the unlink happens; a failure after it cannot strand L."""
    movie_row(w, "a1", "old.mkv")
    wire(w, arr, monkeypatch)
    seen = []
    real = w.runner._detach_l

    def spy(row):
        seen.append(dict(w.state.kv.get("arr_detached") or {}))
        return real(row)
    monkeypatch.setattr(w.runner, "_detach_l", spy)
    arr.queue = [waiting_entry()]
    w.run()
    assert "a1" in seen[0]


def test_l_comes_back_when_logging_the_detach_raises(w, arr, monkeypatch):
    p = movie_row(w, "a1", "old.mkv")
    wire(w, arr, monkeypatch)
    orig = w.state.log_event

    def boom(db, id, kind, d):
        if kind == "arr_import_detach":
            raise RuntimeError("db locked")
        return orig(db, id, kind, d)
    monkeypatch.setattr(w.state, "log_event", boom)
    arr.queue = [waiting_entry()]
    w.run()
    assert "a1" in w.state.kv["arr_detached"]
    arr.queue = []
    w.clock.t += R.ARR_IMPORT_EVERY + R.ARR_RELINK_AFTER
    w.run()
    assert os.path.islink(p)


# ---- delete and upgrade through the fake arr, recycle bin on and off


@pytest.mark.parametrize("bin_on", [True, False])
def test_arr_api_delete_with_the_bin_on_or_off(w, arr, monkeypatch, bin_on):
    """A delete from the arr's UI of an offloaded file. Bin off: the arr deletes L and the title is
    cleaned up after the grace, the neighbour untouched. Bin on: the arr answers 500 for the link,
    keeps its file record and nothing changes (documented: nothing the runner can intercept)."""
    p = movie_row(w, "a1", "old.mkv")
    offloaded(w, "b2", "Neighbour.mkv", rk=2)
    wire(w, arr, monkeypatch)
    arr.delete_fails_if = (lambda: os.path.lexists(p)) if bin_on else None
    client = ArrClient(arr.url, arr.key, allow_http=True)
    if bin_on:
        with pytest.raises(Exception):
            client.delete("/api/v3/moviefile/10")
        assert os.path.islink(p) and arr.movies[0]["hasFile"]
        w.run()
        assert all_left(w, "a1") and w.state.rows["a1"]["state"] == "offloaded"
        return
    client.delete("/api/v3/moviefile/10")
    os.unlink(p)  # a real arr deletes the file it listed
    assert not arr.movies[0]["hasFile"]
    w.run()
    w.clock.t += R.GONE_LOOKUP_EVERY + 1
    w.clock.t += 8 * DAY  # L_GONE_DAYS passes
    w.run()
    w.clock.t += 8 * DAY  # the orphan grace passes
    w.run()
    assert none_left(w, "a1") and w.state.rows["a1"]["restore_note"] == "orphan cleaned"
    assert all_left(w, "b2") and os.path.islink(str(w.tmp / "lib" / "Neighbour.mkv"))


@pytest.mark.parametrize("bin_on", [True, False])
def test_arr_upgrade_with_the_bin_on_or_off(w, arr, monkeypatch, bin_on):
    """An upgrade: the import waits in the queue, L is detached, the arr imports at a new name and
    deletes the old record (no 500 with the bin on), the row is retired, the new file kept."""
    p = movie_row(w, "a1", "old.mkv")
    wire(w, arr, monkeypatch)
    arr.delete_fails_if = (lambda: os.path.lexists(p)) if bin_on else None
    arr.queue = [waiting_entry()]
    w.run()
    ArrClient(arr.url, arr.key, allow_http=True).delete("/api/v3/moviefile/10")
    assert ("DELETE-500", "/api/v3/moviefile/10", None) not in arr.requests
    new = str(w.tmp / "lib" / "new.mkv")
    open(new, "w").write("new bytes")
    arr.queue = []
    arr.movies[0].update(hasFile=True, movieFile={"id": 11, "path": new})
    for _ in range(3):
        w.clock.t += R.GONE_LOOKUP_EVERY + R.ARR_RELINK_AFTER
        w.run()
    assert none_left(w, "a1") and open(new).read() == "new bytes"


# ---- the review's smaller points


def test_grace_zero_marks_a_superseded_row_but_removes_nothing(w):
    old, *_ = offloaded(w, "a1", "Film.720p.mkv")
    new = str(w.tmp / "lib" / "Film.1080p.mkv")
    open(new, "w").write("n")
    os.unlink(old)
    w.runner.cfg = dataclasses.replace(w.runner.cfg, orphan_grace_days=0)
    w.arrs.loc = loc(new)
    w.runner._l_gone(db(w), w.state.get(None, "a1"), NIGHT, [10])
    assert w.state.rows["a1"]["state"] == "failed" and w.state.rows["a1"]["restore_note"] == "L replaced"
    assert all_left(w, "a1")


def test_many_superseded_rows_in_one_pass_look_like_a_missing_disk(w, monkeypatch):
    monkeypatch.setattr(R, "GONE_MASS", 3)
    w.runner._superseded_n = 0
    for i in range(5):
        old, *_ = offloaded(w, f"r{i}", f"F{i}.720p.mkv", rk=i + 1)
        new = str(w.tmp / "lib" / f"F{i}.1080p.mkv")
        open(new, "w").write("n")
        os.unlink(old)
        w.arrs.loc = loc(new)
        w.runner._l_gone(db(w), w.state.get(None, f"r{i}"), NIGHT, [10])
    assert sum(r["state"] == "failed" for r in w.state.rows.values()) == 2


def test_a_deleted_title_downloaded_again_at_the_same_path_is_cleaned(w):
    p = make_gone(w, "a1", "Film.mkv")
    open(p, "w").write("the title again")  # the arr imported a fresh real file at the old path
    w.arrs.loc = loc(p)
    w.run()
    assert none_left(w, "a1") and w.state.rows["a1"]["lib_path"] is None
    assert open(p).read() == "the title again"


def test_an_nzb_a_qualify_just_got_is_not_removed_as_an_orphans(w):
    from offload import newznab as nz
    nzb_dir = str(w.tmp / "nzb")
    old, _s, _n = offloaded(w, "a1", "Film.720p.mkv")
    path = nz.archive_nzb(b"<nzb/>", nzb_dir, "rel")
    w.state.rows["a1"]["nzb_path"] = path
    nz._ARCHIVE_USED.clear()  # archived long ago
    nz.archive_nzb(b"<nzb/>", nzb_dir, "rel")  # a new qualify is handed the same path just now
    new = str(w.tmp / "lib" / "Film.1080p.mkv")
    open(new, "w").write("n")
    os.unlink(old)
    w.arrs.loc = loc(new)
    w.runner._l_gone(db(w), w.state.get(None, "a1"), NIGHT, [10])
    assert os.path.exists(path)
    nz._ARCHIVE_USED.clear()
    w.runner._orphan_nzbs(db(w), dict(w.state.rows["a1"], nzb_path=path))
    assert not os.path.exists(path)


def test_an_orphans_backup_list_goes_with_it_but_never_an_archive_somebody_else_names(w):
    from offload import newznab as nz
    nzb_dir = str(w.tmp / "nzb")
    w.state.kv_list = lambda db, prefix: {k[len(prefix):]: v for k, v in w.state.kv.items() if k.startswith(prefix)}
    w.state.kv_del = lambda db, key: w.state.kv.pop(key, None)
    offloaded(w, "a1", "Film.720p.mkv")
    offloaded(w, "a2", "Other.mkv", rk=2)
    own, alone, shared, journal, taken, dead = (nz.archive_nzb(b"<nzb>%d</nzb>" % n, nzb_dir, f"rel{n}") for n in range(6))
    w.state.rows["a2"]["nzb_path"] = taken  # the row that took a1's backup as its own
    w.state.kv.update({
        "backups:a1": {"list": [{"nzb": shared}, {"nzb": alone}, {"nzb": taken}], "dead": [journal, dead]},
        "backups_next:a1": 5.0, "backups_tried:a1": 5.0, "substitute_bad:a1": [dead],
        "substitute_undo:a2": {"old": "a1", "old_nzb": own, "nzb_path": taken},  # its own swap: the stub is gone
        "backups:a2": {"list": [{"nzb": "x.nzb"}, {"nzb": shared}], "dead": []},
        "substitute_undo:n9": {"old": "zz", "old_nzb": journal}})
    nz._ARCHIVE_USED.clear()
    gone, read = dict(w.state.rows["a1"], nzb_path=own, nzb_path2=shared), w.state.kv_list
    w.state.kv_list = lambda db, prefix: (_ for _ in ()).throw(OSError("database is locked"))
    w.runner._orphan_nzbs(db(w), gone)
    assert all(os.path.exists(p) for p in (own, alone, shared, journal, taken, dead))  # who names what is not known
    w.state.kv_list = read
    w.runner._orphan_nzbs(db(w), gone)
    assert [os.path.exists(p) for p in (own, alone, dead)] == [False] * 3
    assert all(os.path.exists(p) for p in (shared, journal, taken))  # another list, another swap's undo, a row
    assert not [k for k in w.state.kv if k.startswith("backups") and k.endswith(":a1")]
    assert len(w.state.kv["backups:a2"]["list"]) == 2


def test_demote_reads_the_arr_queue_once_for_all_candidates(w, arr, monkeypatch):
    for i in range(1, 4):
        w.row(f"m{i}", i, w.movie(i), "whole", kind="movie", imdb_id=f"tt00000{i}")
    arr.movies = []
    arr.queue = [{"movie": {"imdbId": "tt000002"}, "trackedDownloadState": "downloading"}]
    w.arrs = real_arrs(arr)
    w.runner.deps = dataclasses.replace(w.runner.deps, arrs=lambda: w.arrs)
    calls = []
    orig = w.runner._grab_pending
    monkeypatch.setattr(w.runner, "_grab_pending",
                        lambda row, fresh=False: calls.append(fresh) or orig(row, fresh=fresh))
    w.run()
    reads = [r for r in arr.requests if r[0] == "/api/v3/queue"]
    # one read serves several candidates' first checks (the cache expires only as the clock moves
    # on while qualify runs); the fresh re-checks always read again
    assert calls.count(False) >= 3
    assert len(reads) < len(calls)
    assert len(reads) >= calls.count(True)
    assert "m2" not in w.ops("demote") and "m2" not in w.ops("qualify")
    assert w.ops("demote")  # the others went on


def test_a_grab_queued_while_qualify_ran_drops_the_demote(w):
    class Q(FakeArrs):
        calls = 0

        def queued_keys(self):
            Q.calls += 1
            return set() if Q.calls == 1 else {("movie", "tt0000009")}
    w.row("a", 1, w.movie(1), "whole", kind="movie", imdb_id="tt0000009")
    w.arrs = Q()
    w.run()
    assert Q.calls >= 2 and w.ops("demote") == []


# ---------------------------------------------------------------- fix round 1: the second review


def two_arrs(w, arr, arr4k, monkeypatch, other):
    """HD arr: the file is L. 4K arr: a real file at `other`."""
    arr.movies[0]["movieFile"]["path"] = w.arr_path
    arr4k.movies[0]["movieFile"]["path"] = other
    w.arrs = RD.Arrs([ArrClient(arr.url, arr.key, allow_http=True),
                      ArrClient(arr4k.url, arr4k.key, allow_http=True)], [])
    w.runner.deps = dataclasses.replace(w.runner.deps, arrs=lambda: w.arrs)
    monkeypatch.setattr(w.runner, "_tierfs_ok", lambda: True)


@pytest.mark.parametrize("variant", ["entry_gone", "give_up"])
def test_a_twin_instances_real_file_does_not_lose_the_row_while_l_is_detached(
        w, arr, arr4k, monkeypatch, variant):
    """The HD import waits, L is detached, the HD arr's rescan clears its record, the 4K arr has a
    real file: L goes back (HD's own file is none) and nothing is retired, 25 days on."""
    p = movie_row(w, "a1", "old.mkv")
    other = str(w.tmp / "lib" / "film.4k.mkv")
    open(other, "w").write("4k bytes")
    two_arrs(w, arr, arr4k, monkeypatch, other)
    arr.queue = [waiting_entry()]
    w.run()
    assert not os.path.lexists(p)
    arr.movies[0].update(hasFile=False, movieFile=None)
    if variant == "entry_gone":
        arr.queue = []
        w.clock.t += R.ARR_IMPORT_EVERY + R.ARR_RELINK_AFTER
    else:
        w.clock.t += R.ARR_RELINK_GIVE_UP + 1
    w.run()
    for _ in range(25):
        w.clock.t += DAY
        w.run()
    assert os.path.islink(p)
    assert w.state.rows["a1"]["state"] == "offloaded" and all_left(w, "a1")
    assert open(other).read() == "4k bytes"


def test_a_row_is_not_retired_while_an_instance_holding_it_lists_no_file(w):
    old, *_ = offloaded(w, "a1", "Film.720p.mkv")
    new = str(w.tmp / "lib" / "Film.2160p.mkv")
    open(new, "w").write("n")
    os.unlink(old)
    w.arrs.loc = dict(loc(new), no_file=True)
    w.runner._l_gone(db(w), w.state.get(None, "a1"), NIGHT, [10])
    assert w.state.rows["a1"]["state"] == "offloaded" and all_left(w, "a1")


def test_locate_flags_an_instance_that_holds_the_item_without_a_file(arr, arr4k):
    arr.movies[0].update(hasFile=False, movieFile=None)
    got = RD.Arrs([ArrClient(arr.url, arr.key, allow_http=True),
                   ArrClient(arr4k.url, arr4k.key, allow_http=True)], []).locate(
        {"kind": "movie", "imdb_id": IMDB})
    assert got["no_file"] is True and got["has_file"] is True and len(got["paths"]) == 1


def test_l_is_not_unlinked_when_the_record_cannot_be_written(w, arr, monkeypatch):
    p = movie_row(w, "a1", "old.mkv")
    wire(w, arr, monkeypatch)
    orig = w.state.kv_set

    def full(db, key, value):
        if key == "arr_detached":
            raise RuntimeError("database or disk is full")
        return orig(db, key, value)
    monkeypatch.setattr(w.state, "kv_set", full)
    arr.queue = [waiting_entry()]
    w.run()
    assert os.path.islink(p)
    for _ in range(25):
        w.clock.t += DAY
        w.run()
    assert w.state.rows["a1"]["state"] == "offloaded" and all_left(w, "a1")


def test_an_unreadable_record_is_never_written_back_over(w, arr, monkeypatch):
    p = movie_row(w, "a1", "old.mkv")
    wire(w, arr, monkeypatch)
    keep = {"zz": {"path": "/x", "target": "/t", "ts": 1.0}}
    w.state.kv["arr_detached"] = dict(keep)
    orig = w.state.kv_get

    def broken(db, key, default=None):
        if key == "arr_detached":
            raise RuntimeError("locked")
        return orig(db, key, default)
    monkeypatch.setattr(w.state, "kv_get", broken)
    arr.queue = [waiting_entry()]
    w.run()
    w.run()
    assert os.path.islink(p)
    assert w.state.kv["arr_detached"] == keep


def test_an_entry_the_arr_is_importing_keeps_l_away_and_is_not_relinked(w, arr, monkeypatch):
    p = movie_row(w, "a1", "old.mkv")
    wire(w, arr, monkeypatch)
    arr.queue = [waiting_entry()]
    w.run()
    assert not os.path.lexists(p)
    arr.queue = [waiting_entry("importing")]
    w.clock.t += R.ARR_IMPORT_EVERY + R.ARR_RELINK_AFTER
    w.run()
    assert not os.path.lexists(p)  # the import is running: L is not put under it
    assert "a1" in w.state.kv["arr_detached"]


def test_an_importing_entry_is_not_a_reason_to_detach(w, arr, monkeypatch):
    p = movie_row(w, "a1", "old.mkv")
    wire(w, arr, monkeypatch)
    arr.queue = [waiting_entry("importing")]
    w.run()
    assert os.path.islink(p)


@pytest.mark.parametrize("how", ["session", "open"])
def test_l_stays_while_someone_is_watching(w, arr, monkeypatch, how):
    p = movie_row(w, "a1", "old.mkv")
    wire(w, arr, monkeypatch)
    arr.queue = [waiting_entry()]
    if how == "session":
        w.runner.watched["a1"] = w.clock.t
    else:
        w.runner.deps = dataclasses.replace(w.runner.deps, open_holders=lambda path: [4242])
    w.run()
    assert os.path.islink(p)
    if how == "session":
        w.runner.watched.clear()
    else:
        w.runner.deps = dataclasses.replace(w.runner.deps, open_holders=lambda path: [])
    w.clock.t += R.ARR_IMPORT_EVERY + 1
    w.run()
    assert not os.path.lexists(p)  # nobody watches any more: the next poll detaches


def test_a_hung_arr_queue_costs_one_timeout_for_all_candidates(w, monkeypatch):
    class Hung(FakeArrs):
        calls = 0

        def queued_keys(self):
            Hung.calls += 1
            w.clock.t += 60.0  # the read took the whole timeout
            raise RuntimeError("timeout")
    w.arrs = Hung()
    rows = [dict(kind="movie", imdb_id=f"tt000000{i}", id=f"m{i}") for i in range(4)]
    assert all(w.runner._grab_pending(r) for r in rows)
    assert Hung.calls == 1
    w.clock.t += R.GRAB_QUEUE_FAIL_CACHE + 1
    w.runner._grab_pending(rows[0])
    assert Hung.calls == 2


def test_a_gone_row_kept_by_the_arr_is_asked_once_an_hour_not_every_pass(w):
    make_gone(w, "a1", "Film.mkv")
    w.arrs.loc = loc(str(w.tmp / "lib" / "Film.other.mkv"))  # the title lives elsewhere: kept
    w.arrs.asked.clear()
    for _ in range(5):
        w.clock.t += 60
        w.run()
    assert w.arrs.asked.count("a1") <= 1
    assert all_left(w, "a1")


def test_many_rows_without_l_are_not_retired_ten_a_minute(w, monkeypatch):
    monkeypatch.setattr(R, "GONE_MASS", 12)
    for i in range(15):
        old, *_ = offloaded(w, f"r{i}", f"F{i}.720p.mkv", rk=i + 1)
        os.unlink(old)
    new = str(w.tmp / "lib" / "moved.mkv")
    open(new, "w").write("n")
    w.arrs.loc = loc(new)
    for _ in range(4):
        w.clock.t += 60
        w.run()
    assert sum(r["state"] == "failed" for r in w.state.rows.values()) == 0


def test_the_archive_used_map_is_pruned_on_insert(w):
    from offload import newznab as nz
    nz._ARCHIVE_USED.clear()
    nz._ARCHIVE_USED["/old"] = nz.time.monotonic() - nz.ARCHIVE_RECENT - 1
    nz.archive_nzb(b"<nzb/>", str(w.tmp / "nzb"), "rel")
    assert "/old" not in nz._ARCHIVE_USED and len(nz._ARCHIVE_USED) == 1


# ---------------------------------------------------------------- fix round 2


def alerts(w):
    try:
        return open(w.cfg.alerts).read()
    except OSError:
        return ""


def detach_then(w, arr, monkeypatch, name="old.mkv"):
    p = movie_row(w, "a1", name)
    wire(w, arr, monkeypatch)
    arr.queue = [waiting_entry()]
    w.run()
    assert not os.path.lexists(p)
    return p


def test_a_missing_folder_with_the_item_still_in_the_arr_is_made_again_not_deleted(w, arr, monkeypatch):
    """R3 through the branch: L's folder held only L; an empty-folder scan removed it, the rescan
    cleared the arr's record (the movie is still there). L is put back, nothing is cleaned up."""
    p = detach_then(w, arr, monkeypatch)
    folder = os.path.dirname(p)
    os.rmdir(folder)
    arr.queue = []
    arr.movies[0].update(hasFile=False, movieFile=None)
    w.clock.t += R.ARR_IMPORT_EVERY + R.ARR_RELINK_AFTER
    w.run()
    assert os.path.islink(p) and os.readlink(p) == "/tfs/a1.mkv"
    assert os.stat(folder).st_mode & 0o7777 == os.stat(os.path.dirname(folder)).st_mode & 0o7777
    for _ in range(20):
        w.clock.t += DAY
        w.run()
    assert w.state.rows["a1"]["state"] == "offloaded" and all_left(w, "a1")


def test_a_title_deleted_in_the_arr_with_its_folder_gone_goes_the_delete_flow(w, arr, monkeypatch):
    p = detach_then(w, arr, monkeypatch)
    os.rmdir(os.path.dirname(p))
    arr.queue = []
    arr.movies.clear()  # the instance answers 404 for the movie itself
    w.clock.t += R.ARR_IMPORT_EVERY + R.ARR_RELINK_AFTER
    w.run()
    assert not os.path.lexists(p) and "a1" not in w.state.kv["arr_detached"]
    for _ in range(20):
        w.clock.t += DAY
        w.run()
    assert none_left(w, "a1")


def test_an_arr_that_moved_the_folder_gets_l_at_its_path_and_lib_path_follows(w, arr, monkeypatch):
    p = detach_then(w, arr, monkeypatch)
    os.rmdir(os.path.dirname(p))
    newdir = w.tmp / "lib2"
    newdir.mkdir()
    new = str(newdir / "old.mkv")
    arr.queue = []
    arr.movies[0]["movieFile"] = {"id": 12, "path": new}
    w.clock.t += R.ARR_IMPORT_EVERY + R.ARR_RELINK_AFTER
    w.run()
    assert os.path.islink(new) and w.state.rows["a1"]["lib_path"] == new
    assert w.state.rows["a1"]["state"] == "offloaded" and all_left(w, "a1")


def test_a_detached_l_that_cannot_be_put_back_raises_an_alert(w, arr, monkeypatch):
    p = detach_then(w, arr, monkeypatch)
    monkeypatch.setattr(w.runner, "_tierfs_ok", lambda: False)
    arr.queue = []
    w.clock.t += R.ARR_RELINK_GIVE_UP + 1
    w.run()
    assert not os.path.lexists(p)
    assert "arr_detached_stuck" in alerts(w)


@pytest.mark.parametrize("state", ["importPending", "importBlocked"])
def test_l_comes_back_after_30_minutes_even_while_the_entry_waits(w, arr, monkeypatch, state):
    p = detach_then(w, arr, monkeypatch)
    arr.queue = [waiting_entry(state)]
    w.clock.t += R.ARR_IMPORT_EVERY + R.ARR_RELINK_AFTER
    w.run()
    assert os.path.islink(p)
    assert list(w.state.kv["arr_import_stuck"]) == ["dl1"]
    for _ in range(5):  # the lingering entry never detaches it again
        w.clock.t += R.ARR_IMPORT_EVERY
        w.run()
    assert os.path.islink(p)


def test_an_upgrade_is_retired_although_another_instance_monitors_it_without_a_file(
        w, arr, arr4k, monkeypatch):
    """U10 in an HD + 4K setup: the 4K arr lists no file; the HD import ran at a new name."""
    p = movie_row(w, "a1", "old.mkv")
    two_arrs(w, arr, arr4k, monkeypatch, "")
    arr4k.movies[0].update(hasFile=False, movieFile=None)
    arr.queue = [waiting_entry()]
    w.run()
    assert not os.path.lexists(p)
    new = str(w.tmp / "lib" / "new.mkv")
    open(new, "w").write("new bytes")
    arr.queue = []
    arr.movies[0]["movieFile"] = {"id": 11, "path": new}
    w.clock.t += R.ARR_IMPORT_EVERY + R.ARR_RELINK_AFTER
    w.run()
    assert none_left(w, "a1") and open(new).read() == "new bytes"
    assert w.state.rows["a1"]["state"] == "failed"


def test_a_failed_queue_read_is_cached_for_the_full_time_and_stamped_after_the_read(w):
    class Slow(FakeArrs):
        calls = 0

        def queued_keys(self):
            Slow.calls += 1
            w.clock.t += 700.0  # longer than the failed-read cache: stamped before it, it would be stale
            raise RuntimeError("timeout")
    w.arrs = Slow()
    for i in range(4):
        assert w.runner._grab_pending(dict(kind="movie", imdb_id=f"tt000000{i}", id=f"m{i}"))
        w.clock.t += 120.0
    assert Slow.calls == 1


def test_an_unreadable_stuck_record_is_not_written_over(w, arr, monkeypatch):
    p = detach_then(w, arr, monkeypatch)
    keep = {"zz": 1.0}
    w.state.kv["arr_import_stuck"] = dict(keep)
    orig = w.state.kv_get

    def broken(db, key, default=None):
        if key == "arr_import_stuck":
            raise RuntimeError("locked")
        return orig(db, key, default)
    monkeypatch.setattr(w.state, "kv_get", broken)
    arr.queue = [waiting_entry("importBlocked")]
    w.clock.t += R.ARR_RELINK_GIVE_UP + 1
    w.run()
    assert os.path.islink(p)
    assert w.state.kv["arr_import_stuck"] == keep


# ---------------------------------------------------------------- fix round 3


@pytest.mark.parametrize("layout", ["own_folders", "shared_folder"])
def test_an_upgrade_between_two_queue_polls_is_retired_although_the_4k_instance_lists_no_file(
        w, arr, arr4k, monkeypatch, layout):
    """U10 on the common path: HD and 4K Radarr, the 4K instance holds the title with no file, the
    bin is off. The HD arr removed L itself and imported a new name between two queue polls, so
    nothing was detached. Only the instance whose folder holds L is judged. When both instances
    use that folder, which one held L cannot be told: the row is kept, as before."""
    p = movie_row(w, "a1", "old.mkv")
    two_arrs(w, arr, arr4k, monkeypatch, "")
    arr.movies[0]["path"] = str(w.tmp / "lib")
    folder4k = str(w.tmp / ("lib" if layout == "shared_folder" else "lib4k"))
    arr4k.movies[0].update(hasFile=False, movieFile=None, path=folder4k)
    os.unlink(p)
    new = str(w.tmp / "lib" / "new.mkv")
    open(new, "w").write("new bytes")
    arr.movies[0].update(hasFile=True, movieFile={"id": 11, "path": new})
    for _ in range(40):
        w.run()
        w.clock.t += DAY
    assert open(new).read() == "new bytes"
    assert not any(op[0] == "DELETE" for op in arr.requests + arr4k.requests)
    if layout == "shared_folder":
        assert w.state.rows["a1"]["state"] == "offloaded" and all_left(w, "a1")
        return
    assert w.state.rows["a1"]["state"] == "failed" and none_left(w, "a1")
    assert w.state.rows["a1"]["restore_note"] == "orphan cleaned"


def test_locate_names_each_instances_folder_and_file_for_an_episode():
    a = FakeArr(series=[{"id": 5, "tvdbId": 77, "path": "/share/tv/Show"}],
                episodes={5: [{"id": 50, "seriesId": 5, "seasonNumber": 1, "episodeNumber": 2,
                               "hasFile": True,
                               "episodeFile": {"id": 500, "path": "/share/tv/Show/S01/e2.mkv"}}]})
    try:
        got = RD.Arrs([], [ArrClient(a.url, a.key, allow_http=True)]).locate(
            {"kind": "episode", "tvdb_id": 77, "season": 1, "episode": 2})
    finally:
        a.close()
    assert got["items"] == [{"inst": ("s", 0), "item": 50, "path": "/share/tv/Show/S01/e2.mkv",
                             "folder": "/share/tv/Show"}]


@pytest.mark.parametrize("change", ["reordered", "removed"])
def test_a_detach_record_is_never_read_against_another_instance_after_the_url_list_changed(
        w, arr, monkeypatch, change):
    """L detached for the HD instance's movie 1. After a restart the URL list starts with another
    instance whose movie 1 is another title with a real file: nothing is retired or removed, L is
    put back at lib_path."""
    p = detach_then(w, arr, monkeypatch)
    other = str(w.tmp / "lib" / "other.mkv")
    open(other, "w").write("another title")
    a2 = FakeArr(movies=[{"id": 1, "imdbId": "tt0000099", "title": "y", "hasFile": True,
                          "path": str(w.tmp / "lib"), "movieFile": {"id": 90, "path": other}}])
    try:
        clients = [ArrClient(a2.url, a2.key, allow_http=True)]
        if change == "reordered":
            clients.append(ArrClient(arr.url, arr.key, allow_http=True))
        w.arrs = RD.Arrs(clients, [])
        arr.queue = []
        w.clock.t += R.ARR_IMPORT_EVERY + R.ARR_RELINK_AFTER
        w.run()
        for _ in range(20):
            w.clock.t += DAY
            w.run()
    finally:
        a2.close()
    assert os.path.islink(p) and os.readlink(p) == "/tfs/a1.mkv"
    assert w.state.rows["a1"]["state"] == "offloaded" and all_left(w, "a1")
    assert open(other).read() == "another title"
    ent_keys = [e[1] for e in w.state.evlog]
    assert "l_superseded" not in ent_keys and "arr_import_relinked" in ent_keys


def test_item_state_checks_the_instance_and_the_title_before_it_answers():
    a = FakeArr(series=[{"id": 5, "tvdbId": 77, "path": "/share/tv/Show"}],
                episodes={5: [{"id": 50, "seriesId": 5, "seasonNumber": 1, "episodeNumber": 2,
                               "hasFile": True,
                               "episodeFile": {"id": 500, "path": "/share/tv/Show/S01/e2.mkv"}}]})
    try:
        c = ArrClient(a.url, a.key, allow_http=True)
        arrs = RD.Arrs([], [c])
        me = c.ident()
        assert arrs.item_state(("s", 0), "episode", 50, ident=me, key=("episode", "77", 1, 2)) == (
            "file", "/share/tv/Show/S01/e2.mkv", "/share/tv/Show")
        assert arrs.item_state(("s", 0), "episode", 50, ident=me, key=("episode", "77", 1, 3))[0] \
            == "mismatch"
        assert arrs.item_state(("s", 0), "episode", 50, ident=me, key=("episode", "78", 1, 2))[0] \
            == "mismatch"
        assert arrs.item_state(("s", 0), "episode", 50, ident="0" * 16,
                               key=("episode", "77", 1, 2))[0] == "mismatch"
        assert arrs.item_state(("s", 0), "episode", 51, ident=me, key=("episode", "77", 1, 2))[0] \
            == "gone"
    finally:
        a.close()
    assert ArrClient("http://127.0.0.1:1/", "k").ident() == ArrClient("http://127.0.0.1:1", "k").ident()


def test_a_detached_l_comes_back_at_the_give_up_when_no_arr_client_can_be_built(w, arr, monkeypatch):
    """A bad key or URL after a restart: the arr clients cannot be built. L still comes back at the
    give-up (a Plex scan would otherwise drop the item and its watch state), with an alert."""
    p = detach_then(w, arr, monkeypatch)

    def broken():
        raise RuntimeError("bad arr key")
    w.runner.deps = dataclasses.replace(w.runner.deps, arrs=broken)
    for _ in range(10):
        w.clock.t += 6 * 3600.0
        w.run()
    assert os.path.islink(p) and os.readlink(p) == "/tfs/a1.mkv"
    assert "a1" not in w.state.kv["arr_detached"]
    assert "arr_import_stuck" in alerts(w)
    assert w.state.rows["a1"]["state"] == "offloaded" and all_left(w, "a1")


def test_a_moved_folder_whose_file_record_a_rescan_dropped_gets_l_in_the_new_folder(w, arr, monkeypatch):
    """The arr moved the movie folder while L was away and its rescan dropped the file record: L
    goes into the arr's new folder and lib_path follows, the old folder is not made again."""
    (w.tmp / "lib" / "Film").mkdir()
    arr.movies[0]["path"] = str(w.tmp / "lib" / "Film")
    p = detach_then(w, arr, monkeypatch, name="Film/old.mkv")
    os.rmdir(os.path.dirname(p))
    (w.tmp / "lib" / "Film (2020)").mkdir()
    arr.queue = []
    arr.movies[0].update(hasFile=False, movieFile=None, path=str(w.tmp / "lib" / "Film (2020)"))
    w.clock.t += R.ARR_IMPORT_EVERY + R.ARR_RELINK_AFTER
    w.run()
    new = str(w.tmp / "lib" / "Film (2020)" / "old.mkv")
    assert os.path.islink(new) and os.readlink(new) == "/tfs/a1.mkv"
    assert not os.path.lexists(os.path.dirname(p))
    assert w.state.rows["a1"]["lib_path"] == new and w.state.rows["a1"]["state"] == "offloaded"
    assert all_left(w, "a1")


def test_no_detach_while_the_stuck_record_cannot_be_read(w, arr, monkeypatch):
    """Without the record of given-up queue entries, a lingering entry could detach L again."""
    p = movie_row(w, "a1", "old.mkv")
    wire(w, arr, monkeypatch)
    orig = w.state.kv_get

    def broken(db, key, default=None):
        if key == "arr_import_stuck":
            raise RuntimeError("locked")
        return orig(db, key, default)
    monkeypatch.setattr(w.state, "kv_get", broken)
    arr.queue = [waiting_entry()]
    w.run()
    assert os.path.islink(p) and "a1" not in (w.state.kv.get("arr_detached") or {})


def test_no_folder_is_made_on_a_disk_that_is_not_mounted(w):
    """An unmounted disk is an empty mount point: the share's top folder on it is missing, and
    nothing is made under it (it would land on the root filesystem)."""
    disk = w.tmp / "disk1"
    disk.mkdir()
    w.runner.cfg = dataclasses.replace(
        w.runner.cfg, path_map=[(str(w.tmp / "share"), str(disk / "media"))])
    target = str(disk / "media" / "movies" / "Film" / "f.mkv")
    assert w.runner._dirs_like(target) is False
    assert os.listdir(disk) == []
    (disk / "media" / "movies").mkdir(parents=True)
    assert w.runner._dirs_like(target) is True
    assert os.path.isdir(disk / "media" / "movies" / "Film")


def test_detach_gives_none_when_l_went_after_its_check(w, monkeypatch):
    """The re-download flow catches OSError around the detach, nothing else."""
    movie_row(w, "a1", "old.mkv")
    real, calls = w.runner._find_disk, []

    def once(r):
        calls.append(1)
        return real(r) if len(calls) == 1 else []
    monkeypatch.setattr(w.runner, "_find_disk", once)
    assert w.runner._detach_l(dict(w.state.rows["a1"])) is None


def test_an_l_that_goes_while_the_poll_decides_does_not_end_the_poll(w, arr, monkeypatch, caplog):
    """An arr with no recycle bin deletes the link itself, between the check and the detach: nothing
    is detached or recorded, and the poll goes on to its put-backs."""
    p = movie_row(w, "a1", "old.mkv")
    wire(w, arr, monkeypatch)

    def went(row, now):
        if os.path.lexists(p):
            os.unlink(p)
        return False
    monkeypatch.setattr(w.runner, "_someone_watching", went)
    arr.queue = [waiting_entry()]
    with caplog.at_level("WARNING", logger="tiering.runner"):
        w.run()
    assert "arr import check failed" not in caplog.text
    assert "a1" not in (w.state.kv.get("arr_detached") or {})
