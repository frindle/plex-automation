"""arr_guard + notify gating, against a fake arr over real HTTP (register.ArrClient).

The fake models the harm: a scheduled refresh with rescanAfterRefresh != never while the mount is
down drops every file record (MissingFromDisk)."""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", ".."))

from offload import arr_guard, notify, register, state as st  # noqa: E402


class FakeArr:
    def __init__(self):
        self.cfg = {"id": 1, "rescanAfterRefresh": "always"}
        self.files = {1: "a", 2: "b"}
        self.mount_up = True
        self.commands = []
        self.puts = 0
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, obj):
                b = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                if self.path.startswith("/api/v3/config/mediamanagement"):
                    return self._send(outer.cfg)
                self._send([])

            def do_PUT(self):
                n = int(self.headers.get("Content-Length") or 0)
                outer.cfg = json.loads(self.rfile.read(n))
                outer.puts += 1
                self._send(outer.cfg)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                outer.commands.append(json.loads(self.rfile.read(n)))
                self._send({})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.client = register.ArrClient(f"http://127.0.0.1:{self.srv.server_port}", "k")

    def scheduled_refresh(self):
        """The arr's own timer."""
        if not self.mount_up and self.cfg["rescanAfterRefresh"] != "never":
            self.files.clear()  # MissingFromDisk

    def close(self):
        self.srv.shutdown()


@pytest.fixture
def arr():
    a = FakeArr()
    yield a
    a.close()


@pytest.fixture
def db(tmp_path):
    return st.open_db(str(tmp_path / "s.db"))


@pytest.fixture(autouse=True)
def _reset():
    arr_guard._streak.clear()
    notify._pending.clear()
    notify._pending_arr.clear()


def run(db, arr, up, n=1):
    arr.mount_up = up
    for _ in range(n):
        arr_guard.tick(db, {}, clients=[("radarr0", arr.client)], healthy=lambda e: up)


def test_refresh_during_outage_keeps_the_records(arr, db):
    run(db, arr, False)
    arr.scheduled_refresh()
    assert arr.files == {1: "a", 2: "b"}
    assert arr.cfg["rescanAfterRefresh"] == "never"


def test_without_the_guard_the_same_refresh_drops_the_records(arr):
    arr.mount_up = False
    arr.scheduled_refresh()
    assert arr.files == {}


def test_setting_restored_after_two_healthy_passes(arr, db):
    run(db, arr, False)
    run(db, arr, True)
    assert arr.cfg["rescanAfterRefresh"] == "never"  # one healthy pass is not enough
    run(db, arr, True)
    assert arr.cfg["rescanAfterRefresh"] == "always"
    assert st.kv_get(db, arr_guard.KV) == {}


def test_crash_while_held_restores_on_next_start(arr, db):
    run(db, arr, False)
    arr_guard._streak.clear()  # a new process: nothing in memory, the record is in the db
    run(db, arr, True, n=2)
    assert arr.cfg["rescanAfterRefresh"] == "always"


def test_record_is_written_before_the_arr_is_changed(arr, db):
    seen = []
    orig = arr.client.put

    def put(path, body):
        seen.append(st.kv_get(db, arr_guard.KV))
        return orig(path, body)
    arr.client.put = put
    run(db, arr, False)
    assert seen == [{"radarr0": {"orig": "always"}}]


def test_a_value_the_user_already_set_to_never_is_never_touched(arr, db):
    arr.cfg["rescanAfterRefresh"] = "never"
    run(db, arr, False)
    run(db, arr, True, n=3)
    assert arr.puts == 0 and arr.cfg["rescanAfterRefresh"] == "never"
    assert st.kv_get(db, arr_guard.KV, {}) in ({}, None)


def test_a_setting_changed_meanwhile_is_left_alone(arr, db):
    run(db, arr, False)
    arr.cfg["rescanAfterRefresh"] = "afterManual"  # the owner picked something else
    run(db, arr, True, n=2)
    assert arr.cfg["rescanAfterRefresh"] == "afterManual"
    assert st.kv_get(db, arr_guard.KV) == {}


def test_flapping_stack_does_not_release(arr, db):
    run(db, arr, False)
    run(db, arr, True)
    run(db, arr, False)
    run(db, arr, True)
    assert arr.cfg["rescanAfterRefresh"] == "never"


def test_hold_on_clean_stop_guards_a_healthy_arr(arr, db):
    arr_guard.hold(db, {}, clients=[("radarr0", arr.client)])
    assert arr.cfg["rescanAfterRefresh"] == "never"
    run(db, arr, True, n=2)
    assert arr.cfg["rescanAfterRefresh"] == "always"


def test_unreachable_arr_never_raises_and_keeps_the_record(arr, db):
    run(db, arr, False)
    arr.close()
    out = arr_guard.tick(db, {}, clients=[("radarr0", arr.client)], healthy=lambda e: True)
    out = arr_guard.tick(db, {}, clients=[("radarr0", arr.client)], healthy=lambda e: True)
    assert out["radarr0"].startswith("failed")
    assert "radarr0" in st.kv_get(db, arr_guard.KV)


# ---- notify gating

def test_notify_defers_the_arr_rescan_until_the_stack_is_healthy(arr):
    class C:
        def get(self, path, **p):
            return [{"id": 5, "path": "/d/m/Movie"}]

        def post(self, path, body):
            arr.commands.append(body)
    up = [False]
    n = notify.notify_from_env({"TIERING_NOTIFY_HEALTH_WAIT_S": "0"}, radarrs=[C()], sonarrs=[],
                               healthy=lambda e: up[0], sleep=lambda s: None)
    out = n({"id": "x", "kind": "movie"}, "/d/m/Movie/f.mkv")
    assert out["arr"].startswith("deferred") and arr.commands == []
    assert notify.retry_pending_scans({}, healthy=lambda e: False) == {}
    assert arr.commands == []
    up[0] = True
    res = notify.retry_pending_scans({}, healthy=lambda e: True)
    assert arr.commands == [{"name": "RescanMovie", "movieId": 5}]
    assert res == {"RescanMovie": "posted"} and not notify._pending_arr


def test_altmount_down_gates_even_when_tierfs_is_up(monkeypatch):
    monkeypatch.setattr(notify, "tierfs_healthy", lambda env=None: True)
    monkeypatch.setattr(notify, "altmount_healthy", lambda env=None: False)
    assert notify.stack_healthy({}) is False
    monkeypatch.setattr(notify, "altmount_healthy", lambda env=None: True)
    assert notify.stack_healthy({}) is True


def test_altmount_healthy_reads_the_webdav_base():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_PROPFIND(self):
            self.send_response(207)
            self.send_header("Content-Length", "0")
            self.end_headers()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    env = {"TIERFS_REMOTE_BASE": f"http://127.0.0.1:{srv.server_port}/dav"}
    try:
        assert notify.altmount_healthy(env) is True
    finally:
        srv.shutdown()
    assert notify.altmount_healthy(env) is False
    assert notify.altmount_healthy({}) is True
