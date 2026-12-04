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
        self.fail_puts = 0  # the next N PUTs answer 500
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
                if self.path.startswith("/api/v3/movie"):
                    return self._send([{"id": 5, "path": "/d/m/Movie"}])
                self._send([])

            def do_PUT(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n)
                if outer.fail_puts:
                    outer.fail_puts -= 1
                    self.send_response(500)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                outer.cfg = json.loads(body)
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

    @property
    def url(self):
        return f"http://127.0.0.1:{self.srv.server_port}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()  # the port refuses connections now (it is not a hung arr)


@pytest.fixture
def arr():
    a = FakeArr()
    yield a
    a.close()


def _offloaded(db, id="a"):
    st.upsert(db, {"id": id, "lib_path": f"/lib/{id}.mkv", "state": "offloaded"})


@pytest.fixture
def db(tmp_path):
    d = st.open_db(str(tmp_path / "s.db"))
    _offloaded(d)  # a link exists: the guard engages only while one may
    return d


@pytest.fixture(autouse=True)
def _reset():
    notify._pending.clear()
    notify._pending_arr.clear()
    arr_guard._last.clear()
    T[0] = 1000.0


T = [1000.0]


def now(step=arr_guard.RELEASE_AFTER_S):
    """A check's time: by default each check is RELEASE_AFTER_S after the one before."""
    T[0] += step
    return T[0]


def run(db, arr, up, n=1):
    arr.mount_up = up
    for _ in range(n):
        arr_guard.tick(db, {}, clients=[("radarr0", arr.client)], healthy=lambda e: up, now=now())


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
    # a new process: nothing in memory, the record is in the db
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
    assert len(seen) == 1 and seen[0]["radarr0"]["orig"] == "always"  # (the name is the test's own)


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
    out = arr_guard.tick(db, {}, clients=[("radarr0", arr.client)], healthy=lambda e: True,
                         now=now())
    out = arr_guard.tick(db, {}, clients=[("radarr0", arr.client)], healthy=lambda e: True,
                         now=now())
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
    assert res == {"RescanMovie 5": "posted"} and not notify._pending_arr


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
        srv.server_close()
    assert notify.altmount_healthy(env) is False
    assert notify.altmount_healthy({}) is True


# ---- round 2: engage retry, stable names, persisted streak, persisted deferred commands

def test_a_failed_first_put_is_retried_on_the_next_unhealthy_pass(arr, db):
    arr.fail_puts = 1
    out = arr_guard.tick(db, {}, clients=[("radarr0", arr.client)], healthy=lambda e: False)
    assert out["radarr0"].startswith("failed") and arr.cfg["rescanAfterRefresh"] == "always"
    run(db, arr, False)
    arr.scheduled_refresh()
    assert arr.cfg["rescanAfterRefresh"] == "never" and arr.files == {1: "a", 2: "b"}
    run(db, arr, True, n=2)
    assert arr.cfg["rescanAfterRefresh"] == "always"


def test_a_process_killed_between_the_record_and_the_put_is_held_on_the_next_start(arr, db):
    st.kv_set(db, arr_guard.KV, {"radarr0": {"orig": "always"}})  # record written, PUT never sent
    run(db, arr, False)
    arr.scheduled_refresh()
    assert arr.cfg["rescanAfterRefresh"] == "never" and arr.files == {1: "a", 2: "b"}


def test_a_value_the_owner_changed_while_held_is_not_overwritten_on_engage_retry(arr, db):
    st.kv_set(db, arr_guard.KV, {"radarr0": {"orig": "always"}})
    arr.cfg["rescanAfterRefresh"] = "afterManual"
    out = arr_guard.tick(db, {}, clients=[("radarr0", arr.client)], healthy=lambda e: False)
    assert arr.cfg["rescanAfterRefresh"] == "afterManual" and out["radarr0"] == "changed meanwhile"


def test_the_healthy_streak_is_kept_in_the_db_so_once_runs_release(arr, db):
    run(db, arr, False)
    run(db, arr, True)  # one --once run
    assert arr.cfg["rescanAfterRefresh"] == "never"
    run(db, arr, True)  # the next --once run, a new process: the count came from the db
    assert arr.cfg["rescanAfterRefresh"] == "always"


def _env(*arrs):
    return {"RADARR_URL": ",".join(a.url for a in arrs), "RADARR_API_KEY": "k"}


