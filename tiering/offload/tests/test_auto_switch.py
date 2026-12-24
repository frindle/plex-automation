"""The automatic live switch (TIERING_AUTO_SWITCH): outcomes, no session, one switch per row,
dry run, and the runner hooks. Fakes only: a fake Plex, a fake restore, a fake mapper."""
import json
import os
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_runner as T  # noqa: E402
from offload.runner import Config  # noqa: E402

World, NIGHT, Res = T.World, T.NIGHT, T.Res


class _Lazy:
    """offload.switch_live (and so ops) is imported on first use, not at collection: test_runner
    swaps offload.ops in sys.modules and needs it not to be imported already."""

    def __getattr__(self, name):
        if name.startswith(("_", "pytest")) or name == "test":
            raise AttributeError(name)
        from offload import switch_live as m
        return getattr(m, name)


switch_live = _Lazy()


@pytest.fixture(autouse=True)
def _forget_lazy_imports():
    """Leave the offload submodules this test imported un-imported when it ends, as they were."""
    import offload
    had = {k for k in sys.modules if k.startswith("offload.")}
    attrs = set(vars(offload))
    yield
    for k in [k for k in sys.modules if k.startswith("offload.") and k not in had]:
        sys.modules.pop(k, None)
    for name in set(vars(offload)) - attrs:
        delattr(offload, name)


TOKEN = "tok-SECRET-123"
OLD_SIZE, NEW_SIZE = 1000, 2000
PLAYER = "player-1"


class FakePlex:
    def __init__(self, lib, *, session=True, playback=True, scan=True, play_status=200):
        self.lib, self.session, self.playback, self.scan = lib, session, playback, scan
        self.play_status, self.calls, self.on_new = play_status, [], False
        self.plex = switch_live.Plex("http://plex.invalid:32400", TOKEN, http=self.http)

    def sent(self, path):
        return [c for c in self.calls if c[1] == path]

    def http(self, method, path, params, headers):
        self.calls.append((method, path, dict(params), dict(headers)))
        j = lambda d: json.dumps({"MediaContainer": d}).encode()  # noqa: E731
        if path == "/status/sessions":
            if not self.session:
                return 200, j({"Metadata": []})
            size = NEW_SIZE if self.on_new else OLD_SIZE
            return 200, j({"Metadata": [{
                "ratingKey": "42", "type": "movie", "viewOffset": 60_000, "duration": 7_200_000,
                "Player": {"machineIdentifier": PLAYER, "state": "playing", "product": "App"},
                "Media": [{"Part": [{"file": self.lib, "size": size, "duration": 7_200_000}]}]}]})
        if path == "/clients":
            caps = "timeline,playback" if self.playback else "timeline"
            return 200, j({"Server": [{"machineIdentifier": PLAYER, "protocolCapabilities": caps}]})
        if path == "/player/timeline/poll":
            return (200 if self.playback else 500), b""
        if path.startswith("/library/metadata/"):
            parts = [{"size": OLD_SIZE}] + ([{"size": NEW_SIZE, "duration": 7_260_000}]
                                            if self.scan else [])
            return 200, j({"Metadata": [{"ratingKey": "42", "Media": [{"Part": parts}]}]})
        if path == "/":
            return 200, j({"machineIdentifier": "srv"})
        if path == "/playQueues":
            return 200, j({"playQueueID": 7})
        if path == "/security/token":
            return 200, j({"token": "transient"})
        if path == "/player/playback/playMedia":
            if self.play_status == 200:
                self.on_new = True
            return self.play_status, b""
        return 404, b""


class Clock:
    t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def ok_map(t, old, new, od, nd):
    return {"ok": True, "new_s": t + 3.0, "why": ""}


def bad_map(t, old, new, od, nd):
    return {"ok": False, "new_s": None, "why": "no confident match"}


