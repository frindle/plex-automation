"""The needs-you items: each opens only where the code has stopped trying and closes by itself, ordinary
alerts carry no item, and a decision from the page runs once, only if its action and the row still match."""
import json
import os
import sys
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import test_runner as T  # noqa: E402
import test_substitute as TS  # noqa: E402
from offload import alerting, needs, runner as runner_mod  # noqa: E402
from test_substitute_swap import Crash, once  # noqa: E402

World, Res = T.World, T.Res


@pytest.fixture
def w(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def alerts(w):
    return [json.loads(x) for x in open(w.cfg.alerts)] if os.path.exists(w.cfg.alerts) else []


def items(w):
    return [a for a in alerts(w) if "needs_you" in a]


def fail_promotes(w, n):
    w.row("a", 1, w.movie(1), "offloaded")
    w.deck = [{"ratingKey": "1"}]
    w.promote_result["a"] = Res(False, "offloaded", reason="no")
    for _ in range(n):
        w.runner.retry_after.clear()
        w.run()


def test_the_body_carries_the_item_whole_and_a_custom_endpoint_gets_none():
    ny = {"key": "k", "actions": ["leave"]}
    assert alerting.Sender("http://api.example.test/tiering/alert").body("x", "1", {"needs_you": ny, "a": 1})["needs_you"] == ny
    assert "needs_you" not in alerting.Sender("https://hook.example.test/", include_paths=False).body("x", "1", {"needs_you": ny})


def test_a_promote_that_keeps_failing_opens_an_item_only_at_the_longest_backoff(w):
    assert runner_mod.NEEDS_AFTER == 8
    fail_promotes(w, runner_mod.NEEDS_AFTER - 1)
    assert items(w) == [] and [a["kind"] for a in alerts(w)] == ["promote_retrying"]  # the ordinary alert stays as it was
    fail_promotes(w, 1)
    (it,) = items(w)
    assert it["kind"] == "promote_gave_up" and it["needs_you"]["key"] == "promote:a"
    assert it["needs_you"]["actions"] == ["retry", "restore", "leave"]
    fail_promotes(w, 2)
    assert len(items(w)) == 1  # one item per spell


def test_the_item_closes_itself_when_the_promote_later_works(w):
    fail_promotes(w, runner_mod.NEEDS_AFTER)
    w.promote_result["a"] = Res(True, "whole")
    w.runner.retry_after.clear()
    w.run()
    last = alerts(w)[-1]
    assert last["kind"] == "needs_you_closed" and last["needs_you"] == {
        "key": "promote:a", "close": True, "outcome": "It cleared by itself."}
    w.runner.retry_after.clear()
    w.run()
    assert [a["kind"] for a in alerts(w)].count("needs_you_closed") == 1  # a success with nothing open says nothing


def test_a_stuck_swap_opens_an_item_per_swap_after_an_hour_and_closes_when_it_is_not_stuck(w):
    out = {"back": 0, "forward": 0, "stuck": 1, "ids": ["n1"]}
    w.runner.deps.swap_recover = lambda db: dict(out)
    w.run()
    assert items(w) == []
    w.clock.t += runner_mod.SWAP_STUCK_ALERT_S
    w.run()
    (it,) = items(w)
    assert it["kind"] == "swap_stuck" and it["needs_you"]["key"] == "swap:n1" and it["needs_you"]["actions"] == ["undo_swap", "leave"]
    out.update(stuck=0, ids=[])
    w.run()
    assert alerts(w)[-1]["needs_you"]["key"] == "swap:n1" and alerts(w)[-1]["needs_you"]["close"] is True


def test_a_swap_whose_hash_build_still_saves_its_checkpoint_is_not_stuck(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    once(monkeypatch, w.sub, "forget_import")
    with pytest.raises(Crash):
        w.sub.substitute_release(w.db, w.row, w.deps)
    nid = TS.new_row(w)["id"]

    class Held:  # the id lock is held by the build
        def __enter__(self):
            return False

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(w.sub.ops, "_id_lock", lambda db, id: Held())
    assert w.sub.recover_swaps(w.db, w.deps)["stuck"] == 1  # no checkpoint at all: stuck
    w.st.kv_set(w.db, w.sub._hashck_key(w.st.get(w.db, nid)), {"ts": time.time() - 60})
    out = w.sub.recover_swaps(w.db, w.deps)
    assert out["stuck"] == 0 and out["ids"] == []
    w.st.kv_set(w.db, w.sub._hashck_key(w.st.get(w.db, nid)), {"ts": time.time() - w.sub.HASH_MOVING_S - 60})
    assert w.sub.recover_swaps(w.db, w.deps)["ids"] == [nid]


def test_a_dead_mount_opens_an_item_and_closes_it_when_the_mount_answers(w, tmp_path, monkeypatch):
    mount = tmp_path / "mnt"
    mount.mkdir()
    w.runner.cfg.tierfs_mount = str(mount)
    real = os.listdir

    def dead(p):
        if str(p) == str(mount):
            raise OSError(107, "Transport endpoint is not connected")
        return real(p)
    monkeypatch.setattr(os, "listdir", dead)
    w.runner._watch_tierfs()
    w.runner._watch_tierfs()
    (it,) = items(w)
    assert it["kind"] == "tierfs_mount_dead" and it["needs_you"]["key"] == "mount" and it["needs_you"]["actions"] == ["leave"]
    monkeypatch.setattr(os, "listdir", real)
    w.runner._watch_tierfs()
    assert alerts(w)[-1]["needs_you"] == {"key": "mount", "close": True, "outcome": "It cleared by itself."}


# ---- the decisions

class Api:
    def __init__(self, decisions):
        self.decisions, self.results = decisions, []

    def __call__(self, url, body=None):
        if body is None:
            return {"ok": True, "decisions": self.decisions}
        self.results.append(body)
        return {"ok": True}


def poll(w, monkeypatch, decisions, api=None):
    monkeypatch.setenv("TIERING_API", "http://api.example.test")
    api = api or Api(decisions)
    monkeypatch.setattr(needs, "_call", api)
    w.runner.needs_polled = float("-inf")
    needs.poll(w.runner)
    w.runner.join()
    return api


def dec(key, action, seq=1):
    return {"key": key, "action": action, "seq": seq}


def test_retry_clears_the_wait_and_reports_done_and_a_second_delivery_does_nothing(w, monkeypatch):
    fail_promotes(w, 2)
    assert "a" in w.runner.fails
    api = poll(w, monkeypatch, [dec("promote:a", "retry")])
    assert "a" not in w.runner.fails and "a" not in w.runner.retry_after
    assert api.results == [{"key": "promote:a", "seq": 1, "ok": True,
                            "text": "Waiting time cleared; it is tried again on the next pass."}]
    w.runner.fails["a"] = 5
    again = poll(w, monkeypatch, [dec("promote:a", "retry")])  # delivered again (the answer was lost): reported, not run
    assert w.runner.fails["a"] == 5 and again.results == api.results


def test_a_decision_cut_short_by_a_restart_is_not_run_again(w, monkeypatch):
    fail_promotes(w, 2)
    db = w.runner._open()
    w.state.kv_set(db, "needs_you:promote:a:1", {"state": "running"})
    api = poll(w, monkeypatch, [dec("promote:a", "retry")])
    assert "a" in w.runner.fails and api.results[0]["ok"] is False and "restarted" in api.results[0]["text"]


@pytest.mark.parametrize("key,action", [("promote:nope", "retry"), ("promote:a", "format_disk"), ("evil:a", "retry"),
                                        ("promote:a", "undo_swap"), ("demote:a", "restore"), ("swap:a", "retry"),
                                        ("promote:a", "leave")])
def test_an_unknown_key_a_foreign_action_or_a_wrong_state_does_nothing(w, monkeypatch, key, action):
    w.row("a", 1, w.movie(1), "whole")  # a promote retry is for an offloaded row
    w.runner.fails["a"] = 3
    api = poll(w, monkeypatch, [dec(key, action)])
    assert w.runner.fails == {"a": 3} and api.results[0]["ok"] is False


def test_the_page_cannot_make_the_runner_do_a_thing_while_it_is_a_dry_run(w, monkeypatch):
    fail_promotes(w, 1)
    w.runner.cfg.apply = False
    api = poll(w, monkeypatch, [dec("promote:a", "retry")])
    assert api.results == [] and w.runner.fails.get("a") == 1


def test_restore_runs_the_restore_path_for_an_offloaded_row_only(w, monkeypatch):
    fail_promotes(w, 1)
    ran = []
    w.runner.deps.restore = lambda db, row, apply, keep, **k: ran.append(row["id"]) or Res(True, "whole")
    api = poll(w, monkeypatch, [dec("promote:a", "restore")])
    assert ran == ["a"] and api.results[0]["ok"] is True
    w.state.rows["a"]["state"] = "whole"
    api = poll(w, monkeypatch, [dec("promote:a", "restore", 2)])
    assert ran == ["a"] and api.results[0]["ok"] is False


def test_undo_is_refused_when_the_old_file_is_no_longer_held(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    from test_substitute_swap import keep_original
    keep_original(w)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    stub = w.st.get(w.db, w.row["id"])["stub_path"]
    os.unlink(stub)  # the original's stub is gone
    res = w.sub.undo_substitute(w.db, nid, w.deps)
    assert not res.ok and "gone" in res.reason
