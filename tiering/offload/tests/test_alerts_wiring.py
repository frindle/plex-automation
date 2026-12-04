"""The notify-lane components are wired where their fault is seen: plex-api, title-match, tiering-move, tierfs,
and the background budget alert.  Each test drives the real fault and sees exactly one note."""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import test_runner as T  # noqa: E402
from offload import alerting, escalate  # noqa: E402
from offload import plex_watch  # noqa: E402
from test_redownload import LOST_A, W as RW, arrs_for, movie  # noqa: E402
from fakes_intake import FakeArr  # noqa: E402

World, Res = T.World, T.Res
_REAL_PLEX = {n: getattr(plex_watch, n) for n in ("library_items", "play_history", "in_progress", "sessions", "on_deck")}


class Rec:
    def __init__(self):
        self.notes = []

    def note(self, cls, signal, raw, **kw):
        self.notes.append((cls, signal, kw.get("fn")))

    def note_exception(self, exc, fn=None, files=None, signal=None):
        c = escalate.classify_exception(exc)
        if c:
            self.note(c[0], signal or c[1], b"", fn=fn)

    def note_status(self, status, *a, **k):
        self.notes.append(("status", status, k.get("fn")))


@pytest.fixture
def rec(monkeypatch):
    r = Rec()
    monkeypatch.setattr(escalate, "shared", lambda c: r)
    return r