def make(tmp_path, *, nzb2="/n2.nzb", restore_ok=True, **plexkw):
    from offload import state as st
    db = st.open_db(str(tmp_path / "t.db"))
    lib = "/lib/Movie/Movie.mkv"
    row = {"id": "abc", "lib_path": lib, "stub_path": "/stub/abc.mkv", "state": "offloaded",
           "restore_note": None, "size": OLD_SIZE, "nzb_path2": nzb2}
    c = type("C", (), {})()
    c.db, c.row, c.plex, c.restored, c.clock = db, row, FakePlex(lib, **plexkw), [], Clock()

    def restore(db, row, apply, keep):
        c.restored.append(apply)
        if not restore_ok:
            return type("R", (), {"ok": False, "reason": "restore path is gone"})()
        st.log_event(db, row["id"], "restore_done", {"name": "Movie.mp4", "size": NEW_SIZE})
        return type("R", (), {"ok": True, "reason": ""})()
    c.restore = restore

    def run(apply=True, mapper=ok_map):
        return switch_live.auto_switch(
            db, row, c.plex.plex, apply=apply, restore=restore, tierfs_mount="/mnt/tfs",
            mapper=mapper, sleep=c.clock.sleep, clock=c.clock.now, scan_timeout=20,
            confirm_timeout=6)
    c.run = run
    c.outcomes = lambda: [e["detail"]["outcome"] for e in st.events(db, "abc")
                          if e["kind"] == "auto_switch"]
    return c


def test_switched(tmp_path):
    c = make(tmp_path)
    r = c.run()
    assert r["outcome"] == "switched" and r["switched"] == [PLAYER]
    assert c.restored == [True] and len(c.plex.sent("/player/playback/playMedia")) == 1
    assert c.outcomes() == ["switched"]


def test_the_sessions_and_the_players_are_asked_once_before_the_restore(tmp_path):
    # a player that does not answer costs its whole timeout each time it is asked
    c = make(tmp_path)
    before = []

    def restore(db, row, apply, keep, inner=c.restore):
        before.extend(path for _, path, _, _ in c.plex.calls)
        return inner(db, row, apply, keep)
    r = switch_live.auto_switch(c.db, c.row, c.plex.plex, apply=True, restore=restore,
                                tierfs_mount="/mnt/tfs", mapper=ok_map, sleep=c.clock.sleep,
                                clock=c.clock.now, scan_timeout=20, confirm_timeout=6)
    assert r["outcome"] == "switched"
    assert before.count("/status/sessions") == 1 and before.count("/player/timeline/poll") == 1


def test_no_restore_path(tmp_path):
    c = make(tmp_path, nzb2=None)
    assert c.run()["outcome"] == "no_restore_path"
    assert c.restored == [] and not c.plex.sent("/player/playback/playMedia")
    assert c.outcomes() == ["no_restore_path"]


def test_restore_that_fails_is_no_restore_path(tmp_path):
    c = make(tmp_path, restore_ok=False)
    assert c.run()["outcome"] == "no_restore_path"
    assert not c.plex.sent("/player/playback/playMedia")


def test_no_player_control(tmp_path):
    c = make(tmp_path, playback=False)
    assert c.run()["outcome"] == "no_player_control"
    assert c.restored == [] and not c.plex.sent("/player/playback/playMedia")


def test_mapping_failed_never_plays_at_a_guessed_offset(tmp_path):
    c = make(tmp_path)
    assert c.run(mapper=bad_map)["outcome"] == "mapping_failed"
    assert not c.plex.sent("/player/playback/playMedia")
    assert c.outcomes() == ["mapping_failed"]


def test_no_session_does_nothing_and_records_nothing(tmp_path):
    c = make(tmp_path, session=False)
    r = c.run()
    assert r["outcome"] is None and c.restored == [] and c.outcomes() == []
    assert not c.plex.sent("/player/playback/playMedia")


def test_dry_run_sends_and_restores_nothing(tmp_path):
    c = make(tmp_path)
    assert c.run(apply=False)["outcome"] == "dry_run"
    assert c.restored == [] and not c.plex.sent("/player/playback/playMedia")
    assert c.outcomes() == ["dry_run"]


def test_token_only_in_header(tmp_path):
    c = make(tmp_path)
    c.run()
    for _, path, params, headers in c.plex.calls:
        assert TOKEN not in json.dumps(params) and headers["X-Plex-Token"] == TOKEN


# ---- the runner side ------------------------------------------------------------------------


