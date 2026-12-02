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
        return set(self.waiting)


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
    return {"movieId": 1, "trackedDownloadState": state, "movie": {"imdbId": IMDB}}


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
    p = movie_row(w, "a1", "old.mkv")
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
    assert real_arrs(arr).import_waiting() == {("movie", IMDB)}
