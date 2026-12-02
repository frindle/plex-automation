"""The runner drives arr_guard: every pass (apply or not), a hold on a clean stop, and the deferred
commands retried before Plex is read. Real Runner, real state db, fake arr over HTTP."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", ".."))

from offload import notify, plex_watch  # noqa: E402
from offload.runner import Runner  # noqa: E402
from test_arr_guard import FakeArr  # noqa: E402
from test_runner_contract import Rig  # noqa: E402


class Stack:
    tierfs = True
    altmount = True


def _rig(tmp_path, monkeypatch, arr, **cfgkw):
    monkeypatch.setenv("RADARR_URL", arr.url)
    monkeypatch.setenv("RADARR_API_KEY", "k")
    monkeypatch.delenv("SONARR_URL", raising=False)
    monkeypatch.delenv("TIERFS_REMOTE_BASE", raising=False)
    Stack.tierfs = Stack.altmount = True
    monkeypatch.setattr(notify, "tierfs_healthy", lambda env=None: Stack.tierfs)
    monkeypatch.setattr(notify, "altmount_healthy", lambda env=None: Stack.altmount)
    notify._pending.clear()
    notify._pending_arr.clear()
    return Rig(tmp_path, monkeypatch, **cfgkw)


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
