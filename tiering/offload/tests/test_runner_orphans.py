"""Orphan stub cleanup: a row an arr upgrade or delete left as failed / "L replaced" loses
its stub and manifest after TIERING_ORPHAN_GRACE_DAYS, and only when every check holds.
Fakes only (World and FakeState from test_runner), synthetic paths."""
import json
import logging
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import test_runner as T  # noqa: E402
from offload.runner import Config  # noqa: E402

World, NIGHT, DAY = T.World, T.NIGHT, 86400.0


def alerts(w):
    if not os.path.exists(w.cfg.alerts):
        return []
    return [json.loads(line) for line in open(w.cfg.alerts)]


def orphan_alerts(w):
    return [a for a in alerts(w) if a["kind"] == "orphan_stubs_removed"]


def events(w, kind="orphan_stub_removed"):
    return [e for e in w.state.evlog if e[1] == kind]


def make_orphan(w, id, rk, age_days=10, size=100, stub=None, manifest_stub=None):
    """A failed / "L replaced" row: L is a regular file (the arr's new one), the stub
    sits under the stub root and the manifest names it."""
    lib = w.movie(rk)
    open(lib, "w").write("new bytes")
    stub = stub or str(w.tmp / f"{id}.mkv")
    os.makedirs(os.path.dirname(stub), exist_ok=True)
    with open(stub, "wb") as f:
        f.write(b"x" * size)
    man = w.tmp / f"{id}.json"
    man.write_text(json.dumps({"id": id, "stub_path": manifest_stub or stub}))
    w.row(id, rk, lib, "failed", stub_path=stub, restore_note="L replaced")
    w.state.rows[id]["updated_ts"] = NIGHT - age_days * DAY
    return lib, stub, str(man)


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    world.holders = []
    world.runner.deps.open_holders = lambda p: (world.calls.append(("open", p)), world.holders)[1]
    return world


def kept(w, id, lib, stub, man):
    assert os.path.exists(stub) and os.path.exists(man)
    assert open(lib).read() == "new bytes"
    assert w.state.rows[id]["restore_note"] == "L replaced"
    assert events(w) == [] and orphan_alerts(w) == []


def test_grace_not_reached_keeps_everything(w):
    lib, stub, man = make_orphan(w, "o1", 1, age_days=6)
    w.run()
    kept(w, "o1", lib, stub, man)


def test_grace_reached_removes_stub_and_manifest_only(w):
    lib, stub, man = make_orphan(w, "o1", 1, age_days=8, size=123)
    w.run()
    assert not os.path.exists(stub) and not os.path.exists(man)
    assert open(lib).read() == "new bytes"  # L is never touched
    row = w.state.rows["o1"]
    assert row["state"] == "failed" and row["restore_note"] == "orphan cleaned"
    assert events(w) == [("o1", "orphan_stub_removed", {"id": "o1", "size": 123})]
    # handled once: a later pass does nothing more
    w.clock.t += 60
    w.run()
    assert len(events(w)) == 1 and len(orphan_alerts(w)) == 1


def test_stub_with_two_links_is_kept(w):
    lib, stub, man = make_orphan(w, "o1", 1)
    os.link(stub, str(w.tmp / "other-name.mkv"))
    w.run()
    kept(w, "o1", lib, stub, man)


def test_l_a_tierfs_symlink_again_is_kept(w):
    lib, stub, man = make_orphan(w, "o1", 1)
    os.unlink(lib)
    os.symlink("/tfs/o1.mkv", lib)  # promote or restore put the symlink back
    w.run()
    assert os.path.exists(stub) and os.path.exists(man) and os.path.islink(lib)
    assert w.state.rows["o1"]["restore_note"] == "L replaced"
    assert events(w) == [] and orphan_alerts(w) == []


def test_l_symlink_appearing_during_the_open_check_is_kept(w):
    lib, stub, man = make_orphan(w, "o1", 1)

    def holders(p):
        os.unlink(lib)
        os.symlink("/tfs/o1.mkv", lib)  # the re-check right before deleting sees it
        return []

    w.runner.deps.open_holders = holders
    w.run()
    assert os.path.exists(stub) and os.path.exists(man) and events(w) == []


