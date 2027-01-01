"""Background swap, review fixes: a deferred or failed swap removes its import and waits before
trying again, a release that failed its proof is not taken again, the read cap and a stop are
deferrals and not a bad release, and the hold of a local original goes when its substitute is gone."""
import dataclasses
import os
import sys
import threading
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import test_substitute as TS  # noqa: E402
from test_substitute_round2 import local_world  # noqa: E402
from test_substitute_swap import OLD  # noqa: E402

MIB = 1 << 20


class JobImporter(TS.Importer):
    def __init__(self):
        super().__init__()
        self.removed = []

    def job_of(self, remote):
        return f"job{len(self.calls)}"

    def remove(self, job):
        self.removed.append(job)


class Cap:
    def __init__(self, ok):
        self.ok, self.took = ok, 0

    def available(self):
        return self.ok

    def take(self):
        self.took += 1
        return self.ok


def jobs(w):
    w.deps.importer = w.importer = JobImporter()
    w.deps.clock = lambda: w.t[0]
    return w.importer


def bad_middle():
    bad = bytearray(TS.DATA)
    bad[30 * MIB:30 * MIB + 200 * 1024] = b"\0" * (200 * 1024)
    return bytes(bad)


def test_a_local_swap_that_defers_after_the_fetch_removes_its_import_and_waits(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    imp = jobs(w)
    w.deps.plex_idle = lambda: True  # the background replace: it waits out a deferral
    n = []
    def late(path):  # clear before the fetch (two checks), a reader by the time it is hashed
        n.append(1)
        return [] if len(n) <= 2 else [4242]
    w.deps.open_holders = late
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and r.reason == w.sub.LOCAL_OPEN
    assert imp.removed == ["job1"] and len(imp.calls) == 1
    w.deps.open_holders = lambda p: []
    r = w.sub.substitute_release(w.db, w.row, w.deps)  # inside the cooldown: nothing is imported
    assert not r.ok and r.reason == w.sub.LOCAL_OPEN and len(imp.calls) == 1
    w.t[0] += w.sub.DEFER_S + 1
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok



def test_a_live_switch_is_not_held_back_by_a_background_deferral(tmp_path, monkeypatch):
    """auto_switch calls the same substitute without plex_idle: a viewer at a dead stretch."""
    w = local_world(tmp_path, monkeypatch)
    jobs(w)
    w.sub._defer_until(w.db, OLD, w.sub.LOCAL_OPEN, w.deps)
    w.deps.plex_idle = lambda: True
    assert w.sub.substitute_release(w.db, w.row, w.deps).reason == w.sub.LOCAL_OPEN
    w.deps.plex_idle = None
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok

def test_a_failed_proof_removes_its_import(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch, data=bad_middle())
    imp = jobs(w)
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and imp.removed == ["job1"]


def test_a_planned_release_that_failed_its_proof_is_not_picked_again(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch, data=bad_middle())
    jobs(w)
    assert not w.sub.substitute_release(w.db, w.row, w.deps).ok
    assert w.sub.bad_releases(w.db, OLD) == ["plan.nzb"]
    assert w.scored == []
    w.sub.substitute_release(w.db, w.row, w.deps)
    assert w.scored  # the indexers were asked: the failed release is not picked again


def test_a_spent_read_cap_defers_before_anything_is_imported(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    imp = jobs(w)
    w.deps.reads = Cap(False)
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and r.reason == w.sub.READS_SPENT
    assert imp.calls == [] and w.scored == [] and w.sub.bad_releases(w.db, OLD) == []


def test_new_copies_stop_at_the_days_bytes_and_go_on_a_day_later(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    imp = jobs(w)
    n = len(TS.DATA)
    w.deps.swap_day_bytes = n
    w.deps.plex_idle = lambda: True
    w.st.kv_set(w.db, "swap_bytes", [[w.t[0], 1]])  # one byte is spent: the new copy no longer fits
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and r.reason == w.sub.READS_SPENT
    assert w.sub.bad_releases(w.db, OLD) == [] and len(imp.removed) == len(imp.calls)
    assert w.st.kv_get(w.db, "swap_bytes") == [[w.t[0], 1]]  # nothing was booked
    w.t[0] += 86401
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    assert w.st.kv_get(w.db, "swap_bytes") == [[w.t[0], n]]


def test_the_days_bytes_never_hold_back_a_viewers_live_switch(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    jobs(w)
    w.deps.swap_day_bytes, w.deps.plex_idle = 0, None
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok


@pytest.mark.parametrize("page", [False, True])
def test_the_days_bytes_hold_back_an_offloaded_files_new_copy_unless_its_page_was_opened(tmp_path, monkeypatch, page):
    w = TS.world(tmp_path, monkeypatch)
    w.deps.swap_day_bytes, w.deps.plex_idle, w.deps.page_open = 0, lambda: True, page
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert r.ok is page and (page or r.reason == w.sub.READS_SPENT)
    if not page:
        w.t[0] += w.sub.DEFER_S + 1
        w.deps.swap_day_bytes = len(TS.DATA)
        assert w.sub.substitute_release(w.db, w.row, w.deps).ok
        assert w.st.kv_get(w.db, "swap_bytes") == [[w.t[0], len(TS.DATA)]]


@pytest.mark.parametrize("case", ["a viewer came", "killed", "not proven", "killed while it was read whole"])
def test_a_swap_that_is_undone_keeps_booked_what_it_downloaded(tmp_path, monkeypatch, case):
    whole = case in ("not proven", "killed while it was read whole")  # a local file's copy is read whole before the swap
    w = (local_world if whole else TS.world)(tmp_path, monkeypatch)
    n = len(TS.DATA)
    w.deps.swap_day_bytes, w.deps.plex_idle = n, lambda: case != "a viewer came" or not w.reader.reads

    def boom(*a, **k):
        raise KeyboardInterrupt
    if case == "killed":
        monkeypatch.setattr(w.sub, "fetch_seams", boom)
    if whole:
        monkeypatch.setattr(w.sub, "hash_build", boom if "killed" in case else lambda *a, **k: False)
    booked = lambda: [x for _, x in w.st.kv_get(w.db, "swap_bytes")]  # noqa: E731
    if "killed" in case:
        with pytest.raises(KeyboardInterrupt):
            w.sub.substitute_release(w.db, w.row, w.deps)
        assert booked() == [n]
        rec, = w.sub.journal_all(w.db).values()
        assert w.sub.recover_swaps(w.db, w.deps)["back"] == 1
    else:
        recs, put = [], w.sub.journal_put
        monkeypatch.setattr(w.sub, "journal_put", lambda db, rec: (recs.append(rec), put(db, rec)))
        assert not w.sub.substitute_release(w.db, w.row, w.deps).ok
        rec = recs[-1]
    assert booked() == [rec["read"]] and (rec["read"] == n if whole else 0 < rec["read"] < n)


@pytest.mark.parametrize("said", ["less", "more"])
def test_a_swap_asks_for_room_for_the_backup_not_for_our_file(tmp_path, monkeypatch, said):
    """A backup known to be too big is not imported; one that turns out bigger is noted with its real size."""
    from offload import backups
    w = TS.world(tmp_path, monkeypatch)
    n = len(TS.DATA)
    w.deps.plex_idle, w.deps.swap_day_bytes = lambda: True, n - 1 if said == "less" else n
    backups.add(w.db, w.row, [backups.new_entry("plan.nzb", None, {"bytes": 5 if said == "less" else n + 7})])
    w.row = w.st.get(w.db, w.row["id"])
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and r.reason == w.sub.READS_SPENT
    assert w.st.kv_get(w.db, f"substitute_defer:{w.row['id']}")["bytes"] == (n if said == "less" else n + 7)
    assert bool(w.importer.calls) is (said == "less")


def test_a_cap_spent_during_the_swap_is_a_deferral_not_a_bad_release(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    imp = jobs(w)
    cap = Cap(True)
    w.deps.reads = cap
    cap.take = lambda: setattr(cap, "ok", False) or False  # spent between the peek and the take
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and r.reason == w.sub.READS_SPENT
    assert imp.removed == ["job1"] and w.sub.bad_releases(w.db, OLD) == []


def test_a_runner_stop_during_the_read_is_not_a_failed_proof(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    imp = jobs(w)
    monkeypatch.setattr(w.sub, "STOP", threading.Event())
    w.sub.STOP.set()
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and r.reason == w.sub.STOPPED
    assert imp.removed == ["job1"] and w.sub.bad_releases(w.db, OLD) == []


def swapped_local(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    with w.db:
        w.db.execute("UPDATE files SET updated_ts=? WHERE id=?", (time.time() - 30 * 86400, OLD))
    return w, nid


def test_the_hold_goes_when_its_substitute_row_was_deleted(tmp_path, monkeypatch):
    w, nid = swapped_local(tmp_path, monkeypatch)
    with w.db:
        w.db.execute("DELETE FROM files WHERE id=?", (nid,))
    assert w.sub.prune_holds(w.db, w.deps) == 1
    assert not os.path.lexists(w.held) and nid not in w.sub.undo_all(w.db)


def test_the_hold_goes_when_the_substitute_failed_and_lost_the_path(tmp_path, monkeypatch):
    w, nid = swapped_local(tmp_path, monkeypatch)
    with w.db:
        w.db.execute("UPDATE files SET state='failed', lib_path='/gone/x' WHERE id=?", (nid,))
    assert w.sub.prune_holds(w.db, w.deps) == 1 and not os.path.lexists(w.held)


def test_the_hold_stays_while_a_failed_substitute_still_owns_the_path(tmp_path, monkeypatch):
    w, nid = swapped_local(tmp_path, monkeypatch)
    with w.db:
        w.db.execute("UPDATE files SET state='failed' WHERE id=?", (nid,))
    assert w.sub.prune_holds(w.db, w.deps) == 0 and os.path.lexists(w.held)


def test_the_hold_stays_while_what_replaced_its_substitute_is_not_proven(tmp_path, monkeypatch):
    # the substitute died inside the grace days and another release took its place before any
    # proof: until that one is proven the held original may be the only whole copy
    w, nid = swapped_local(tmp_path, monkeypatch)
    s1 = w.st.get(w.db, nid)
    with w.db:
        w.db.execute("UPDATE files SET state='failed', lib_path='/gone/x' WHERE id=?", (nid,))
    w.st.upsert(w.db, {**{k: v for k, v in s1.items() if k in w.st.COLUMNS}, "id": "s2", "sha256": None})
    w.sub._put(w.db, w.sub.UNDO_KEY, "s2", {"old": nid})
    assert w.sub.prune_holds(w.db, w.deps) == 0 and os.path.lexists(w.held)
    # that one is replaced in turn, still unproven: its undo record is pruned, the line is followed
    with w.db:
        w.db.execute("UPDATE files SET state='failed', lib_path='/gone/y' WHERE id='s2'")
    w.st.log_event(w.db, nid, "restore_done", {"substitute": "s2"})
    w.st.upsert(w.db, {**{k: v for k, v in s1.items() if k in w.st.COLUMNS}, "id": "s3", "sha256": None})
    w.sub._put(w.db, w.sub.UNDO_KEY, "s3", {"old": "s2"})
    w.sub._del(w.db, w.sub.UNDO_KEY, "s2")
    assert w.sub.prune_holds(w.db, w.deps) == 0 and os.path.lexists(w.held)
    with w.db:
        w.db.execute("UPDATE files SET sha256='ab' WHERE id='s3'")
    assert w.sub.prune_holds(w.db, w.deps) == 1 and not os.path.lexists(w.held)


def test_the_hold_of_a_deleted_substitute_waits_for_the_grace_days(tmp_path, monkeypatch):
    w, nid = swapped_local(tmp_path, monkeypatch)
    with w.db:
        w.db.execute("DELETE FROM files WHERE id=?", (nid,))
        w.db.execute("UPDATE files SET updated_ts=? WHERE id=?", (time.time(), OLD))
    assert w.sub.prune_holds(w.db, w.deps) == 0 and os.path.lexists(w.held)


def test_a_viewer_who_comes_before_the_swap_is_committed_defers_it_without_a_try(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    imp = jobs(w)
    w.deps.plex_idle = lambda: False
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and r.reason == w.sub.LOCAL_OPEN
    assert os.path.islink(w.lib) and w.st.by_path(w.db, w.lib)["id"] == OLD
    assert imp.removed == ["job1"]


def test_a_reader_who_opens_the_old_stub_before_the_swap_is_committed_defers_it(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    imp = jobs(w)
    asked = []
    w.deps.plex_idle = lambda: True  # no session is listed: a download, a copy, a player that only just started
    w.deps.open_holders = lambda p: asked.append(p) or [4242]
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and r.reason == w.sub.LOCAL_OPEN and asked == [w.row["stub_path"]]
    assert os.path.islink(w.lib) and w.st.by_path(w.db, w.lib)["id"] == OLD
    assert imp.removed == ["job1"]


def test_a_reader_on_the_old_stub_does_not_hold_back_a_live_switch(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    w.deps.open_holders = lambda p: [4242]  # the viewer the switch is for
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok


def test_a_reader_stuck_on_a_failed_row_does_not_hold_back_its_swap(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    w.st.update_if(w.db, OLD, "offloaded", state="failed")
    w.deps.plex_idle = lambda: True
    w.deps.open_holders = lambda p: [4242]  # only the swap helps this reader
    assert w.sub.substitute_release(w.db, w.st.get(w.db, OLD), w.deps).ok


def test_a_viewer_during_the_hash_defers_a_local_swap(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    jobs(w)
    monkeypatch.setattr(w.sub, "HASH_RECHECK_CHUNKS", 1)
    w.deps.plex_idle = lambda: False
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and r.reason == w.sub.LOCAL_OPEN
    assert not os.path.islink(w.lib) and w.sub.bad_releases(w.db, OLD) == []


def test_a_hash_build_that_returns_none_is_no_failed_proof(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    jobs(w)
    monkeypatch.setattr(w.sub, "hash_build", lambda *a, **k: None)
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and w.sub.bad_releases(w.db, OLD) == []


def _picked(tmp_path, monkeypatch):
    # a pick whose release choose() imported for the probe
    w, d = TS._probed_swap(tmp_path, monkeypatch)
    imp = JobImporter()
    d = dataclasses.replace(d, importer=imp)
    pick = w.sub.choose(w.db, w.row, d)
    assert pick["ok"] and pick["job"] == "job1" and list(w.sub._imports(w.db)) == ["job1"]
    return w, d, imp, pick


def test_a_build_that_finds_the_row_busy_removes_the_import_its_pick_made(tmp_path, monkeypatch):
    w, d, imp, pick = _picked(tmp_path, monkeypatch)
    with w.sub.ops._id_lock(w.db, OLD) as mine:  # a viewer's promote: the page was opened, then play pressed
        assert mine
        r = w.sub.build(w.db, w.row, pick, d)
    assert not r.ok and r.reason == w.sub.ops._BUSY
    assert imp.removed == ["job1"] and w.sub._imports(w.db) == {}


def test_a_build_of_a_row_that_moved_on_removes_the_import_its_pick_made(tmp_path, monkeypatch):
    w, d, imp, pick = _picked(tmp_path, monkeypatch)
    assert w.st.update_if(w.db, OLD, "offloaded", state="promoting")
    assert not w.sub.build(w.db, w.row, pick, d).ok
    assert imp.removed == ["job1"] and w.sub._imports(w.db) == {}


def test_a_build_that_ends_before_its_first_read_removes_the_import_its_pick_made(tmp_path, monkeypatch):
    w, d, imp, pick = _picked(tmp_path, monkeypatch)
    os.unlink(w.lib)
    os.symlink("elsewhere.mkv", w.lib)  # L is not this row's link any more
    r = w.sub.build(w.db, w.row, pick, d)
    assert not r.ok and "not the tierfs symlink" in r.reason
    assert imp.removed == ["job1"] and w.sub._imports(w.db) == {}


def test_a_busy_build_answers_busy_even_when_the_import_cannot_be_refused(tmp_path, monkeypatch):
    w, d, imp, pick = _picked(tmp_path, monkeypatch)
    monkeypatch.setattr(w.sub, "_refuse_import", lambda *a: 1 / 0)  # the state db is busy, say
    with w.sub.ops._id_lock(w.db, OLD) as mine:
        assert mine
        r = w.sub.build(w.db, w.row, pick, d)  # a live switch for a viewer gets its answer, not an exception
    assert not r.ok and r.reason == w.sub.ops._BUSY


def test_a_size_call_that_fails_in_the_proof_does_not_mark_the_release_bad(tmp_path, monkeypatch):
    # AltMount not answering says nothing of the release: it may be taken again for this row
    w = local_world(tmp_path, monkeypatch)
    jobs(w)
    real = w.reader.size

    def size(remote):
        if w.sub._hashing:  # the whole-file proof's own call
            raise OSError("webdav status 503")
        return real(remote)
    w.reader.size = size
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and not os.path.islink(w.lib)
    assert w.sub.bad_releases(w.db, OLD) == []


def test_a_swap_rolled_back_after_a_crash_removes_its_import(tmp_path, monkeypatch):
    from test_substitute_swap import Crash, once
    w = TS.world(tmp_path, monkeypatch)
    imp = jobs(w)
    once(monkeypatch, w.sub, "_write_region")
    with pytest.raises(Crash):
        w.sub.substitute_release(w.db, w.row, w.deps)
    assert w.sub._imports(w.db) and imp.removed == []
    assert w.sub.recover_swaps(w.db, w.deps)["back"] == 1
    assert imp.removed == ["job1"] and w.sub._imports(w.db) == {}


def test_a_kept_swap_that_is_rolled_back_later_removes_its_import(tmp_path, monkeypatch):
    from test_substitute_round3 import away
    w = TS.world(tmp_path, monkeypatch)
    imp = jobs(w)
    back = []

    def no_link(rec):
        if not back:
            back.append(away(tmp_path, "lib"))  # the disk goes with the link: L cannot be read
        raise OSError("EIO")
    monkeypatch.setattr(w.sub, "_swap_link", no_link)
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and "cannot tell where L points" in r.reason
    assert w.sub.journal_all(w.db) and w.sub._imports(w.db) and imp.removed == []
    back[0]()
    # L is the old entry and the link fails again: rolled back, and the import goes with it
    assert w.sub.recover_swaps(w.db, w.deps)["back"] == 1 and w.sub.journal_all(w.db) == {}
    assert imp.removed == ["job1"] and w.sub._imports(w.db) == {}


def test_version_99s_proof_bookings_do_not_use_up_the_limit(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    w.deps.swap_day_bytes = len(TS.DATA)
    w.deps.plex_idle = lambda: True
    w.st.kv_set(w.db, "swap_bytes", [[w.t[0], 300_000_000]] * 300)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