@pytest.fixture
def w(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def comps(monkeypatch):
    seen = []
    monkeypatch.setattr(escalate, "shared", lambda c: (seen.append(c), Rec())[1])
    return seen


# ---- plex-api

def test_a_plex_answer_that_changed_shape_is_one_schema_note(w, rec, monkeypatch):
    def drifted():
        return [{}][0]["MediaContainer"]["Metadata"]  # the key the reader expects is gone
    monkeypatch.setattr(plex_watch, "library_items", drifted)
    data, ok = w.runner._read_plex(1_000_000.0)
    assert not ok and data["items"] is None
    assert rec.notes == [("schema", "answer-shape-drift", "plex_watch.items")]


@pytest.mark.parametrize("body", [b"<?xml version='1.0'?><MediaContainer/>", b"<html>login</html>", b"\xff\xfe\x00junk"])
def test_a_plex_answer_that_is_not_json_is_one_note_through_the_real_client(w, rec, monkeypatch, body):
    import io as _io
    for n, f in _REAL_PLEX.items():  # the World fakes the Plex reads: put the real client back
        monkeypatch.setattr(plex_watch, n, f)
    monkeypatch.setenv("PLEX_URL", "http://plex.invalid:32400")
    monkeypatch.setenv("PLEX_TOKEN", "t")
    monkeypatch.setattr(plex_watch.urllib.request, "urlopen", lambda req, timeout=None: _io.BytesIO(body))
    data, ok = w.runner._read_plex(1_000_000.0)
    assert not ok and data["items"] is None
    assert {n[:2] for n in rec.notes} == {("schema", "answer-not-json")}
    assert len(rec.notes) == 5  # one note per failed read (items, plays, progress, sessions, deck)


def test_a_plex_401_is_one_needs_a_person_note(w, rec, monkeypatch):
    def deny():
        raise plex_watch.PlexError("GET failed: HTTP 401")
    monkeypatch.setattr(plex_watch, "library_items", deny)
    w.runner._read_plex(1_000_000.0)
    assert len(rec.notes) == 1 and rec.notes[0][2] == "plex_watch.items"


def test_a_plex_outage_is_not_reported(w, rec, monkeypatch):
    def down():
        raise plex_watch.PlexError("GET failed: URLError")
    monkeypatch.setattr(plex_watch, "library_items", down)
    w.runner._read_plex(1_000_000.0)
    assert rec.notes == []


# ---- title-match

def test_the_identity_check_refusing_an_arr_item_is_one_title_match_note(monkeypatch):
    seen = []

    class R(Rec):
        def note(self, cls, signal, raw, **kw):
            seen.append((cls, signal, kw.get("fn")))
    monkeypatch.setattr(escalate, "shared", lambda c: R() if c == "title-match" else None)
    a = FakeArr(movies=[{**movie(), "imdbId": "tt9"}])
    try:
        rw = RW(arrs_for(a))
        rw.state.rows["a"]["imdb_id"] = "tt1"
        rw.rd.alert = lambda kind, id, **d: escalate.note_alert(kind, d)
        rw.process(LOST_A)
        rw.process(LOST_A)
    finally:
        a.close()
    assert seen == [("logic", "arr-item-mismatch", "identity_mismatch")]


# ---- tiering-move and tierfs

@pytest.mark.parametrize("kind,comp", [
    ("demote_failed", "tiering-move"), ("promote_failed", "tiering-move"), ("restore_failed", "tiering-move"),
    ("promote_worker_died", "tiering-move"), ("remote_read_fault", "tierfs"), ("bad_chunk", "tierfs"),
    ("l_gone_mass", "tierfs")])
def test_a_runner_alert_reaches_the_component_that_owns_it_once(w, monkeypatch, kind, comp):
    seen = comps(monkeypatch)
    w.runner._alert(kind, "a", reason="x")
    assert seen == [comp]


def test_a_promote_that_raises_in_a_real_pass_is_one_tiering_move_note(w, monkeypatch):
    seen = comps(monkeypatch)
    w.row("a", 1, w.movie(1), "offloaded")
    w.deck = [{"ratingKey": "1"}]

    def boom(db, row, apply, **kw):
        raise RuntimeError("manifest unreadable")
    w.runner.deps.promote = boom
    w.run()
    assert seen.count("tiering-move") == 1 and "tierfs" not in seen


def test_an_alert_that_owns_no_component_is_not_reported(w, monkeypatch):
    seen = comps(monkeypatch)
    w.runner._alert("promote_retrying", "a", reason="x")
    assert seen == []


def test_a_full_disk_or_timeout_is_never_reported(w, monkeypatch):
    seen = comps(monkeypatch)
    w.runner._alert("demote_failed", "a", reason="no space left on device")
    w.runner._alert("remote_read_fault", "a", reason="request timed out")
    assert seen == []


def test_a_dead_tierfs_mount_is_one_alert_per_outage(w, monkeypatch, tmp_path):
    seen = comps(monkeypatch)
    w.runner.cfg.tierfs_mount = str(tmp_path / "m")
    state = {"dead": True}

    def stat(p, *a, **k):
        if state["dead"]:
            raise OSError(107, "Transport endpoint is not connected")
        return real(p, *a, **k)
    real = os.stat
    monkeypatch.setattr(os, "stat", stat)
    w.runner._watch_tierfs()
    w.runner._watch_tierfs()
    assert seen == ["tierfs"]
    state["dead"] = False
    (tmp_path / "m").mkdir()
    w.runner._watch_tierfs()
    state["dead"] = True
    w.runner._watch_tierfs()
    assert seen == ["tierfs", "tierfs"]


def test_a_mount_that_is_merely_absent_is_not_an_outage(w, monkeypatch, tmp_path):
    seen = comps(monkeypatch)
    w.runner.cfg.tierfs_mount = str(tmp_path / "nope")
    w.runner._watch_tierfs()
    assert seen == [] and not w.runner.mount_dead


# ---- background budget

def _alerts(w):
    p = w.cfg.alerts
    return [json.loads(x) for x in open(p)] if os.path.exists(p) else []


def _budget(w, tmp_path, **kw):
    p = tmp_path / "bg_budget.json"
    p.write_text(json.dumps({"day": "2026-12-01", "spent_bytes": 10, "limit_bytes": 10, **kw}))
    w.runner.cfg.bg_budget_file = str(p)
    return p


def test_budget_spent_raises_once_per_day(w, tmp_path):
    p = _budget(w, tmp_path)
    for _ in range(3):
        w.runner._bg_budget_alert(None)
    assert [a["kind"] for a in _alerts(w)] == ["bg_budget_spent"]
    p.write_text(json.dumps({"day": "2026-12-02", "spent_bytes": 11, "limit_bytes": 10}))
    w.runner._bg_budget_alert(None)
    assert [a["kind"] for a in _alerts(w)] == ["bg_budget_spent"] * 2


def test_budget_not_yet_spent_raises_nothing(w, tmp_path):
    _budget(w, tmp_path, spent_bytes=9)
    w.runner._bg_budget_alert(None)
    assert _alerts(w) == []


@pytest.mark.parametrize("text", ["", "{", "[]", '{"day": 3}', '{"day": "d", "spent_bytes": "9", "limit_bytes": 1}',
                                  '{"day": "d", "spent_bytes": true, "limit_bytes": 1}',
                                  '{"day": "d", "spent_bytes": 5, "limit_bytes": 0}'])
def test_an_unreadable_budget_file_raises_nothing(w, tmp_path, text):
    p = tmp_path / "bg_budget.json"
    p.write_text(text)
    w.runner.cfg.bg_budget_file = str(p)
    w.runner._bg_budget_alert(None)
    assert _alerts(w) == []


def test_a_missing_budget_file_raises_nothing(w, tmp_path):
    w.runner.cfg.bg_budget_file = str(tmp_path / "absent.json")
    w.runner._bg_budget_alert(None)
    assert _alerts(w) == []


def test_budget_file_default_follows_the_manifests_folder_and_the_env_override(monkeypatch, tmp_path):
    from offload.runner import Config
    monkeypatch.delenv("TIERFS_BG_BUDGET_FILE", raising=False)
    env = {"TIERING_DB": str(tmp_path / "t.db"), "TIERFS_MANIFESTS": str(tmp_path)}
    assert Config.from_env(env).bg_budget_file == str(tmp_path / "bg_budget.json")
    env["TIERFS_BG_BUDGET_FILE"] = str(tmp_path / "other.json")
    assert Config.from_env(env).bg_budget_file == str(tmp_path / "other.json")


# ---- alert reach and the --test command

class _Resp:
    def __init__(self, body=b"{}", status=200):
        self.status, self.body = status, body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=-1):
        return self.body