def test_stub_outside_the_roots_is_kept(w):
    sub = str(w.tmp / "elsewhere" / "o1.mkv")
    lib, stub, man = make_orphan(w, "o1", 1, stub=sub)
    w.run()
    kept(w, "o1", lib, stub, man)
    assert not [c for c in w.calls if c[0] == "open"]


def test_stub_not_named_by_id_is_kept(w):
    lib, stub, man = make_orphan(w, "o1", 1, stub=str(w.tmp / "someone-else.mkv"))
    w.run()
    kept(w, "o1", lib, stub, man)


def test_manifest_stub_path_mismatch_is_kept(w):
    lib, stub, man = make_orphan(w, "o1", 1, manifest_stub=str(w.tmp / "x" / "o1.mkv"))
    w.run()
    kept(w, "o1", lib, stub, man)


def test_open_stub_is_kept(w):
    lib, stub, man = make_orphan(w, "o1", 1)
    w.holders = [-1]  # not clear
    w.run()
    kept(w, "o1", lib, stub, man)


def test_no_open_check_means_kept(w):
    lib, stub, man = make_orphan(w, "o1", 1)
    w.runner.deps.open_holders = None
    w.run()
    kept(w, "o1", lib, stub, man)


def test_grace_zero_turns_cleanup_off(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, orphan_grace_days=0)
    w.runner.deps.open_holders = lambda p: []
    lib, stub, man = make_orphan(w, "o1", 1, age_days=400)
    w.run()
    kept(w, "o1", lib, stub, man)


def test_dry_run_changes_nothing(tmp_path, monkeypatch, caplog):
    w = World(tmp_path, monkeypatch, apply=False)
    w.runner.deps.open_holders = lambda p: []
    lib, stub, man = make_orphan(w, "o1", 1)
    before = {k: dict(v) for k, v in w.state.rows.items()}
    with caplog.at_level(logging.INFO, logger="tiering.runner"):
        w.run()
    assert "would remove" in caplog.text
    assert w.state.rows == before and w.state.evlog == []
    assert os.path.exists(stub) and os.path.exists(man) and open(lib).read() == "new bytes"
    assert not os.path.exists(w.cfg.alerts)


def test_alert_once_per_pass_with_count_and_bytes(w):
    make_orphan(w, "o1", 1, age_days=9, size=100)
    make_orphan(w, "o2", 2, age_days=30, size=250)
    make_orphan(w, "young", 3, age_days=1, size=999)
    w.run()
    a = orphan_alerts(w)
    assert len(a) == 1 and a[0]["count"] == 2 and a[0]["bytes_freed"] == 350
    assert sorted(e[0] for e in events(w)) == ["o1", "o2"]
    assert os.path.exists(w.tmp / "young.mkv")
    w.clock.t += 60
    w.run()
    assert len(orphan_alerts(w)) == 1


def test_config_env_default_and_zero():
    assert Config.from_env({"TIERING_DB": "/x/t.db"}).orphan_grace_days == 7.0
    assert Config.from_env({"TIERING_DB": "/x/t.db",
                            "TIERING_ORPHAN_GRACE_DAYS": "0"}).orphan_grace_days == 0.0
    assert Config.from_env({"TIERING_DB": "/x/t.db",
                            "TIERING_ORPHAN_GRACE_DAYS": "14"}).orphan_grace_days == 14.0


@pytest.mark.parametrize("how", ["missing", "empty", "dangling"])
def test_incomplete_l_keeps_stub_and_manifest(w, how):
    """The stub and manifest are all that is left of the exact copy: they stay when L is
    missing, empty or a foreign symlink, and one alert says so."""
    lib, stub, man = make_orphan(w, "o1", 1, age_days=8)
    os.unlink(lib)
    if how == "empty":
        open(lib, "w").close()
    elif how == "dangling":
        os.symlink("/nonexistent/other", lib)
    w.run()
    w.clock.t += 60
    w.run()
    assert os.path.exists(stub) and os.path.exists(man)
    assert events(w) == [] and orphan_alerts(w) == []
    assert [a["kind"] for a in alerts(w)].count("orphan_l_incomplete") == 1


