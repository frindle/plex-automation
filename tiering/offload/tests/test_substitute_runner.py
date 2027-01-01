"""Background replace, wired into the runner: a dead remote with nobody watching, a local file the
indexers have no exact NZB for, the cooldown, and the fall back to what ran before."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_substitute as TS  # noqa: E402
import test_substitute_real_path as RP  # noqa: E402
from test_substitute_round2 import local_world  # noqa: E402
from test_substitute_swap import OLD  # noqa: E402


def runner_for(tmp_path, monkeypatch, w, **env):
    h = RP.hand(tmp_path, monkeypatch, w)
    h.env.update(env)
    h.calls = []
    inner = h.deps.substitute

    def spy(db, row, apply, *a):
        h.calls.append(row["id"])
        return inner(db, row, apply, *a)
    h.deps.substitute = spy
    import test_auto_switch as A
    h.fp = A.FakePlex(w.lib, session=False)  # Plex answers: nobody plays the row
    h.deps.switch_plex = lambda: h.fp.plex
    h.run = h.runner.Runner(h.runner.Config.from_env(h.env), h.deps)
    h.run.clock = lambda: w.t[0]
    h.lost = []
    h.run._lost = lambda db, id, res, why, asked=False: h.lost.append((id, why, asked))
    return h


def owner_id(w):
    return w.st.by_path(w.db, w.lib)["id"]


def test_a_dead_remote_with_nobody_watching_is_replaced(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    assert h.run._replace_one(OLD, "remote permanently short") is True
    assert owner_id(w) != OLD and os.path.islink(w.lib)
    assert [a["kind"] for a in RP.alerts(h)] == ["background_replace"]


def test_a_local_file_with_no_exact_nzb_is_replaced_and_kept_in_a_hold(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    assert h.run._replace_one(OLD, "no_exact_nzb") is True
    assert owner_id(w) != OLD
    assert os.path.exists(w.held) and os.stat(w.held).st_ino == w.ino


def test_a_row_is_tried_once_per_cooldown(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch, planned=None, found=None)  # nothing to take
    h = runner_for(tmp_path, monkeypatch, w)
    assert h.run._replace_one(OLD, "no_exact_nzb") is False
    assert h.calls == [OLD]
    assert h.run._replace_one(OLD, "no_exact_nzb") is False
    assert h.calls == [OLD]  # not asked again inside the cooldown
    w.t[0] += h.runner.REPLACE_COOLDOWN_S + 1
    assert h.run._replace_one(OLD, "no_exact_nzb") is False
    assert h.calls == [OLD, OLD]
    assert os.path.islink(w.lib) and owner_id(w) == OLD  # nothing changed


def test_the_cooldown_is_kept_across_restarts(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch, planned=None, found=None)
    h = runner_for(tmp_path, monkeypatch, w)
    h.run._replace_one(OLD, "x")
    again = h.runner.Runner(h.runner.Config.from_env(h.env), h.deps)
    again.clock = lambda: w.t[0]
    assert again._replace_one(OLD, "x") is False
    assert h.calls == [OLD]


def test_it_is_off_without_apply_or_when_turned_off(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w, TIERING_AUTO_REPLACE="0")
    assert h.run._replace_one(OLD, "x") is False and h.calls == []
    h2 = runner_for(tmp_path, monkeypatch, w)
    h2.env.pop("TIERING_APPLY")
    h2.run = h2.runner.Runner(h2.runner.Config.from_env(h2.env), h2.deps)
    assert h2.run._replace_one(OLD, "x") is False and h2.calls == []


def test_a_failed_replace_falls_back_to_the_plain_restore(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch, planned=None, found=None)
    h = runner_for(tmp_path, monkeypatch, w, TIERING_AUTO_RESTORE="1")
    seen = []
    h.run._auto_restore_plain = lambda id, why, in_thread=False: seen.append((id, why, in_thread))
    h.run._auto_restore(OLD, "bad chunk")
    h.run.join()
    assert h.calls == [OLD] and seen == [(OLD, "bad chunk", True)]


def test_a_replace_that_works_skips_the_plain_restore(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w, TIERING_AUTO_RESTORE="1")
    seen = []
    h.run._auto_restore_plain = lambda *a, **k: seen.append(a)
    h.run._auto_restore(OLD, "bad chunk")
    h.run.join()
    assert owner_id(w) != OLD and seen == []


@pytest.mark.parametrize("outcome,replaced", [("no_session", True), ("no_player_control", False),
                                              ("mapping_failed", False), (None, False),
                                              ("switched", False), ("unconfirmed", False),
                                              ("no_restore_path", False)])
def test_no_viewer_means_replace_before_the_fallback(tmp_path, monkeypatch, outcome, replaced):
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    h.deps.restore = lambda *a: None  # the switch is on
    h.run._auto_switch = lambda id, why, **k: outcome
    other = []
    h.run._spawn_switch_or(OLD, "chunk", lambda: other.append(1))
    h.run.join()
    assert (h.calls == [OLD]) is replaced
    assert (owner_id(w) != OLD) is replaced
    assert other == [] or not replaced


def test_when_nothing_qualifies_the_old_flow_runs_unchanged(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch, planned=None, found=None)
    h = runner_for(tmp_path, monkeypatch, w)
    h.deps.restore = lambda *a: None
    h.run._auto_switch = lambda id, why, **k: "no_session"
    other = []
    h.run._spawn_switch_or(OLD, "chunk", lambda: other.append(1))
    h.run.join()
    assert h.calls == [OLD] and other == [1]


def test_an_unobtainable_promote_tries_replace_then_the_lost_file_flow(tmp_path, monkeypatch):
    from offload import ops
    res = ops.Result(False, "failed", 0, "remote permanently short")
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    h.run._auto_switch = lambda *a, **k: "no_session"
    h.run._after(w.db, OLD, "promote", res)
    h.run.join()
    assert owner_id(w) != OLD and h.lost == []  # replaced: not lost
    (tmp_path / "b").mkdir()
    w2 = TS.world(tmp_path / "b", monkeypatch, planned=None, found=None)
    h2 = runner_for(tmp_path / "b", monkeypatch, w2)
    h2.run._auto_switch = lambda *a, **k: "no_session"
    h2.run._after(w2.db, OLD, "promote", res)
    h2.run.join()
    assert h2.lost and h2.lost[0][0] == OLD and not h2.lost[0][2]  # nothing qualified: the old flow
    w2.st.kv_set(w2.db, "replace_next", {})
    h2.run.watched[OLD] = w2.t[0]
    h2.run._after(w2.db, OLD, "promote", res)
    h2.run.watched.clear()  # the promote's end takes it away while the replace is still looking
    h2.run.join()
    assert h2.lost[-1][2]  # somebody had pressed play



def test_an_unobtainable_promote_of_a_test_dead_row_swaps_nothing(tmp_path, monkeypatch):
    import json
    from offload import ops
    dead = tmp_path / "dead.json"
    dead.write_text(json.dumps({OLD: [[0, 10]]}))
    monkeypatch.setenv("TIERING_TEST_DEAD_FILE", str(dead))
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    switched = []
    h.run._auto_switch = lambda *a, **k: switched.append(a) or "no_session"
    h.run._after(w.db, OLD, "promote", ops.Result(False, "failed", 0, "chunk mismatch"))
    h.run.join()
    assert owner_id(w) == OLD and h.lost == [] and h.calls == [] and switched == []

def test_an_unreadable_promote_of_a_test_unreadable_row_swaps_nothing(tmp_path, monkeypatch):
    import json
    from offload import ops
    f = tmp_path / "unreadable.json"
    f.write_text(json.dumps({OLD: True}))
    monkeypatch.setenv("TIERING_TEST_UNREADABLE_FILE", str(f))
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    switched = []
    h.run._auto_switch = lambda *a, **k: switched.append(a) or "no_session"
    h.run._after(w.db, OLD, "promote", ops.Result(False, "failed", 0, "remote unreadable"))
    h.run.join()
    assert owner_id(w) == OLD and h.lost == [] and h.calls == [] and switched == []


def _demote_rig(tmp_path, monkeypatch, reasons, **cfgkw):
    from test_runner_contract import Rig
    from tiering.offload import state as st
    rig = Rig(tmp_path, monkeypatch, **cfgkw)
    row = {"id": "f" * 16, "state": "whole", "lib_path": str(tmp_path / "g.mkv"),
           "release_name": "X", "size": 5, "sha256": "x"}
    with open(row["lib_path"], "wb") as fh:
        fh.write(b"12345")
    st.upsert(rig.db, row)
    calls, replaced = [], []

    class Q:
        ok, fields = False, {}
        steps = {"nzb": {"ok": False}}
    Q.reasons = reasons
    rig.deps.qualify = lambda r: (calls.append(r["id"]), Q)[1]
    rig.deps.substitute = lambda db, r, apply, *a: (
        replaced.append(r["id"]), __import__("offload.ops", fromlist=["Result"]).Result(
            False, r["state"], 0, "nothing qualifies"))[1]
    import test_auto_switch as A
    quiet = A.FakePlex(row["lib_path"], session=False)  # Plex answers: nobody plays the row
    rig.deps.switch_plex = lambda: quiet.plex
    rig.runner.disk[row["id"]] = row["lib_path"]
    rig.runner.durations[row["id"]] = 2 * 3600 * 1000
    return rig, row, replaced


def test_a_demote_that_finds_no_exact_nzb_starts_a_background_replace(tmp_path, monkeypatch):
    rig, row, replaced = _demote_rig(tmp_path, monkeypatch, ["no_exact_nzb"])
    try:
        rig.runner._demote_one(rig.db, row["id"], rig.clock())
        rig.runner.join()
        assert replaced == [row["id"]]
    finally:
        rig.close()


@pytest.mark.parametrize("reasons,cfg", [(["local_damaged"], {}), (["hash_mismatch"], {}),
                                         (["no_exact_nzb"], {"auto_replace": False}),
                                         (["no_exact_nzb"], {"apply": False})])
def test_other_failures_and_the_off_switch_start_none(tmp_path, monkeypatch, reasons, cfg):
    rig, row, replaced = _demote_rig(tmp_path, monkeypatch, reasons, **cfg)
    try:
        rig.runner._demote_one(rig.db, row["id"], rig.clock())
        rig.runner.join()
        assert replaced == []
    finally:
        rig.close()


# ---- the undo command

def test_undo_needs_an_id_and_settings_else_exit_2(tmp_path, monkeypatch):
    from tiering.offload import runner
    assert runner.main(["--undo-substitute"], env={}) == 2
    assert runner.main(["--undo-substitute", "--once"], env={}) == 2
    # no settings at all: an exit code, not a traceback
    assert runner.main(["--undo-substitute", "abc"], env={}) == 2
    # a database that cannot be opened
    bad = {"TIERING_DB": str(tmp_path / "no" / "such" / "dir" / "t.db")}
    assert runner.main(["--undo-substitute", "abc"], env=bad) == 2


def test_undo_of_an_unknown_id_exits_1_and_changes_nothing(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    h = RP.hand(tmp_path, monkeypatch, w)
    from offload import wiring
    monkeypatch.setattr(wiring, "undo_deps", lambda cfg, env=None: w.deps)
    h.deps.state = w.st
    assert h.runner.main(["--undo-substitute", "nosuchid"], env=dict(h.env), deps=h.deps) == 1
    assert os.path.islink(w.lib) and owner_id(w) == OLD


def test_undo_deps_build_no_indexer_or_altmount_client(tmp_path, monkeypatch):
    from tiering.offload import runner, wiring
    cfg = runner.Config.from_env({"TIERING_DB": str(tmp_path / "t.db")})
    d = wiring.undo_deps(cfg, {})
    assert d.indexers is None and d.importer is None and d.reader is None
    assert d.spawn is not None


# ---- round 2: a replace runs only when Plex says nobody plays the row, and a local file is
# linked only while nothing holds it open

def holders_of(lib):
    """What /proc shows, for a reader in another process: this test's own fds are never listed,
    so a reader here is a pid in `readers` while its file object is open."""
    readers = []
    fn = lambda path: list(readers)  # noqa: E731
    fn.readers = readers
    return fn


@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize("plex", ["session", "down"])
def test_a_replace_never_starts_while_plex_shows_a_session_or_is_silent(
        tmp_path, monkeypatch, local, plex):
    w = (local_world if local else TS.world)(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    if plex == "session":
        h.fp.session = True
    else:
        def down():
            raise h.runner.switch_live.PlexRCError("down")
        h.deps.switch_plex = down
    assert h.run._replace_one(OLD, "no_exact_nzb" if local else "bad_chunk") is False
    assert h.calls == [] and owner_id(w) == OLD
    assert h.run._replace_due(h.run._open(), OLD)  # no try was used


def test_a_local_file_a_reader_holds_open_is_not_swapped_and_uses_no_try(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    w.deps.open_holders = holders_of(w.lib)
    h = runner_for(tmp_path, monkeypatch, w)
    with open(w.lib, "rb") as reader:
        w.deps.open_holders.readers.append(4242)
        assert h.run._replace_one(OLD, "no_exact_nzb") is False
        assert reader.read() == b"the local original"
    assert owner_id(w) == OLD and not os.path.islink(w.lib) and os.stat(w.lib).st_ino == w.ino
    assert not os.path.lexists(w.held)
    assert h.run._replace_due(h.run._open(), OLD)  # deferred, not a spent try
    w.deps.open_holders.readers.clear()
    assert h.run._replace_one(OLD, "no_exact_nzb") is True  # reader gone: it goes through
    assert owner_id(w) != OLD


def test_a_reader_that_opens_during_the_fetch_stops_the_link(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    n = []
    real = holders_of(w.lib)

    def late(path):  # clear at the start, a reader by the time the hash build is done
        n.append(1)
        return [] if len(n) == 1 else [4242]
    w.deps.open_holders = late
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and r.reason == w.sub.LOCAL_OPEN and len(n) == 2
    assert os.path.exists(w.lib) and not os.path.islink(w.lib) and os.stat(w.lib).st_ino == w.ino
    assert w.st.by_path(w.db, w.lib)["id"] == OLD
    w.deps.open_holders = real
    w.t[0] += w.sub.DEFER_S + 1  # the deferral keeps the row alone for a while
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok


def test_the_deferral_reason_is_the_one_the_runner_knows(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    assert (h.runner.LOCAL_OPEN, h.runner.READS_SPENT, h.runner.STOPPED) == \
        (w.sub.LOCAL_OPEN, w.sub.READS_SPENT, w.sub.STOPPED)



@pytest.mark.parametrize("which", ["READS_SPENT", "STOPPED"])
def test_a_spent_read_cap_or_a_stop_uses_no_try_and_raises_no_alert(tmp_path, monkeypatch, which):
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    alerts, n = [], []
    h.run._once = lambda *a, **k: alerts.append(a)

    def deferred(db, row, apply, *a, **k):
        n.append(1)
        return w.sub.ops.Result(False, row["state"], 0, getattr(w.sub, which))
    h.deps.substitute = deferred
    assert h.run._replace_one(OLD, "x") is False
    assert h.run._replace_one(OLD, "x") is False  # no cooldown was kept: asked again
    assert len(n) == 2 and alerts == []

@pytest.mark.parametrize("outcome", ["no_player_control", "mapping_failed", None])
def test_a_dead_remote_is_not_replaced_when_plex_gave_another_answer(
        tmp_path, monkeypatch, outcome):
    """The plain restore the old flow ran is the fallback; it must not reach the replace."""
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    h.fp.session = True  # Plex does show a viewer
    h.deps.restore = lambda *a: None
    h.run._auto_switch = lambda id, why, **k: outcome
    h.run._auto_restore_plain = lambda *a, **k: None
    h.run._spawn_switch_or(OLD, "chunk", lambda: h.run._auto_restore(OLD, "chunk"))
    h.run.join()
    assert h.calls == [] and owner_id(w) == OLD


def test_promote_short_remote_and_unobtainable_replace_ask_plex(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    h = runner_for(tmp_path, monkeypatch, w)
    h.fp.session = True
    h.run._auto_restore_plain = lambda *a, **k: None
    h.run._auto_restore(OLD, "promote_short_remote")
    h.run.join()
    assert h.calls == [] and owner_id(w) == OLD
