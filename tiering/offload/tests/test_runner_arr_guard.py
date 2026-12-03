"""The runner drives arr_guard: every pass (apply or not), a hold on a clean stop, and the deferred
commands retried before Plex is read. Real Runner, real state db, fake arr over HTTP."""
import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", ".."))

from offload import arr_guard, notify, plex_watch  # noqa: E402
from offload.runner import Runner  # noqa: E402
from test_arr_guard import FakeArr  # noqa: E402
from test_runner_contract import Rig  # noqa: E402


class Stack:
    tierfs = True
    altmount = True


def _rig(tmp_path, monkeypatch, arr, links=True, **cfgkw):
    monkeypatch.setenv("RADARR_URL", arr.url)
    monkeypatch.setenv("RADARR_API_KEY", "k")
    monkeypatch.delenv("SONARR_URL", raising=False)
    monkeypatch.delenv("TIERFS_REMOTE_BASE", raising=False)
    Stack.tierfs = Stack.altmount = True
    monkeypatch.setattr(notify, "tierfs_healthy", lambda env=None: Stack.tierfs)
    monkeypatch.setattr(notify, "altmount_healthy", lambda env=None: Stack.altmount)
    notify._pending.clear()
    notify._pending_arr.clear()
    arr_guard._last.clear()
    if links:  # the rig's rows have no library path; most tests are about an install with links
        monkeypatch.setattr(arr_guard, "links_exist", lambda db: True)
    return Rig(tmp_path, monkeypatch, **cfgkw)


def later(r):
    """The next pass, a minute or two on: a release needs the stack healthy for RELEASE_AFTER_S."""
    r.clock.t += arr_guard.RELEASE_AFTER_S


def test_every_pass_guards_and_two_healthy_passes_release(tmp_path, monkeypatch):
    arr = FakeArr()
    r = _rig(tmp_path, monkeypatch, arr)
    try:
        Stack.altmount = False  # only AltMount is down
        r.run()
        arr.mount_up = False
        arr.scheduled_refresh()
        assert arr.cfg["rescanAfterRefresh"] == "never" and arr.files == {1: "a", 2: "b"}
        Stack.altmount = True
        r.run()
        assert arr.cfg["rescanAfterRefresh"] == "never"
        later(r)
        r.run()
        assert arr.cfg["rescanAfterRefresh"] == "always"
    finally:
        r.close()
        arr.close()


def test_a_dry_run_and_cron_once_runs_release_a_held_setting(tmp_path, monkeypatch):
    arr = FakeArr()
    r = _rig(tmp_path, monkeypatch, arr, apply=False)
    try:
        Stack.tierfs = False
        r.run()  # dry run: links that exist are guarded too
        assert arr.cfg["rescanAfterRefresh"] == "never"
        Stack.tierfs = True
        for _ in range(2):  # each --once is a new Runner: nothing is kept in memory
            later(r)
            Runner(r.cfg, r.deps, clock=r.clock, sleep=lambda s: None).run_pass(wait=True)
        assert arr.cfg["rescanAfterRefresh"] == "always"
    finally:
        r.close()
        arr.close()


def test_a_clean_stop_holds_the_setting(tmp_path, monkeypatch):
    arr = FakeArr()
    r = _rig(tmp_path, monkeypatch, arr)
    try:
        r.run()
        assert arr.cfg["rescanAfterRefresh"] == "always"  # healthy: untouched
        r.runner.stop.set()
        r.runner.run_forever()
        assert arr.cfg["rescanAfterRefresh"] == "never"  # the restart is guarded
        r.run()
        later(r)
        r.run()
        assert arr.cfg["rescanAfterRefresh"] == "always"
    finally:
        r.close()
        arr.close()


def test_deferred_arr_commands_are_retried_before_plex_is_read(tmp_path, monkeypatch):
    arr = FakeArr()
    r = _rig(tmp_path, monkeypatch, arr)
    try:
        def down():
            raise RuntimeError("plex is down")
        monkeypatch.setattr(plex_watch, "library_items", down)
        monkeypatch.setenv("TIERING_NOTIFY_HEALTH_WAIT_S", "0")
        Stack.tierfs = False
        notify.notify_from_env(radarrs=[arr.client], sonarrs=[], sleep=lambda s: None,
                               db=r.db)({"kind": "movie"}, "/d/m/Movie/f.mkv")
        notify._pending_arr.clear()
        Stack.tierfs = True
        try:
            r.run()
        except RuntimeError:
            pass  # the library read failed: the pass is skipped
        assert arr.commands == [{"name": "RescanMovie", "movieId": 5}]
    finally:
        r.close()
        arr.close()


# ---- round 3

def test_a_dry_run_without_offloaded_links_never_changes_an_arr(tmp_path, monkeypatch):
    arr = FakeArr()
    r = _rig(tmp_path, monkeypatch, arr, links=False, apply=False)  # real check: no link exists
    try:
        Stack.tierfs = False
        r.run()
        r.runner.stop.set()
        r.runner.run_forever()  # its stop hold too
        assert arr.puts == 0 and arr.cfg["rescanAfterRefresh"] == "always"
    finally:
        r.close()
        arr.close()


def test_a_held_arr_no_longer_configured_raises_one_alert(tmp_path, monkeypatch):
    arr = FakeArr()
    r = _rig(tmp_path, monkeypatch, arr)
    try:
        Stack.tierfs = False
        r.run()
        assert arr.cfg["rescanAfterRefresh"] == "never"
        monkeypatch.delenv("RADARR_URL")  # the owner emptied it
        Stack.tierfs = True
        for _ in range(3):
            later(r)
            r.run()
        with open(r.cfg.alerts) as fh:
            alerts = [json.loads(ln) for ln in fh if ln.strip()]
        hits = [a for a in alerts if a["kind"] == "arr_guard_unmatched"]
        assert len(hits) == 1 and "--forget" in hits[0]["fix"]
        assert arr.cfg["rescanAfterRefresh"] == "never"  # kept held, never silently dropped
        monkeypatch.setenv("RADARR_URL", arr.url)
        for _ in range(2):
            later(r)
            r.run()
        assert arr.cfg["rescanAfterRefresh"] == "always"
    finally:
        r.close()
        arr.close()


def test_the_guard_holds_within_seconds_while_a_long_pass_runs(tmp_path, monkeypatch):
    arr = FakeArr()
    r = _rig(tmp_path, monkeypatch, arr, arr_guard_s=0.05)
    entered, gate = threading.Event(), threading.Event()

    def slow():
        entered.set()
        gate.wait(30)  # a pass stuck on a slow Plex read
        return []
    monkeypatch.setattr(plex_watch, "library_items", slow)
    th = threading.Thread(target=r.runner.run_forever, daemon=True)
    try:
        th.start()
        assert entered.wait(10)
        Stack.tierfs = False
        end = time.monotonic() + 5
        while arr.cfg["rescanAfterRefresh"] != "never" and time.monotonic() < end:
            time.sleep(0.02)
        assert arr.cfg["rescanAfterRefresh"] == "never" and not gate.is_set()
    finally:
        r.runner.stop.set()
        gate.set()
        th.join(30)
        r.close()
        arr.close()