def test_restored_row_with_another_name_at_l_counts_as_complete(w):
    """A restored row's L is the restore path's release, maybe under another name in the same folder."""
    lib, stub, man = make_orphan(w, "o1", 1, age_days=8)
    folder = os.path.dirname(lib)
    os.unlink(lib)
    stem = os.path.splitext(os.path.basename(lib))[0]
    with open(os.path.join(folder, stem + " Other.Release.mkv"), "w") as f:
        f.write("restored bytes")
    w.state.rows["o1"]["restore_note"] = "restored from the restore path"
    w.run()
    assert not os.path.exists(stub) and not os.path.exists(man)


@pytest.mark.parametrize("gone", ["stub", "stub and manifest"])
def test_a_cleanup_stopped_after_its_unlink_is_finished(w, gone):
    # killed between the unlink and the row's update: the rest went nowhere, and the new file at L
    # stayed out of register because the row still named its path
    lib, stub, man = make_orphan(w, "o1", 1, age_days=8)
    chunks = man[:-len(".json")] + ".chunks"
    open(chunks, "w").close()
    os.unlink(stub)
    if gone != "stub":
        os.unlink(man)
    w.run()
    assert not os.path.exists(man) and not os.path.exists(chunks)
    row = w.state.rows["o1"]
    assert row["restore_note"] == "orphan cleaned" and row["lib_path"] is None
    assert open(lib).read() == "new bytes"
    assert events(w) == [("o1", "orphan_stub_removed", {"id": "o1", "size": 0})]


def test_a_missing_stub_with_no_complete_l_or_no_disk_keeps_the_manifest(w):
    lib, stub, man = make_orphan(w, "o1", 1, age_days=8)
    os.unlink(stub)
    os.unlink(lib)
    w.run()
    assert os.path.exists(man) and w.state.rows["o1"]["restore_note"] == "L replaced"
    empty = w.tmp / "unmounted"
    empty.mkdir()
    w.cfg.stub_roots = str(empty)
    assert w.runner._orphan_stub({"id": "o1", "stub_path": str(empty / "o1.mkv")}, ".mkv")[0] is None


def test_restored_row_with_nothing_at_l_is_kept(w):
    lib, stub, man = make_orphan(w, "o1", 1, age_days=8)
    os.unlink(lib)
    w.state.rows["o1"]["restore_note"] = "restored from the restore path"
    w.run()
    assert os.path.exists(stub) and os.path.exists(man)


def test_restored_row_with_only_a_sidecar_of_its_name_is_kept(w):
    # the restored file went away again and a picture and a subtitle with L's stem stayed: that is
    # not media at L, so what is left of the exact copy stays
    lib, stub, man = make_orphan(w, "o1", 1, age_days=8)
    folder = os.path.dirname(lib)
    os.unlink(lib)
    stem = os.path.splitext(os.path.basename(lib))[0]
    for name in (stem + "-thumb.jpg", stem + ".en.ass", stem + ".mkv.part"):
        with open(os.path.join(folder, name), "w") as f:
            f.write("not the film")
    w.state.rows["o1"]["restore_note"] = "restored from the restore path"
    w.run()
    assert os.path.exists(stub) and os.path.exists(man)


def _retired_by_a_substitute(w, id="o1", nid="n1", event=True, new_state="offloaded"):
    """What substitute.py leaves: the old row failed / restored with lib_path '<dir>/.dead-<id>-<name>',
    L is a tierfs link of the new row."""
    lib = w.movie(1)
    d = os.path.dirname(lib)
    os.makedirs(d, exist_ok=True)
    os.symlink(f"/tfs/{nid}.mkv", lib)
    w.state.rows[nid] = dict(id=nid, rating_key="1", lib_path=lib, state=new_state, size=1,
                             sha256="aa", updated_ts=0)
    stub = str(w.tmp / f"{id}.mkv")
    with open(stub, "wb") as f:
        f.write(b"x" * 50)
    man = w.tmp / f"{id}.json"
    man.write_text(json.dumps({"id": id, "stub_path": stub}))
    w.state.rows[id] = dict(id=id, rating_key=None, lib_path=os.path.join(d, f".dead-{id}-m1.mkv"),
                            state="failed", size=50, sha256="aa", stub_path=stub,
                            restore_note="restored from the restore path",
                            updated_ts=NIGHT - 10 * DAY)
    if event:
        w.state.log_event(None, id, "release_dead", {"replaced_by": nid})
    return stub, str(man)