def _opener(push, sent=None):
    def op(req, timeout=None):
        if sent is not None and req.data:
            sent.append(req.full_url)
        if req.full_url.endswith("/tiering/alert-channel"):
            return _Resp(json.dumps({"ok": True, "push": push}).encode())
        return _Resp(json.dumps({"ok": True, "pushed": push}).encode())
    return op


ENV_API = {"TIERING_API": "http://hook.example.test"}


def test_reach_is_push_digest_none_or_unknown(monkeypatch):
    assert alerting.reach(ENV_API, _opener(True)) == "push"
    assert alerting.reach(ENV_API, _opener(False)) == "digest"
    assert alerting.reach({}, _opener(True)) == "none"

    def down(req, timeout=None):
        raise OSError("down")
    assert alerting.reach(ENV_API, down) == "unknown"


def test_log_reach_is_one_line_and_never_carries_the_address(caplog):
    import logging
    with caplog.at_level(logging.INFO):
        alerting.log_reach(ENV_API, _opener(False))
    assert len(caplog.messages) == 1 and "digest" in caplog.messages[0] and "example.test" not in caplog.messages[0]


def test_the_test_command_exits_zero_only_when_push_took_it(capsys):
    sent = []
    assert alerting.main(["--test"], ENV_API, _opener(True, sent)) == 0
    assert len(sent) == 1
    assert alerting.main(["--test"], ENV_API, _opener(False)) == 1
    assert alerting.main(["--test"], {}, _opener(True)) == 1
    assert alerting.main([], ENV_API, _opener(True)) == 2
    out = capsys.readouterr()
    assert "example.test" not in out.out + out.err


def test_the_test_command_with_a_custom_hook_url_counts_a_2xx_as_push():
    env = {"TIERING_ALERT_WEBHOOK_URL": "https://hooks.example.test/a"}
    assert alerting.main(["--test"], env, lambda req, timeout=None: _Resp(b"ok")) == 0

    def refuse(req, timeout=None):
        raise OSError("refused")
    assert alerting.main(["--test"], env, refuse) == 1


def test_budget_alert_survives_a_runner_restart_and_renews_next_day(w, tmp_path):
    from offload import state as real_state
    from offload import runner as runner_mod
    db = real_state.open_db(str(tmp_path / "real.db"))
    p = _budget(w, tmp_path)
    w.runner.state = real_state
    w.runner._bg_budget_alert(db)
    assert len(_alerts(w)) == 1
    fresh = runner_mod.Runner(w.cfg, w.runner.deps, clock=w.clock, sleep=lambda s: None)  # a restart: nothing in memory
    fresh.state = real_state
    fresh.bg_alert_day = None
    fresh._bg_budget_alert(db)
    assert len(_alerts(w)) == 1  # read back from the kv key, not raised again
    p.write_text(json.dumps({"day": "2026-12-02", "spent_bytes": 11, "limit_bytes": 10}))
    fresh._bg_budget_alert(db)
    assert len(_alerts(w)) == 2