def test_reordering_the_arr_list_never_moves_a_record_to_another_instance(db):
    a, b = FakeArr(), FakeArr()
    try:
        b.cfg["rescanAfterRefresh"] = "afterManual"
        arr_guard.tick(db, _env(a, b), healthy=lambda e: False)
        assert a.cfg["rescanAfterRefresh"] == b.cfg["rescanAfterRefresh"] == "never"
        for _ in range(2):  # the owner swapped the two in RADARR_URL
            arr_guard.tick(db, _env(b, a), healthy=lambda e: True, now=now())
        assert a.cfg["rescanAfterRefresh"] == "always"
        assert b.cfg["rescanAfterRefresh"] == "afterManual"
    finally:
        a.close()
        b.close()


def test_a_record_of_an_arr_no_longer_configured_is_kept_and_reported(db):
    a, b = FakeArr(), FakeArr()
    try:
        env = {"RADARR_URL": f"{a.url},{b.url}", "RADARR_API_KEY": "k,kb"}
        arr_guard.tick(db, env, healthy=lambda e: False, now=now())
        out = arr_guard.tick(db, _env(a), healthy=lambda e: False, now=now())
        assert len(st.kv_get(db, arr_guard.KV)) == 2  # b still shows never: its record is kept
        assert len(arr_guard.unmatched(out)) == 1
        assert "its own value: always" in next(iter(arr_guard.unmatched(out).values()))
        for _ in range(3):  # healthy, b still not configured: a is put back, b stays held
            arr_guard.tick(db, _env(a), healthy=lambda e: True, now=now())
        assert a.cfg["rescanAfterRefresh"] == "always" and b.cfg["rescanAfterRefresh"] == "never"
        for _ in range(2):  # b configured again: put back
            arr_guard.tick(db, env, healthy=lambda e: True, now=now())
        assert b.cfg["rescanAfterRefresh"] == "always" and st.kv_get(db, arr_guard.KV) == {}
    finally:
        a.close()
        b.close()


def test_unusable_arr_settings_do_not_drop_records(arr, db):
    st.kv_set(db, arr_guard.KV, {"radarr-x": {"orig": "always"}})
    arr_guard.tick(db, {"RADARR_URL": "ftp://bad", "RADARR_API_KEY": "k"}, healthy=lambda e: False)
    assert "radarr-x" in st.kv_get(db, arr_guard.KV)


def test_results_are_logged_without_urls(arr, db, caplog):
    caplog.set_level("INFO")
    run(db, arr, False)
    run(db, arr, True, n=2)
    text = caplog.text
    assert "radarr0: engaged" in text and "radarr0: restored" in text
    assert "127.0.0.1" not in text
    assert text.count("radarr0: waiting to restore") == 1  # a steady state is logged once


def test_a_deferred_arr_command_survives_the_process_and_runs_when_healthy(arr, db):
    env = _env(arr)
    n = notify.notify_from_env({**env, "TIERING_NOTIFY_HEALTH_WAIT_S": "0"},
                               radarrs=[arr.client], sonarrs=[], healthy=lambda e: False,
                               sleep=lambda s: None, db=db)
    out = n({"id": "x", "kind": "movie"}, "/d/m/Movie/f.mkv")
    assert out["arr"].startswith("deferred")
    notify._pending_arr.clear()  # the CLI process exited
    notify._pending.clear()
    assert notify.retry_pending_scans(env, healthy=lambda e: False, db=db) == {}
    assert arr.commands == []
    res = notify.retry_pending_scans(env, healthy=lambda e: True, db=db)
    assert arr.commands == [{"name": "RescanMovie", "movieId": 5}]
    assert res == {"RescanMovie 5": "posted"}
    assert notify.retry_pending_scans(env, healthy=lambda e: True, db=db) == {}


def test_several_deferred_commands_each_show_in_the_result(arr):
    class C:
        def __init__(self, i):
            self.i = i

        def get(self, path, **p):
            return [{"id": self.i, "path": f"/d/m/M{self.i}"}]

        def post(self, path, body):
            arr.commands.append(body)
    for i in (1, 2):
        notify.notify_from_env({"TIERING_NOTIFY_HEALTH_WAIT_S": "0"}, radarrs=[C(i)], sonarrs=[],
                               healthy=lambda e: False, sleep=lambda s: None)(
            {"kind": "movie"}, f"/d/m/M{i}/f.mkv")
    res = notify.retry_pending_scans({}, healthy=lambda e: True)
    assert res == {"RescanMovie 1": "posted", "RescanMovie 2": "posted"}