def test_a_row_a_substitute_retired_loses_its_stub_once_the_new_row_serves_l(w):
    stub, man = _retired_by_a_substitute(w)
    w.run()
    assert not os.path.exists(stub) and not os.path.exists(man)
    assert w.state.rows["o1"]["restore_note"] == "orphan cleaned"


def test_a_retired_row_keeps_its_stub_when_the_replacing_row_is_not_known_or_failed(w):
    stub, man = _retired_by_a_substitute(w, event=False)
    w.run()
    assert os.path.exists(stub) and os.path.exists(man)
    w.state.log_event(None, "o1", "release_dead", {"replaced_by": "n1"})
    w.state.rows["n1"]["state"] = "failed"
    w.run()
    assert os.path.exists(stub) and os.path.exists(man)


def test_a_successor_id_that_is_only_a_prefix_of_the_links_id_is_not_the_successor(w):
    """L links to row n10; the retired row names n1 as its successor: n10 is not n1."""
    stub, man = _retired_by_a_substitute(w, nid="n1")
    lib = w.state.rows["n1"]["lib_path"]
    os.unlink(lib)
    os.symlink("/tfs/n10.mkv", lib)
    w.run()
    assert os.path.exists(stub) and os.path.exists(man)


def test_a_swapped_out_original_is_kept_while_its_substitute_is_not_proven(w):
    lib, stub, man = make_orphan(w, "o1", 1, age_days=30, size=50)
    w.runner.deps.original_held = lambda db, id: id == "o1"
    w.run()
    kept(w, "o1", lib, stub, man)
    w.runner.deps.original_held = lambda db, id: False
    w.run()
    assert not os.path.exists(stub)  # proven: the normal grace rules apply


def test_a_name_swap_between_two_tracked_rows_frees_no_stub(w, monkeypatch):
    # an arr name swap: each row's path now holds the other row's tierfs link. Neither L was
    # replaced by new media, and each row's own link, at the other path, still needs its stub:
    # neither row is failed as "L replaced", so the orphan cleanup never frees a live stub
    pa, pb = w.movie(1), w.movie(2)
    stubs, mans = {}, {}
    for id, rk, p in (("a", 1, pa), ("b", 2, pb)):
        stubs[id] = str(w.tmp / f"{id}.mkv")
        with open(stubs[id], "wb") as f:
            f.write(b"x" * 100)
        mans[id] = w.tmp / f"{id}.json"
        mans[id].write_text(json.dumps({"id": id, "stub_path": stubs[id]}))
        w.row(id, rk, p, "offloaded", stub_path=stubs[id])
    os.unlink(pa)
    os.unlink(pb)
    os.symlink("/tfs/b.mkv", pa)
    os.symlink("/tfs/a.mkv", pb)
    w.run()
    w.clock.t += 8 * DAY  # past the orphan grace
    w.run()
    for id in ("a", "b"):
        assert w.state.rows[id]["state"] == "offloaded"
        assert os.path.exists(stubs[id]) and os.path.exists(mans[id])
    assert events(w) == [] and orphan_alerts(w) == []
    assert sorted(a["id"] for a in alerts(w) if a["kind"] == "l_shuffle") == ["a", "b"]
    w2 = World(w.tmp, monkeypatch)  # a restart: the alerts file says both were alerted
    w2.state = w2.runner.state = w2.runner.deps.state = w.state
    w2.items = w.items
    w2.clock.t = w.clock.t + 3600
    w2.run()
    assert sorted(a["id"] for a in alerts(w2) if a["kind"] == "l_shuffle") == ["a", "b"]
    assert all(w.state.rows[id]["state"] == "offloaded" for id in ("a", "b"))