def world(tmp_path, monkeypatch, *, apply=True, nzb2="/n2.nzb", **plexkw):
    ev = tmp_path / "events.jsonl"
    w = World(tmp_path, monkeypatch, events=str(ev), apply=apply)
    w.row("a", 1, w.movie(1), "offloaded", nzb_path2=nzb2)
    w.deck = [{"ratingKey": "1"}]
    w.lib = w.state.rows["a"]["lib_path"]
    w.fp = FakePlex(w.lib, **plexkw)
    w.restored, w.gate = [], threading.Event()
    w.runner.deps.switch_plex = lambda: w.fp.plex
    w.runner.deps.switch_mapper = ok_map
    from offload import switch_live as sl
    monkeypatch.setattr(sl, "SCAN_POLL_S", 0.0)
    monkeypatch.setattr(sl, "st", w.state)  # the fake state answers events and log_event

    def restore(db, row, apply, keep_name=True):
        w.restored.append(row["id"])
        w.gate.wait(2)
        w.state.log_event(db, row["id"], "restore_done", {"name": "m.mp4", "size": NEW_SIZE})
        w.state.set_state(db, row["id"], "failed", restore_note="restored from the restore path")
        return Res(True, "failed", 104, "")
    w.runner.deps.restore = restore
    w.gate.set()
    w.bad = lambda: ev.write_text(json.dumps(
        {"ts": NIGHT - 5, "id": "a", "ev": "bad_chunk", "offset": 4096}) + "\n")
    w.outcomes = lambda: [d["outcome"] for _, k, d in w.state.evlog if k == "auto_switch"]
    return w


def alerts(w):
    return [json.loads(x)["kind"] for x in open(w.cfg.alerts)] if os.path.exists(w.cfg.alerts) else []


def test_config_toggle():
    base = {"TIERING_DB": "/x/t.db"}
    assert Config.from_env(base).auto_switch is True
    assert Config.from_env({**base, "TIERING_AUTO_SWITCH": "0"}).auto_switch is False
    assert Config.from_env({**base, "TIERING_AUTO_SWITCH": "off"}).auto_switch is False
    assert Config.from_env({**base, "TIERING_AUTO_SWITCH": "1"}).auto_switch is True


def test_bad_chunk_with_a_viewer_switches(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    w.bad()
    w.run()
    w.runner.join()
    assert w.restored == ["a"] and w.outcomes() == ["switched"]
    assert "auto_switch" in alerts(w)
    assert len(w.fp.sent("/player/playback/playMedia")) == 1


def test_bad_chunk_with_a_twin_leaves_it_to_the_promote(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    w.state.rows["a"]["twin_nzb_path"] = "/twin.nzb"
    w.bad()
    w.run()
    w.runner.join()
    assert w.restored == [] and w.outcomes() == []


def test_bad_chunk_without_a_viewer_does_nothing(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, session=False)
    w.bad()
    w.run()
    w.runner.join()
    assert w.restored == [] and w.outcomes() == []


def test_toggle_off_never_switches(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    w.cfg.auto_switch = False
    w.bad()
    w.run()
    w.runner.join()
    assert w.restored == [] and not w.fp.calls


def test_dry_run_runner_sends_nothing(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, apply=False)
    w.bad()
    w.run()
    w.runner.join()
    assert w.restored == [] and not w.fp.sent("/player/playback/playMedia")
    assert w.outcomes() == ["dry_run"]


def test_concurrent_triggers_make_one_switch(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    w.gate.clear()  # the first restore holds
    t = threading.Thread(target=lambda: w.runner._auto_switch("a", "x"))
    t.start()
    for _ in range(500):
        if w.restored:
            break
        threading.Event().wait(0.01)
    assert w.runner._auto_switch("a", "y") is None  # second trigger while the first runs
    w.gate.set()
    t.join(5)
    assert w.restored == ["a"] and len(w.fp.sent("/player/playback/playMedia")) == 1


def test_promote_mismatch_with_a_viewer_switches_instead_of_lost(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    w.state.rows["a"]["state"] = "failed"
    lost = []
    monkeypatch.setattr(w.runner, "redownloader",
                        lambda: type("R", (), {"mark_lost": lambda s, *a: lost.append(a)})())
    w.runner._after(w.runner._open(), "a", "promote", Res(False, "failed", 0, "chunk mismatch"))
    assert w.restored == ["a"] and w.outcomes() == ["switched"] and lost == []


def test_promote_mismatch_without_restore_path_falls_to_redownload(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, nzb2=None)
    w.state.rows["a"]["state"] = "failed"
    lost = []
    monkeypatch.setattr(w.runner, "redownloader",
                        lambda: type("R", (), {"mark_lost": lambda s, *a: lost.append(a)})())
    w.runner._after(w.runner._open(), "a", "promote", Res(False, "failed", 0, "chunk mismatch"))
    assert w.restored == [] and w.outcomes() == ["no_restore_path"] and len(lost) == 1
    assert "auto_switch_no_restore_path" in alerts(w)


def test_running_promote_is_not_fought(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    w.runner.promote_running.add("a")
    assert w.runner._auto_switch("a", "x") is None
    assert w.restored == [] and not w.fp.calls