# ---- the defaults really use AltMount's health (no healthy= argument)

class _C:
    def __init__(self, sink):
        self.sink = sink

    def get(self, path, **p):
        return [{"id": 5, "path": "/d/m/Movie"}]

    def post(self, path, body):
        self.sink.append(body)


def test_notify_with_altmount_down_defers_without_an_injected_check(monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "tierfs_healthy", lambda env=None: True)
    monkeypatch.setattr(notify, "altmount_healthy", lambda env=None: False)
    n = notify.notify_from_env({"TIERING_NOTIFY_HEALTH_WAIT_S": "0"}, radarrs=[_C(sent)],
                               sonarrs=[], plex_scan=lambda f: 1, sleep=lambda s: None)
    out = n({"kind": "movie"}, "/d/m/Movie/f.mkv")
    assert out["arr"].startswith("deferred") and out["plex"].startswith("deferred")
    assert "tierfs" not in out["plex"] and sent == []
    assert notify.retry_pending_scans({}) == {}  # still down: no healthy= argument, still gated
    assert sent == []
    monkeypatch.setattr(notify, "altmount_healthy", lambda env=None: True)
    res = notify.retry_pending_scans({}, plex_scan=lambda f: 1)
    assert sent == [{"name": "RescanMovie", "movieId": 5}] and res["RescanMovie 5"] == "posted"


def test_the_health_wait_counts_the_time_the_checks_take(monkeypatch):
    import time as _t
    monkeypatch.setattr(notify, "HEALTH_POLL_S", 0.01)

    def slow(env):
        _t.sleep(0.2)
        return False
    t0 = _t.monotonic()
    assert notify._wait_healthy({"TIERING_NOTIFY_HEALTH_WAIT_S": "0.3"}, slow,
                                lambda s: _t.sleep(0.01)) is False
    assert _t.monotonic() - t0 < 2.0  # counting only the sleeps it would take 30 checks: 6 s


# ---- round 3: records follow the arr's API key, never dropped; salt; links; release time; locks

def test_a_respelled_url_is_found_again_by_its_api_key_and_restored(arr, db):
    port = arr.srv.server_port
    arr_guard.hold(db, {"RADARR_URL": f"http://127.0.0.1:{port}", "RADARR_API_KEY": "k"}, now=now())
    assert arr.cfg["rescanAfterRefresh"] == "never"
    env = {"RADARR_URL": f"http://localhost:{port}", "RADARR_API_KEY": "k"}
    outs = [arr_guard.tick(db, env, healthy=lambda e: True, now=now()) for _ in range(5)]
    assert arr.cfg["rescanAfterRefresh"] == "always"
    assert "found again by its API key" in next(iter(outs[0].values()))
    assert st.kv_get(db, arr_guard.KV) == {}


def test_an_empty_arr_env_keeps_the_record_and_restores_once_configured_again(arr, db):
    env = _env(arr)
    arr_guard.hold(db, env, now=now())
    out = arr_guard.tick(db, {}, healthy=lambda e: True, now=now())  # RADARR_URL emptied
    assert len(arr_guard.unmatched(out)) == 1 and len(st.kv_get(db, arr_guard.KV)) == 1
    assert arr.cfg["rescanAfterRefresh"] == "never"
    for _ in range(3):
        arr_guard.tick(db, env, healthy=lambda e: True, now=now())
    assert arr.cfg["rescanAfterRefresh"] == "always" and st.kv_get(db, arr_guard.KV) == {}


def test_a_record_two_configured_arrs_could_own_is_kept_not_guessed(db):
    a, b, c = FakeArr(), FakeArr(), FakeArr()
    try:
        arr_guard.hold(db, _env(a), now=now())
        out = arr_guard.tick(db, _env(b, c), healthy=lambda e: True, now=now())  # one shared key
        res = arr_guard.unmatched(out)
        assert len(res) == 1 and "two arrs have its API key" in next(iter(res.values()))
        assert b.puts == c.puts == 0 and a.cfg["rescanAfterRefresh"] == "never"
    finally:
        a.close()
        b.close()
        c.close()