def test_a_row_whose_link_was_renamed_with_a_file_at_its_old_name_is_not_replaced(w):
    # a renumber: the row's own link now has another name in the folder and a whole file took the
    # old one. The stub still plays through that link: the row is not failed as "L replaced" (the
    # orphan cleanup would free the stub and leave a dangling link); lib_path follows the link
    w.state.by_path = lambda db, p: next((dict(r) for r in w.state.rows.values() if r["lib_path"] == p), None)
    w.state.note_only_follow = lambda db, old, new: None
    lib = w.movie(1)
    stub = str(w.tmp / "a.mkv")
    with open(stub, "wb") as f:
        f.write(b"x" * 100)
    man = w.tmp / "a.json"
    man.write_text(json.dumps({"id": "a", "stub_path": stub}))
    w.row("a", 1, lib, "offloaded", stub_path=stub)
    moved = os.path.join(os.path.dirname(lib), "renamed.mkv")
    os.rename(lib, moved)
    with open(lib, "w") as f:
        f.write("another file")
    w.run()
    w.clock.t += 8 * DAY  # past the orphan grace
    w.run()
    row = w.state.rows["a"]
    assert row["state"] == "offloaded" and row["lib_path"] == moved
    assert os.path.exists(stub) and os.path.exists(man) and os.readlink(moved) == "/tfs/a.mkv"
    assert events(w) == [] and orphan_alerts(w) == []


def test_a_replaced_row_whose_link_has_another_name_in_the_folder_keeps_its_stub(w):
    # a row failed as "L replaced" before its link was found under another name: the stub stays
    lib, stub, man = make_orphan(w, "o1", 1)
    os.symlink("/tfs/o1.mkv", os.path.join(os.path.dirname(lib), "renamed.mkv"))
    w.run()
    kept(w, "o1", lib, stub, man)


@pytest.mark.parametrize("gone", [False, True])
def test_an_l_that_cannot_be_read_or_went_away_mid_pass_is_not_failed_as_replaced(w, monkeypatch, gone):
    # the link is intact but its read fails (a disk error), or L went away after the pass listed it
    # (a disk dropping): neither is new media at L, and a failed row would error its players
    lib = w.movie(1)
    w.row("a", 1, lib, "offloaded")
    real = os.readlink

    def readlink(p, *a, **k):
        if p != lib:
            return real(p, *a, **k)
        if gone:
            os.unlink(lib)
            raise FileNotFoundError(2, "No such file or directory")
        raise OSError(5, "Input/output error")
    w.run()
    monkeypatch.setattr(os, "readlink", readlink)
    w.runner._reconcile(w.runner.db(), w.state.list_files(None), w.clock())
    assert w.state.rows["a"]["state"] == "offloaded" and w.state.rows["a"].get("restore_note") != "L replaced"
    assert "l_replaced" not in [e[1] for e in w.state.evlog]


def test_an_archive_on_another_rows_backup_list_stays_when_the_orphan_is_cleaned(w):
    # archives are content-addressed: the retired row and a live row of the same title name the same
    # release's file, the live one only as a later entry of its backup list (no row column holds it).
    # Removing it would make the nightly check call a working backup dead.
    nzb_dir = w.tmp / "nzb"
    nzb_dir.mkdir()
    shared, own = str(nzb_dir / "shared.nzb.gz"), str(nzb_dir / "own.nzb.gz")
    for p in (shared, own):
        with open(p, "w") as f:
            f.write("x")
    w.row("live", 2, w.movie(2), "offloaded")
    w.state.kv["backups:live"] = {"list": [{"nzb": str(nzb_dir / "first.nzb.gz")}, {"nzb": shared}], "dead": []}
    w.row("o1", 1, w.movie(1), "failed", restore_note="L replaced", nzb_path=own, nzb_path2=shared)
    w.runner._orphan_nzbs(w.runner.db(), dict(w.state.rows["o1"]))
    assert os.path.exists(shared) and not os.path.exists(own)
