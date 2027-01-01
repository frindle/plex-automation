"""The runner side of the nightly check and the automatic re-download."""
import dataclasses
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", ".."))

from fakes_intake import FakeArr  # noqa: E402
from offload.runner import Config  # noqa: E402
from test_runner_contract import WEEK, Rig, Res  # noqa: E402
from test_weekly import ids_for  # noqa: E402
from tiering.offload import state as st  # noqa: E402
from tiering.offload import weekly  # noqa: E402
from tiering.offload.register import ArrClient  # noqa: E402

DAY = 86400


def _call_counter(r, calls, **extra):
    def fn(db, **kw):
        calls.append(kw)
        return weekly.run_weekly(db, stat_primary=r.e.checkers()[0], stat_secondary=r.e.checkers()[1],
                                 indexers=r.e.indexers, report_path=r.e.report, state=st,
                                 now=r.clock(), **kw)
    return fn


def test_check_runs_nightly_not_weekly(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    try:
        runs = []
        r.deps.weekly = lambda db: runs.append(r.clock()) or r.weekly(db)
        r.run()
        assert len(runs) == 1
        r.clock.t += 20 * 3600
        r.run()
        assert len(runs) == 1, "not due after 20 hours"
        r.clock.t += 4 * 3600
        r.run()
        assert len(runs) == 2, "due a day after the last start"
        assert st.kv_get(r.db, "weekly_last_ts") == r.clock.t, "the start time is stored"
    finally:
        r.close()


def test_a_slightly_late_start_does_not_skip_a_night(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    try:
        runs = []
        r.deps.weekly = lambda db: runs.append(1) or r.weekly(db)
        r.run()
        r.clock.t += 23.5 * 3600  # the window opens a little earlier than yesterday
        r.run()
        assert len(runs) == 2
    finally:
        r.close()


def test_cadence_follows_the_setting(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, check_every_h=48.0)
    try:
        runs = []
        r.deps.weekly = lambda db: runs.append(1) or r.weekly(db)
        r.run()
        r.clock.t += 30 * 3600
        r.run()
        assert len(runs) == 1
        r.clock.t += 19 * 3600
        r.run()
        assert len(runs) == 2
    finally:
        r.close()


def test_worker_passes_budget_summary_and_hook_and_stores_the_cursor(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, check_max_h=2.0)
    try:
        calls = []

        def weekly_fn(db, budget_s=None, summary=None, lost_hook=None):
            calls.append((budget_s, summary is not None, lost_hook is not None))
            summary.update(finished=False, unreached=["x", "y"])

        r.deps.weekly = weekly_fn
        r.run()
        assert calls == [(7200.0, True, True)]
        cur = st.kv_get(r.db, "weekly_cursor")
        assert cur["finished"] is False and cur["unreached"] == 2
    finally:
        r.close()


def test_config_env_defaults_and_settings():
    c = Config.from_env({"TIERING_DB": "x"})
    assert (c.check_every_h, c.check_max_h, c.auto_redownload, c.redownload_max) == (24.0, 4.0, True, 3)
    c = Config.from_env({"TIERING_DB": "x", "TIERING_CHECK_EVERY_H": "12", "TIERING_CHECK_MAX_H": "1.5",
                         "TIERING_AUTO_REDOWNLOAD": "0", "TIERING_REDOWNLOAD_MAX_PER_NIGHT": "5"})
    assert (c.check_every_h, c.check_max_h, c.auto_redownload, c.redownload_max) == (12.0, 1.5, False, 5)


# ------------------------------------------------------------------ lost files


def _lost_rig(tmp_path, monkeypatch, **cfg):
    """A Rig whose row Alpha has a real tierfs-style symlink and an arr that holds it."""
    cfg.setdefault("confirm_delay_s", 3600.0)
    r = Rig(tmp_path, monkeypatch, **cfg)
    rid = f"{0:016x}"
    lib = tmp_path / "lib" / "Alpha.mkv"
    lib.parent.mkdir()
    os.symlink(f"/tfs/{rid}.mkv", lib)
    assert st.update_if(r.db, rid, "offloaded", lib_path=str(lib), kind="movie", imdb_id="tt100")
    arr = FakeArr(movies=[{"id": 1, "title": "Alpha", "monitored": True, "hasFile": True,
                           "imdbId": "tt100", "movieFile": {"id": 10, "path": str(lib)}}])
    from tiering.offload import redownload as rdl
    arrs = rdl.Arrs([ArrClient(arr.url, arr.key)], [])

    def weekly_fn(db, **kw):
        p, s = r.e.checkers()
        try:
            return weekly.run_weekly(db, stat_primary=p, stat_secondary=s, indexers=r.e.indexers,
                                     report_path=r.e.report, state=st, now=r.clock(), **kw)
        finally:
            p.close()
            s.close()

    from tiering.offload import lostcheck

    class _Reader:
        def size(self, path):
            return 1

    mid = ids_for("Alpha")[3]
    r.reread_ok = False  # what a later read of the failed chunk gives

    def stat_nzb(path):  # the exact NZB's articles, asked of each provider
        return {"primary": "ok" if mid in r.e.prim.ids else "missing",
                "secondary": "ok" if mid in r.e.sec.ids else "missing"}

    def confirm_exact(db, row):
        row = {**row, "nzb_path": "exact.nzb", "remote_path": "/remote/Alpha.mkv"}
        return lostcheck.confirm(db, row, state=st, reader=_Reader(), importer=None,
                                 manifest_dir=None, stat_nzb=stat_nzb,
                                 recheck=lambda d, rw, off: "right" if r.reread_ok else "wrong", read_nzb=None)

    r.deps = dataclasses.replace(r.deps, weekly=weekly_fn, arrs=lambda: arrs,
                                 altmount_ok=lambda: True, confirm_exact=confirm_exact)
    r.runner.deps = r.deps
    return r, rid, lib, arr


def test_l_check_is_strict(tmp_path, monkeypatch):
    r, rid, lib, arr = _lost_rig(tmp_path, monkeypatch)
    try:
        row = st.get(r.db, rid)
        assert r.runner._l_is_symlink_ours(row) is True
        lib.unlink()
        os.symlink("/elsewhere/other.mkv", lib)
        assert r.runner._l_is_symlink_ours(row) is False, "another link"
        lib.unlink()
        lib.write_text("real media")
        assert r.runner._l_is_symlink_ours(row) is False, "a real file is never ours"
        lib.unlink()
        os.symlink(f"/not-the-mount/{rid}.mkv", lib)
        assert r.runner._l_is_symlink_ours(row) is False, "not into the tierfs mount"
    finally:
        arr.close()
        r.close()


def _check_first(r):
    """Run the nightly check to its end before the pass plans anything. Started inside the pass, its
    thread flags the row at an arbitrary moment: if that is before the pass plans its promotes (a
    loaded box), the rig's promote makes the row whole and the test sees another outcome."""
    r.runner._weekly(r.runner.db(), r.clock())
    r.runner.join()


def _lose(r):
    mid = ids_for("Alpha")[3]
    r.e.prim.ids.discard(mid)
    r.e.sec.ids.discard(mid)
    return mid


def test_incident_gone_article_is_confirmed_twice_before_the_arr_is_asked(tmp_path, monkeypatch):
    """The incident path: the nightly check sees an article gone on every provider. Nothing is
    deleted that night; an hour or more later the same verdict holds and the arr is asked."""
    r, rid, lib, arr = _lost_rig(tmp_path, monkeypatch)
    try:
        # no restore path to be found: the arr is the only way back
        monkeypatch.setattr(weekly, "score_with_packs", lambda *a, **k: {
            "count": 0, "unsure": False, "partial": False, "note": "no restore path"})
        _lose(r)
        _check_first(r)
        r.run()
        assert arr.deleted == [] and arr.commands == [], "one verdict is never enough"
        assert os.path.islink(lib) and st.get(r.db, rid)["state"] == "offloaded"
        r.clock.t += 600
        r.run()
        assert arr.deleted == [], "the second verdict must come later"
        r.clock.t += 3600
        r.run()
        assert arr.deleted == ["/api/v3/moviefile/10"]
        assert arr.commands == [{"name": "MoviesSearch", "movieIds": [1]}]
        row = st.get(r.db, rid)
        assert row["state"] == "failed" and row["restore_note"].startswith("lost: re-download requested")
        kinds = [e["kind"] for e in st.events(r.db, rid)]
        assert "lost_unconfirmed" in kinds and "redownload_requested" in kinds
    finally:
        arr.close()
        r.close()


def test_a_transient_miss_that_reads_right_again_never_leads_to_lost(tmp_path, monkeypatch):
    r, rid, lib, arr = _lost_rig(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(weekly, "score_with_packs", lambda *a, **k: {
            "count": 0, "unsure": False, "partial": False, "note": "no restore path"})
        mid = _lose(r)
        _check_first(r)
        r.run()
        r.e.prim.ids.add(mid)  # the provider answers again
        r.e.sec.ids.add(mid)
        r.reread_ok = True
        r.clock.t += 7200
        r.run()
        assert arr.deleted == [] and arr.commands == []
        assert st.get(r.db, rid)["state"] == "offloaded" and os.path.islink(lib)
        assert r.runner._redl.pending(r.db) == {}, "dropped, not stuck"
    finally:
        arr.close()
        r.close()


def test_gone_article_with_a_restore_path_is_restored_and_deletes_nothing(tmp_path, monkeypatch):
    _restore_path_scenario(tmp_path, monkeypatch, auto_restore=True)


def test_restore_path_is_used_with_the_default_config_too(tmp_path, monkeypatch):
    """TIERING_AUTO_RESTORE defaults to off; a confirmed lost row with a live restore path is still
    swapped to it, never sent to the arr delete, and never counted toward mass_loss."""
    assert Config.from_env({"TIERING_DB": "x"}).auto_restore is False
    _restore_path_scenario(tmp_path, monkeypatch)


@pytest.mark.parametrize("who", ["nobody", "a page open"])
def test_the_arrs_replacement_waits_for_room_in_the_days_copies_unless_somebody_opened_it(tmp_path, monkeypatch, who):
    r, rid, _lib, arr = _lost_rig(tmp_path, monkeypatch)
    try:
        monkeypatch.setenv("TIERING_SWAP_GB_PER_DAY", "100")
        monkeypatch.setattr(weekly, "score_with_packs", lambda *a, **k: {
            "count": 0, "unsure": False, "partial": False, "note": "no restore path"})
        arr.releases = [{"guid": "g1", "title": "release", "rejected": False, "size": 9_000_000_000}]
        st.kv_set(r.db, "swap_bytes", [[r.clock.t + 3600, 92_000_000_000]])
        _lose(r)
        _check_first(r)
        r.run()
        r.clock.t += 7200
        r.run()
        assert arr.deleted == [] and arr.commands == []
        if who != "nobody":
            monkeypatch.setattr(r.runner, "_head_start", lambda id: False)  # the rebuild finds nothing either
            r.runner._hand_lost(r.db, [{"id": rid, "title": "Alpha", "articles": 1}], {}, page=True)
            r.runner.join()
            r.clock.t += 600
        else:
            r.clock.t += 86400
        r.run()
        assert arr.deleted == ["/api/v3/moviefile/10"]
        assert [n for t, n in st.kv_get(r.db, "swap_bytes")] == ([9_000_000_000] if who == "nobody" else [92_000_000_000])
    finally:
        arr.close()
        r.close()


def _restore_path_scenario(tmp_path, monkeypatch, **cfg):
    restored = []

    def swap(db, row, apply, keep_name=True, plex_idle=None):
        restored.append(row["id"])
        st.update_if(db, row["id"], "offloaded", state="failed", restore_note="restored from the restore path")
        return Res(True, "failed")

    def restore(*a, **k):
        raise AssertionError("the whole file is fetched only for somebody who waits for a picture")
    r, rid, lib, arr = _lost_rig(tmp_path, monkeypatch, **cfg)
    try:
        r.deps.restore, r.deps.substitute = restore, swap
        monkeypatch.setattr(r.runner, "_plex_idle", lambda row: True)
        _lose(r)
        _check_first(r)
        r.run()
        row = st.get(r.db, rid)
        assert row["nzb_path2"] and (row["restore_score"] or 0) > 0, "the weekly check found a restore path"
        assert restored == [] and arr.deleted == []
        r.clock.t += 7200
        r.run()
        assert restored == [rid], "swapped to its backup once the loss was confirmed"
        r.clock.t += 600
        r.run()
        assert arr.deleted == [] and arr.commands == []
        assert r.runner._redl.pending(r.db) == {}, "a restored row is not left pending"
        assert "mass_loss" not in [json.loads(x)["kind"] for x in open(r.cfg.alerts)]
    finally:
        arr.close()
        r.close()


def test_all_rejected_releases_mean_the_arr_file_stays(tmp_path, monkeypatch):
    r, rid, lib, arr = _lost_rig(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(weekly, "score_with_packs", lambda *a, **k: {
            "count": 0, "unsure": False, "partial": False, "note": "no restore path"})
        arr.releases = [{"guid": "g1", "title": "release", "rejected": True}]
        _lose(r)
        _check_first(r)
        r.run()
        r.clock.t += 7200
        r.run()
        assert arr.deleted == [] and os.path.islink(lib)
        assert st.get(r.db, rid)["state"] == "offloaded"
        assert "lost_no_way_back" in [json.loads(x)["kind"] for x in open(r.cfg.alerts)]
    finally:
        arr.close()
        r.close()


def test_provider_unknown_night_deletes_nothing(tmp_path, monkeypatch):
    r, rid, lib, arr = _lost_rig(tmp_path, monkeypatch)
    try:
        mid = ids_for("Alpha")[3]
        r.e.prim.ids.discard(mid)
        r.e.sec.ids.discard(mid)
        r.e.sec.refuse_auth = True
        _check_first(r)
        r.run()
        # the nightly thread can flag the row before this pass plans its promotes (the rig's promote
        # then makes it whole) or after; either way nothing is deleted
        assert arr.deleted == [] and st.get(r.db, rid)["state"] in ("offloaded", "whole")
    finally:
        arr.close()
        r.close()


def test_dry_run_never_acts(tmp_path, monkeypatch):
    r, rid, lib, arr = _lost_rig(tmp_path, monkeypatch, apply=False)
    try:
        mid = ids_for("Alpha")[3]
        r.e.prim.ids.discard(mid)
        r.e.sec.ids.discard(mid)
        r.run()
        assert arr.deleted == [] and arr.commands == []
    finally:
        arr.close()
        r.close()


def test_kill_switch_turns_the_redownload_off(tmp_path, monkeypatch):
    r, rid, lib, arr = _lost_rig(tmp_path, monkeypatch, auto_redownload=False)
    try:
        mid = ids_for("Alpha")[3]
        r.e.prim.ids.discard(mid)
        r.e.sec.ids.discard(mid)
        r.run()
        assert arr.deleted == []
    finally:
        arr.close()
        r.close()


def test_promote_mismatch_on_every_copy_ends_as_lost(tmp_path, monkeypatch):
    r, rid, lib, arr = _lost_rig(tmp_path, monkeypatch)
    try:
        def promote(db, row, apply):
            r.calls.append(row["id"])
            st.set_state(db, row["id"], "failed")
            return Res(False, "failed", reason="chunk mismatch")

        r.deps.promote = promote
        r.runner.flagged.add(rid)
        st.log_event(r.db, rid, "weekly_flag", {"reasons": ["x"]})
        monkeypatch.setattr(weekly, "score_with_packs", lambda *a, **k: {
            "count": 0, "unsure": False, "partial": False, "note": "no restore path"})
        _lose(r)
        r.run()
        assert r.calls == [rid]
        assert r.runner.flagged == set()
        # marked lost, confirmed later, and only then acted on
        assert "lost_exact_file" in [e["kind"] for e in st.events(r.db, rid)]
        assert arr.deleted == []
        r.clock.t += 3700
        r.run()
        r.clock.t += 3700
        r.run()
        assert arr.deleted == ["/api/v3/moviefile/10"]
        assert r.runner._redl.pending(r.db) == {}
    finally:
        arr.close()
        r.close()


def test_pending_lost_row_gets_no_new_promote(tmp_path, monkeypatch):
    r, rid, lib, arr = _lost_rig(tmp_path, monkeypatch)
    try:
        r.runner.redownloader().mark_lost(r.db, rid, "b", "test")
        r.runner.flagged.add(rid)
        r.runner.lost_hold = {rid}
        r.run()
        assert r.calls == []
    finally:
        arr.close()
        r.close()




def test_the_real_id_lock_stops_the_delete_while_a_promote_holds_the_row(tmp_path, monkeypatch):
    """A promote holds ops._id_lock (a flock on another fd): the re-download waits and deletes nothing
    until it is released."""
    import fcntl
    from tiering.offload import ops
    r, rid, lib, arr = _lost_rig(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(weekly, "score_with_packs", lambda *a, **k: {
            "count": 0, "unsure": False, "partial": False, "note": "no restore path"})
        r.deps = dataclasses.replace(r.deps, id_lock=ops._id_lock)
        r.runner.deps = r.deps
        _lose(r)
        _check_first(r)
        r.run()
        r.clock.t += 3600 + 600
        fd = os.open(os.path.join(ops._lock_dir(r.db), f"{rid}.lock"), os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the promote's lock, held from another fd
        try:
            r.run()
            r.clock.t += 600
            r.run()
            assert arr.deleted == [] and arr.commands == []
            assert os.path.islink(lib) and st.get(r.db, rid)["state"] == "offloaded"
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        r.clock.t += 600
        r.run()
        assert arr.deleted == ["/api/v3/moviefile/10"]
    finally:
        arr.close()
        r.close()


def test_a_redownloaded_row_whose_l_is_gone_is_not_marked_lost_again(tmp_path, monkeypatch):
    """After a re-download the arr's file has another name: the old row's L is missing. The row (note
    'lost: re-downloaded') must not go back through the lost flow, which would delete the new file."""
    from tiering.offload import redownload as rdl
    r, rid, lib, arr = _lost_rig(tmp_path, monkeypatch)
    try:
        rd = r.runner.redownloader()
        lib.unlink()
        assert st.update_if(r.db, rid, "offloaded", state="failed", restore_note=rdl.NOTE_DONE)
        r.runner._lost_missing_l(r.db, [st.get(r.db, rid)])
        assert rd.pending(r.db) == {}
        assert st.update_if(r.db, rid, "failed", restore_note="lost: re-download requested")
        r.runner._lost_missing_l(r.db, [st.get(r.db, rid)])
        assert rid in rd.pending(r.db), "another lost row with L missing still goes to the flow"
    finally:
        arr.close()
        r.close()


def test_auto_restore_does_not_run_beside_a_lost_flow_restore_of_the_same_id(tmp_path, monkeypatch):
    r, rid, lib, arr = _lost_rig(tmp_path, monkeypatch, auto_restore=True)
    try:
        calls = []

        def restore(db, row, apply, keep_name=True):
            calls.append((row["id"], tuple(sorted(r.runner.restore_running))))
            return Res(True, "failed")
        r.deps.restore = restore
        r.runner.asked[rid] = r.clock()
        r.runner.restore_running.add(rid)  # a lost-flow restore of this id is running
        r.runner._auto_restore(rid, "bad_chunk")
        r.runner.join()
        assert calls == [], "the second restore would lose the id lock and count as a failed try"
        r.runner.restore_running.discard(rid)
        r.runner.restore_tried.discard(rid)
        r.runner._auto_restore(rid, "bad_chunk")
        r.runner.join()
        assert calls == [(rid, (rid,))], "an auto restore is itself listed as running"
        assert rid not in r.runner.restore_running
    finally:
        arr.close()
        r.close()


def test_a_restore_of_the_row_is_busy_and_another_file_at_l_is_told_apart(tmp_path, monkeypatch):
    """No confirm runs beside a lost-flow restore of the row (a "readable" verdict would flip the row
    under it). Another file at L is told apart from "cannot tell" as reconcile tells "L replaced"."""
    r, rid, lib, arr = _lost_rig(tmp_path, monkeypatch)
    try:
        rd = r.runner.redownloader()
        assert rd.busy(rid) is False
        r.runner.restore_running.add(rid)
        assert rd.busy(rid) is True
        r.runner.restore_running.discard(rid)
        row = st.get(r.db, rid)
        assert r.runner._l_foreign(row) is False, "this row's own link"
        lib.unlink()
        assert r.runner._l_foreign(row) is False, "nothing at L"
        os.symlink(f"/elsewhere/{rid}.mkv", lib)
        assert r.runner._l_foreign(row) is False, "the right name into another mount cannot be told"
        lib.unlink()
        os.symlink(f"/tfs/{1:016x}.mkv", lib)
        assert r.runner._l_foreign(row) is True, "another row's link"
        lib.unlink()
        lib.write_text("real media")
        assert r.runner._l_foreign(row) is True, "a real file"
    finally:
        arr.close()
        r.close()


def test_a_lost_row_whose_l_the_arr_replaced_leaves_the_flow_without_a_confirm(tmp_path, monkeypatch):
    """The arr imported a real file at L and register released the row's path (no lib_path, note
    're-downloaded'): the row leaves the pending list and is never confirmed again."""
    from tiering.offload import redownload as rdl
    r, rid, lib, arr = _lost_rig(tmp_path, monkeypatch)
    try:
        calls = []
        inner = r.deps.confirm_exact
        r.deps = dataclasses.replace(r.deps, confirm_exact=lambda db, row: calls.append(1) or inner(db, row))
        r.runner.deps = r.deps
        rd = r.runner.redownloader()
        assert st.update_if(r.db, rid, "offloaded", state="failed", restore_note=rdl.NOTE_PENDING)
        assert rd.mark_lost(r.db, rid, "b", "test")
        lib.unlink()
        lib.write_text("the arr's new file")
        assert st.update_if(r.db, rid, "failed", lib_path=None, restore_note=rdl.NOTE_DONE)
        for _ in range(12):
            r.clock.t += 600
            rd.retry_pending(r.db, r.clock())
        assert calls == [] and rd.pending(r.db) == {}
        assert lib.read_text() == "the arr's new file" and arr.deleted == []
    finally:
        arr.close()
        r.close()


def test_demotes_run_alongside_a_check_that_found_nothing(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    try:
        r.runner.complete = True
        r.run()  # a finished check: nothing else blocks
        assert r.runner._demote_block(r.clock()) == ""
        r.clock.t += WEEK
        r.runner.weekly_running, r.runner.weekly_trouble = True, ""
        assert r.runner._demote_block(r.clock()) == "", "running, nothing found: demotes go"
        r.runner._check_trouble("x")
        r.runner._check_trouble("y")
        assert r.runner._demote_block(r.clock()) == "the running check found trouble (x)"
        r.runner.weekly_running = False
        r.runner.weekly_last = r.clock()
        assert r.runner._demote_block(r.clock()) == ""
    finally:
        r.close()


def test_a_check_that_cannot_report_trouble_keeps_demotes_waiting(tmp_path, monkeypatch):
    import threading
    r = Rig(tmp_path, monkeypatch)
    try:
        r.runner.complete = True
        go = threading.Event()
        r.deps.weekly = lambda db: go.wait(10)
        r.runner._weekly(r.db, r.clock())
        assert r.runner.weekly_running and r.runner.weekly_trouble is None
        assert r.runner._demote_block(r.clock()) == "the weekly check has not finished"
        go.set()
    finally:
        r.close()


def test_a_failed_check_waiting_for_its_retry_blocks_demotes(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    try:
        r.runner.complete = True
        r.runner.weekly_trouble = ""
        r.runner.weekly_retry_at = r.clock() + 3600
        assert not r.runner.weekly_running
        assert r.runner._demote_block(r.clock()) == "the weekly check has not finished"
    finally:
        r.close()


def test_a_check_or_retry_thread_that_cannot_start_leaves_no_running_flag(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    try:
        def no_thread(target):
            raise RuntimeError("can't start new thread")
        r.runner._spawn = no_thread
        try:
            r.runner._weekly(r.db, r.clock())
        except RuntimeError:
            pass
        assert not r.runner.weekly_running  # the next pass starts the check; demotes are not held for good
        r.runner._redl = type("Rd", (), {"pending": lambda self, db: {"x": 1}})()
        try:
            r.runner._lost_pass(r.db, r.clock())
        except RuntimeError:
            pass
        assert not r.runner._lost_running
    finally:
        r.close()


def test_the_redownload_flow_books_in_the_ledger_of_new_copies_and_gives_back(tmp_path, monkeypatch):
    monkeypatch.setenv("TIERING_SWAP_GB_PER_DAY", "100")
    r, *_ = _lost_rig(tmp_path, monkeypatch)
    try:
        rd, gb, t0 = r.runner.redownloader(), 10 ** 9, r.runner.clock()
        assert [rd.room(r.db, n * gb, True) for n in (40, 101, 40, 40)] == [True, None, True, False]
        rd.unroom(r.db, 40 * gb, t0)
        assert [x[1] for x in st.kv_get(r.db, "swap_bytes")] == [40 * gb]
    finally:
        r.close()


@pytest.mark.parametrize("gb", [30, 120])
def test_a_lost_rows_swap_that_waits_for_room_is_noted_as_waiting(tmp_path, monkeypatch, gb):
    """So it is no part of a mass loss, and the swap queue leaves its room free: that of the backup, not of our file. One that
    is over a whole day's limit keeps nothing free, and is said once."""
    from tiering.offload import redownload as rdl, substitute as sub
    r, rid, *_ = _lost_rig(tmp_path, monkeypatch)
    try:
        rd = r.runner.redownloader()
        rd.mark_lost(r.db, rid, "b", "test")
        monkeypatch.setattr(r.runner, "_l_missing", lambda row: False)
        monkeypatch.setattr(r.runner, "_replace_on", lambda: True)
        monkeypatch.setattr(r.runner, "_replace_one", lambda id, why, head: sub._defer_until(
            r.runner._open(), id, sub.READS_SPENT, type("D", (), {"clock": r.runner.clock}), gb * 10 ** 9) or False)
        assert rd.room(r.db, 90 * 10 ** 9, True)
        assert r.runner._restore_start(r.db, {**st.get(r.db, rid), "size": 7}) == "started"
        r.runner.join()
        p = rd.pending(r.db)[rid]
        assert (p["needs"], p["too_big"]) == ((30 * 10 ** 9, None) if gb == 30 else (None, 120 * 10 ** 9))
        assert rdl.waiting(r.db) == (30 * 10 ** 9 if gb == 30 else 0) and r.runner._unmended(r.db) == set()
        kinds = [json.loads(x)["kind"] for x in open(r.cfg.alerts)] if os.path.exists(r.cfg.alerts) else []
        assert kinds.count("lost_no_way_back") == (gb == 120)
    finally:
        r.close()


@pytest.mark.parametrize("due", [True, False, "opened long ago"])
def test_a_lost_rows_swap_that_was_only_put_off_is_no_failed_try(tmp_path, monkeypatch, due):
    r = Rig(tmp_path, monkeypatch)
    try:
        told, r.runner.deps.substitute = [], lambda *a, **k: None
        heads, asked = [], {"x": {"asked": r.runner.clock() - (3601 if due == "opened long ago" else 3500)}} if due else {}
        r.runner._redl = type("Rd", (), {"pending": lambda self, db: asked, "restore_result": lambda self, db, id, ok, *a, **k: told.append((id, ok))})()
        monkeypatch.setattr(r.runner, "_replace_one", lambda id, why, head: heads.append(head) or False)
        monkeypatch.setattr(r.runner, "_replace_due", lambda db, id: due)
        monkeypatch.setattr(r.runner, "_l_missing", lambda row: False)
        assert r.runner._restore_start(r.db, {"id": "x"}) == "started"
        r.runner.join()
        assert heads == [120.0 if due is True else None]  # somebody asked for it: as for a page open, the day's limit is not asked
        assert told == ([] if due else [("x", False)]) and "x" not in r.runner.restore_running
    finally:
        r.close()


@pytest.mark.parametrize("played", [True, False])
def test_a_remote_found_short_restores_at_once_for_a_play_also_one_that_just_stopped(tmp_path, monkeypatch, played):
    """The event is read after the promote has ended and taken its `watched` mark along. With nobody there the row goes
    to the lost flow, which swaps it to its backup."""
    r, rid, _lib, arr = _lost_rig(tmp_path, monkeypatch, auto_restore=True)
    try:
        nzb2 = tmp_path / "n2.nzb"
        nzb2.write_text("x")
        assert st.update_if(r.db, rid, "offloaded", nzb_path2=str(nzb2))
        restored = []

        def promote(db, row, apply, **k):
            st.update_if(db, rid, row["state"], state="failed", restore_note="remote permanently short")
            st.log_event(db, rid, "promote_short_remote", {"offset": 5})
            return Res(False, "failed", 0, "remote permanently short")

        def restore(db, row, apply, keep_name=True):
            restored.append(row["id"])
            st.update_if(db, rid, "failed", restore_note="restored from the restore path")
            return Res(True, "failed")
        r.deps.promote, r.deps.restore = promote, restore
        r.run()  # reads the events up to now
        if played:
            r.runner._want({"id": rid, "ts": r.clock(), "offset": 5000})
        else:
            r.runner.promote_running.add(rid)
            r.runner._promote_one(r.db, rid, None)
        r.runner.join()
        assert rid not in r.runner.watched and rid not in r.runner.promote_running and restored == []
        r.clock.t += 60
        r.run()
        r.runner.join()
        assert restored == ([rid] if played else []) and not r.runner.restore_running
        assert (rid in r.runner.redownloader().pending(r.db)) is not played
    finally:
        arr.close()
        r.close()


def test_a_restore_thread_that_cannot_start_leaves_its_id_free(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    try:
        def no_thread(target):
            raise RuntimeError("can't start new thread")
        r.runner._spawn = no_thread
        r.runner.deps.restore = r.runner.deps.substitute = lambda *a, **k: None
        try:
            r.runner._restore_start(r.db, {"id": "x"})
        except RuntimeError:
            pass
        assert "x" not in r.runner.restore_running  # else the lost flow sees the row as busy until a restart
    finally:
        r.close()


def test_a_running_mover_holds_new_demotes_only(tmp_path, monkeypatch):
    """A requested row and the file already past its qualify go on."""
    from offload import ops
    r = Rig(tmp_path, monkeypatch)
    try:
        r.runner.complete = True
        rest = r.runner._demote_block(r.clock())
        assert "mover" not in rest
        monkeypatch.setattr(ops, "mover_running", lambda: "age_mover")
        assert r.runner._demote_block(r.clock()) == "a mover is running (age_mover)"
        assert r.runner._demote_block(r.clock(), req=True) == ""
        assert r.runner._demote_block(r.clock(), own="x", others=False) == rest
    finally:
        r.close()