def test_a_new_api_key_on_the_same_url_is_followed(arr, db):
    arr_guard.hold(db, _env(arr), now=now())
    env = {"RADARR_URL": arr.url, "RADARR_API_KEY": "k2"}
    arr_guard.tick(db, env, healthy=lambda e: True, now=now())
    (rec,) = st.kv_get(db, arr_guard.KV).values()
    assert rec["kid"] == register.arr_name("radarr", register.ArrClient(arr.url, "k2"),
                                           arr_guard.salt(db))[1]


def test_forget_drops_a_record_and_list_shows_it(arr, db, tmp_path, capsys):
    arr_guard.hold(db, _env(arr), now=now())
    (name,) = st.kv_get(db, arr_guard.KV)
    env = {"TIERING_DB": str(tmp_path / "s.db")}
    assert arr_guard.main(["--list"], env) == 0
    assert name in capsys.readouterr().out
    assert arr_guard.main(["--forget", "radarr-nope"], env) == 1
    assert arr_guard.main(["--forget", name], env) == 0
    assert st.kv_get(db, arr_guard.KV) == {}
    assert arr_guard.main([], env) == 2


def test_names_are_salted_per_db(arr, tmp_path):
    d1, d2 = st.open_db(str(tmp_path / "1.db")), st.open_db(str(tmp_path / "2.db"))
    n1 = register.arr_name("radarr", arr.client, arr_guard.salt(d1))[0]
    n2 = register.arr_name("radarr", arr.client, arr_guard.salt(d2))[0]
    assert n1 != n2 and n1 != register.arr_name("radarr", arr.client, "")[0]
    assert arr_guard.salt(d1) == arr_guard.salt(d1)  # made once, kept


def test_without_offloaded_links_nothing_is_held(arr, tmp_path):
    d = st.open_db(str(tmp_path / "fresh.db"))  # a fresh install, or a dry run: no link exists
    checks = []
    out = arr_guard.tick(d, {}, clients=[("radarr0", arr.client)],
                         healthy=lambda e: checks.append(1) or False, now=now())
    assert out == {} and arr.puts == 0 and checks == []  # not even a health call
    assert arr_guard.hold(d, {}, clients=[("radarr0", arr.client)], now=now()) == {}
    assert arr.puts == 0
    _offloaded(d)
    arr_guard.tick(d, {}, clients=[("radarr0", arr.client)], healthy=lambda e: False, now=now())
    assert arr.cfg["rescanAfterRefresh"] == "never"


def test_a_row_whole_again_does_not_count_as_a_link(arr, tmp_path):
    d = st.open_db(str(tmp_path / "w.db"))
    st.upsert(d, {"id": "w", "lib_path": "/lib/w.mkv", "state": "whole"})
    assert arr_guard.links_exist(d) is False
    st.set_state(d, "w", "failed")
    assert arr_guard.links_exist(d) is True


