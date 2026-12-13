"""Round three of the substitute swap: an unreadable L decides nothing (C13), Plex state is never
written back over the same item, the arr's "no item" is an end, a local original is proven before
it leaves L and its hold is removed after the grace days, the replace trigger waits for 'no
session', and the cooldown map is written under a lock."""
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_substitute as TS  # noqa: E402
from test_substitute_round2 import link_rec, local_world  # noqa: E402,F401
from test_substitute_runner import owner_id, runner_for  # noqa: E402
from test_substitute_settle import Arr, FakePlex, plex_env, run_swap, swapped  # noqa: E402,F401
from test_substitute_swap import OLD, Crash, coherent, keep_original, once  # noqa: E402


def away(tmp_path, *names):
    """Move folders out of sight (a disk that is not mounted yet); returns the way back."""
    moved = [(tmp_path / n, tmp_path / f"{n}.away") for n in names]
    for a, b in moved:
        os.rename(a, b)

    def back():
        for a, b in moved:
            os.rename(b, a)
    return back


# ---- C13: L that cannot be read decides nothing

def test_recovery_with_the_disk_gone_keeps_the_journal_and_the_new_row(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    once(monkeypatch, w.sub, "forget_import")
    with pytest.raises(Crash):
        w.sub.substitute_release(w.db, w.row, w.deps)
    new = TS.new_row(w)
    back = away(tmp_path, "lib", "stubs")
    out = w.sub.recover_swaps(w.db, w.deps)
    assert out["back"] == 0 and out["stuck"] == 1
    assert w.sub.journal_all(w.db)  # kept
    assert w.st.get(w.db, new["id"]) is not None  # the new row is not deleted
    assert w.st.by_path(w.db, w.lib)["id"] == new["id"]
    assert os.path.exists(os.path.join(str(tmp_path / "man"), f"{new['id']}.json"))
    back()
    assert w.sub.recover_swaps(w.db, w.deps)["forward"] == 1
    coherent(w, "new")


def test_a_swap_to_finish_with_the_library_gone_is_kept_not_rolled_back(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    once(monkeypatch, w.sub, "forget_import")
    with pytest.raises(Crash):
        w.sub.substitute_release(w.db, w.row, w.deps)
    back = away(tmp_path, "lib")  # the stub is there, L is not readable
    out = w.sub.recover_swaps(w.db, w.deps)
    assert out["back"] == 0 and out["stuck"] == 1 and w.sub.journal_all(w.db)
    back()
    assert w.sub.recover_swaps(w.db, w.deps)["forward"] == 1
    coherent(w, "new")


def test_an_undo_to_finish_with_the_library_gone_keeps_its_journal(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    keep_original(w)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    once(monkeypatch, w.sub, "_swap_link")
    with pytest.raises(Crash):
        w.sub.undo_substitute(w.db, nid, w.deps)
    back = away(tmp_path, "lib")
    out = w.sub.recover_swaps(w.db, w.deps)
    assert out["stuck"] == 1 and w.sub.journal_all(w.db)
    back()
    assert w.sub.recover_swaps(w.db, w.deps)["forward"] == 1
    coherent(w, "old", retired=True)


def test_a_failed_exchange_leaves_no_temporary_link_beside_l(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    rec = link_rec(w, tmp_path)

    def eio(a, b):
        raise OSError(5, "I/O error")
    monkeypatch.setattr(w.sub.ops, "_exchange", eio)
    with pytest.raises(OSError):
        w.sub._swap_link(rec)
    assert not [n for n in os.listdir(os.path.dirname(w.lib)) if w.sub.TMP in n]


# ---- Plex: the same item is never written

def test_a_resume_point_that_moved_since_the_snapshot_is_not_rewound(tmp_path, monkeypatch, plex_env):  # noqa: F811
    w, pw = swapped(tmp_path, monkeypatch, "100", None)
    fake = plex_env({}, {"100": {"viewCount": 3, "viewOffset": 61000}})
    run_swap(w, pw, fake)
    fake.states["100"] = {"viewCount": 4, "viewOffset": 0}  # watched to the end meanwhile
    assert w.sub.settle_plex(w.db, w.deps) == 1
    assert fake.calls == []  # no /:/progress with the old time
    assert fake.states["100"] == {"viewCount": 4, "viewOffset": 0}
    nid = TS.new_row(w)["id"]
    assert [e for e in w.st.events(w.db, nid) if e["kind"] == "substitute_plex_kept"]
    assert w.sub.plex_all(w.db) == {}


def test_a_new_item_that_has_state_of_its_own_is_not_overwritten(tmp_path, monkeypatch, plex_env):  # noqa: F811
    w, pw = swapped(tmp_path, monkeypatch, "100", None)
    fake = plex_env({}, {"100": {"viewCount": 3, "viewOffset": 61000},
                         "777": {"viewCount": 0, "viewOffset": 900000}})
    run_swap(w, pw, fake)
    fake.listing[w.lib] = "777"
    assert w.sub.settle_plex(w.db, w.deps) == 1
    assert fake.calls == [] and fake.states["777"]["viewOffset"] == 900000
    nid = TS.new_row(w)["id"]
    assert [e for e in w.st.events(w.db, nid) if e["kind"] == "substitute_plex_unsettled"]
    assert TS.new_row(w)["rating_key"] == "100"


# ---- the arr: no item is an end, the rescan is hourly

def test_no_arr_item_ends_the_wait_with_one_event_and_no_rescans(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    sent = []
    w.deps.notify = lambda row, share: sent.append(share)
    w.deps.arr = Arr("no_arr")
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    for _ in range(3):
        w.sub.settle_arr(w.db, w.deps)
    assert len(sent) == 1  # only the one at the swap
    assert w.sub.arr_all(w.db) == {}
    assert len([e for e in w.st.events(w.db, nid) if e["kind"] == "substitute_arr_none"]) == 1
    assert not [e for e in w.st.events(w.db, nid) if e["kind"] == "substitute_arr_unsettled"]
    w.bg[0]()
    assert w.sub.original_held(w.db, OLD) is False


def test_arr_sync_with_no_client_says_no_arr():
    from offload import notify
    assert notify.ArrSync([], [], []).check({"id": "m", "kind": "movie"}, "/a/b.mkv", 1) == "no_arr"


# ---- a local original is proven before it leaves L

def test_a_local_swap_while_the_file_is_open_searches_and_imports_nothing(tmp_path, monkeypatch):
    # the runner retries every minute while a viewer holds the file: no retry may cost a grab
    w = local_world(tmp_path, monkeypatch)
    w.deps.open_holders = lambda path: [4242]
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and r.reason == w.sub.LOCAL_OPEN
    assert w.scored == [] and not w.importer.calls
    assert not os.path.islink(w.lib) and os.stat(w.lib).st_ino == w.ino


def test_a_local_swap_whose_hash_build_fails_leaves_the_local_file_in_l(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    monkeypatch.setattr(w.sub, "hash_build", lambda *a, **k: False)
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok
    assert not os.path.islink(w.lib) and os.stat(w.lib).st_ino == w.ino
    assert not os.path.lexists(w.held)
    assert w.sub.journal_all(w.db) == {} and w.st.by_path(w.db, w.lib)["id"] == OLD


def test_a_local_swap_whose_new_row_was_retired_during_its_hash_keeps_the_local_file(
        tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)

    def retired(db, nid, d, **kw):  # e.g. a reconcile pass that took the original's L for an upgrade
        with db:
            db.execute("UPDATE files SET state='failed', restore_note='L replaced' WHERE id=?", (nid,))
        return True

    monkeypatch.setattr(w.sub, "hash_build", retired)
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok
    assert not os.path.islink(w.lib) and os.stat(w.lib).st_ino == w.ino
    assert not os.path.lexists(w.held)
    assert w.sub.journal_all(w.db) == {} and w.st.by_path(w.db, w.lib)["id"] == OLD
    assert w.st.get(w.db, OLD)["state"] == "whole"


def test_a_local_swap_with_a_zero_run_in_the_release_keeps_the_local_file(tmp_path, monkeypatch):
    bad = bytearray(TS.DATA)
    mid = len(bad) // 2
    bad[mid:mid + 300 * 1024] = bytes(300 * 1024)  # a segment AltMount could not fill
    w = local_world(tmp_path, monkeypatch, data=bytes(bad))
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok
    assert not os.path.islink(w.lib) and os.stat(w.lib).st_ino == w.ino
    assert [e for e in w.st.events(w.db, OLD) if e["kind"] == "substitute_failed"]


# ---- holds are removed after the proof and the grace days

def aged(w, days):
    with w.db:
        w.db.execute("UPDATE files SET updated_ts=? WHERE id=?", (time.time() - days * 86400, OLD))


def test_a_hold_is_removed_after_the_grace_days_and_not_before(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    aged(w, 3)
    assert w.sub.prune_holds(w.db, w.deps) == 0 and os.path.lexists(w.held)
    aged(w, 8)
    assert w.sub.prune_holds(w.db, w.deps) == 1
    assert not os.path.lexists(w.held) and nid not in w.sub.undo_all(w.db)
    assert [e for e in w.st.events(w.db, OLD) if e["kind"] == "substitute_hold_removed"]
    assert os.path.islink(w.lib)  # the substitute is untouched


def test_a_hold_stays_while_the_substitute_is_not_proven(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    with w.db:
        w.db.execute("UPDATE files SET sha256=NULL WHERE id=?", (nid,))
    aged(w, 30)
    assert w.sub.prune_holds(w.db, w.deps) == 0 and os.path.lexists(w.held)


def test_a_hold_is_never_removed_when_it_is_not_the_moved_file(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    other = w.held + ".other"
    open(other, "wb").write(b"somebody else's file")  # made while the moved file still holds its inode
    os.replace(other, w.held)
    aged(w, 30)
    assert w.sub.prune_holds(w.db, w.deps) == 0 and os.path.lexists(w.held)


def test_the_undo_record_of_a_hold_survives_a_promoted_substitute(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    with w.db:
        w.db.execute("UPDATE files SET state='whole' WHERE id=?", (nid,))
    assert w.sub.prune_undo(w.db) == 0 and nid in w.sub.undo_all(w.db)
    aged(w, 30)
    assert w.sub.prune_holds(w.db, w.deps) == 1  # still found, and removed
    assert not os.path.lexists(w.held)


def test_the_hold_grace_follows_the_orphan_setting_and_zero_keeps_it(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    monkeypatch.setenv("TIERING_ORPHAN_GRACE_DAYS", "0")
    aged(w, 400)
    assert w.sub.prune_holds(w.db, w.deps) == 0 and os.path.lexists(w.held)


# ---- the runner: replace only when nobody plays

def test_auto_switch_names_the_no_session_answer(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    h.run._switch = lambda *a, **k: {"outcome": None, "detail": "no session is playing this row"}
    assert h.run._auto_switch(OLD, "x") == "no_session"
    h.run._switch = lambda *a, **k: {"outcome": None, "detail": "busy"}
    assert h.run._auto_switch(OLD, "x") is None
    h.run._switch = lambda *a, **k: {"outcome": None, "detail": "sessions unreadable"}
    assert h.run._auto_switch(OLD, "x") is None


def test_a_row_the_switch_already_restored_is_not_replaced(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    w.st.upsert(w.db, {"id": OLD, "state": "failed", "restore_note": h.runner.RESTORED_NOTE})
    assert h.run._replace_one(OLD, "x") is False
    assert h.calls == []  # nothing was searched, grabbed or imported
    assert [e for e in w.st.events(w.db, OLD) if e["kind"] == "substitute_pick"] == []


def test_a_bad_chunk_without_auto_restore_switches_but_never_replaces(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)  # TIERING_AUTO_RESTORE is off
    seen = []
    h.run._spawn_switch_or = lambda id, why, otherwise, replace=True: seen.append(replace)
    row = w.st.get(w.db, OLD)
    h.run._fail_bad_chunk(h.run._open(), OLD, row, {"offset": 0}, w.t[0])
    assert seen == [False]
    h.run.state.update_if(h.run._open(), OLD, "offloaded", restore_note=None)
    assert h.calls == []


def test_the_switch_only_run_never_starts_a_replace(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    h.deps.restore = lambda *a: None
    h.run._auto_switch = lambda id, why, **k: "no_session"
    h.run._spawn_switch_or(OLD, "chunk", None, replace=False)
    h.run.join()
    assert h.calls == [] and owner_id(w) == OLD


# ---- the cooldown map: one writer at a time, expired entries dropped

def test_two_replaces_for_different_ids_both_keep_their_cooldown(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    other = "bbbbbbbbbbbbbbbb"
    w.st.upsert(w.db, {"id": other, "lib_path": str(tmp_path / "lib" / "Other.mkv"),
                       "state": "offloaded", "size": 10, "kind": "movie"})
    h = runner_for(tmp_path, monkeypatch, w)
    h.deps.substitute = lambda db, row, apply: type(
        "R", (), {"ok": False, "reason": "none", "state": "x", "step": 0})()
    real = h.run._kv_get

    def slow_get(db, key, default=None):
        v = real(db, key, default)
        if key == "replace_next":
            time.sleep(0.2)  # both threads would read before either writes
        return v
    monkeypatch.setattr(h.run, "_kv_get", slow_get)
    ts = [threading.Thread(target=h.run._replace_one, args=(i, "x")) for i in (OLD, other)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    got = real(h.run._open(), "replace_next", {})
    assert set(got) == {OLD, other}


def test_expired_cooldowns_are_dropped_on_write(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    db = h.run._open()
    h.run._kv_set(db, "replace_next", {"old-one": w.t[0] - 5, "live-one": w.t[0] + 5000})
    h.run._replace_one(OLD, "x")
    got = h.run._kv_get(db, "replace_next", {})
    assert "old-one" not in got and "live-one" in got and OLD in got