def test_release_needs_the_stack_healthy_for_the_whole_window(arr, db):
    """The runner's timer checks every 15 s: two checks 15 s apart are not enough."""
    run(db, arr, False)
    for _ in range(int(arr_guard.RELEASE_AFTER_S // 15)):
        arr_guard.tick(db, {}, clients=[("radarr0", arr.client)], healthy=lambda e: True,
                       now=now(15))
        assert arr.cfg["rescanAfterRefresh"] == "never"
    arr_guard.tick(db, {}, clients=[("radarr0", arr.client)], healthy=lambda e: True, now=now(15))
    assert arr.cfg["rescanAfterRefresh"] == "always"


def test_two_guards_never_interleave(arr, db, tmp_path):
    """The runner's timer and the supervisor (another process) share a lock file next to the db."""
    import fcntl
    import time as _t
    with open(str(tmp_path / "s.db") + ".arr_guard.lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)  # another process is mid-check
        th = threading.Thread(  # its own connection: sqlite keeps one per thread
            target=lambda: run(st.open_db(str(tmp_path / "s.db")), arr, False))
        th.start()
        _t.sleep(0.5)
        assert arr.puts == 0 and th.is_alive()
    th.join(10)
    assert arr.cfg["rescanAfterRefresh"] == "never"


def test_hold_at_start_opens_the_db_and_holds(arr, tmp_path):
    path = str(tmp_path / "h.db")
    d = st.open_db(path)
    _offloaded(d)
    d.close()
    out = arr_guard.hold_at_start({**_env(arr), "TIERING_DB": path})
    assert list(out.values()) == ["engaged"] and arr.cfg["rescanAfterRefresh"] == "never"
    assert arr_guard.hold_at_start({**_env(arr), "TIERING_DB": str(tmp_path / "none.db")}) == {}
    assert not os.path.exists(str(tmp_path / "none.db"))


def test_no_arr_configured_makes_no_salt(tmp_path):
    d = st.open_db(str(tmp_path / "n.db"))
    assert arr_guard.tick(d, {}, healthy=lambda e: False, now=now()) == {}
    assert st.kv_get(d, arr_guard.SALT_KV) is None


# ---- round 3: deferred commands age while healthy, and two writers never lose one

def test_a_stored_command_whose_arr_is_gone_is_dropped_after_a_day_while_healthy(arr, db):
    n = notify.notify_from_env({**_env(arr), "TIERING_NOTIFY_HEALTH_WAIT_S": "0"},
                               radarrs=[arr.client], sonarrs=[], healthy=lambda e: False,
                               sleep=lambda s: None, db=db)
    n({"id": "x", "kind": "movie"}, "/d/m/Movie/f.mkv")
    notify._pending_arr.clear()  # the CLI process exited
    ts = st.kv_get(db, notify.PENDING_KV)["arr"].popitem()[1]["ts"]
    # the arr is no longer configured: the healthy branch cannot run it
    res = notify.retry_pending_scans({}, healthy=lambda e: True, now=ts + 3600, db=db)
    assert res == {} and st.kv_get(db, notify.PENDING_KV)["arr"]
    res = notify.retry_pending_scans({}, healthy=lambda e: True, now=ts + 2 * 86400, db=db)
    assert res == {"RescanMovie 5": "dropped: not run for a day"}
    assert st.kv_get(db, notify.PENDING_KV)["arr"] == {} and arr.commands == []


def test_a_stored_command_follows_its_arr_to_a_respelled_url(arr, db):
    n = notify.notify_from_env({**_env(arr), "TIERING_NOTIFY_HEALTH_WAIT_S": "0"},
                               radarrs=[arr.client], sonarrs=[], healthy=lambda e: False,
                               sleep=lambda s: None, db=db)
    n({"id": "x", "kind": "movie"}, "/d/m/Movie/f.mkv")
    notify._pending_arr.clear()
    env = {"RADARR_URL": f"http://localhost:{arr.srv.server_port}", "RADARR_API_KEY": "k"}
    assert notify.retry_pending_scans(env, healthy=lambda e: True, db=db) == {
        "RescanMovie 5": "posted"}


class _Racy:
    """A state db connection that, on its first read of the deferred scans, lets a second process
    defer its own scan before it goes on (the read-modify-write window)."""

    def __init__(self, inner, other):
        self._inner, self._other, self._fired = inner, other, False

    def __getattr__(self, k):
        return getattr(self._inner, k)

    def execute(self, sql, params=()):
        cur = self._inner.execute(sql, params)
        if not self._fired and "FROM kv" in sql and tuple(params) == (notify.PENDING_KV,):
            self._fired = True
            th = threading.Thread(target=self._other)
            th.start()
            th.join(0.5)  # with the write transaction held, the other one waits for it
            self._th = th
        return cur


def test_two_processes_deferring_at_once_keep_both_scans(arr, tmp_path):
    path = str(tmp_path / "r.db")
    d1 = st.open_db(path)

    class C:
        def __init__(self, i):
            self.i = i

        def get(self, p, **kw):
            return [{"id": self.i, "path": f"/d/m/M{self.i}"}]

        def post(self, p, body):
            pass

    def defer(d, i):
        notify.notify_from_env({"TIERING_NOTIFY_HEALTH_WAIT_S": "0"}, radarrs=[C(i)], sonarrs=[],
                               healthy=lambda e: False, sleep=lambda s: None, db=d)(
            {"kind": "movie"}, f"/d/m/M{i}/f.mkv")
    racy = _Racy(d1, lambda: defer(st.open_db(path), 2))  # another process: its own connection
    defer(racy, 1)
    racy._th.join(30)
    ids = sorted(v["body"]["movieId"] for v in st.kv_get(d1, notify.PENDING_KV)["arr"].values())
    assert ids == [1, 2]
