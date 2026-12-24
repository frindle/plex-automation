"""offload.supervise, the `tiering` container's main process: tierfs first and last, the runner restarted on its
own with a back-off while the mount stays up, the pause file, the healthcheck, and the real thing as a process
with stand-ins for tierfs and the runner."""
import json
import os
import signal
import socket
import subprocess
import sys
import time

import pytest

from tiering.offload import supervise as sv

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


# ------------------------------------------------------------------ fake clock and processes

class Proc:
    def __init__(self, name, world, stubborn=False):
        self.name, self.world, self.rc, self.stubborn = name, world, None, stubborn
        self.started = world.t

    def poll(self):
        return self.rc

    def terminate(self):
        self.world.events.append(("term", self.name, round(self.world.t, 1)))
        if not self.stubborn:
            self.rc = -15

    def kill(self):
        self.world.events.append(("kill", self.name, round(self.world.t, 1)))
        self.rc = -9

    def wait(self, timeout=None):
        # time passes in steps through the world's sleep, so its hook (tierfs dying, a signal) runs while a
        # caller blocks here, as it would in real time
        end = self.world.t + (timeout or 0)
        while self.rc is None and self.world.t < end:
            self.world.sleep(min(1.0, end - self.world.t))
        if self.rc is None:
            raise subprocess.TimeoutExpired(self.name, timeout)
        return self.rc


class World:
    """A clock that moves only when the supervisor sleeps; `hook(world)` runs after every sleep."""

    def __init__(self, hook=None, healthy=lambda w, url: True, stubborn_runner=False):
        self.t = 1000.0
        self.events, self.procs = [], {"tierfs": [], "runner": []}
        self.hook, self.healthy, self.stubborn_runner = hook, healthy, stubborn_runner
        self.sup = None

    def popen(self, cmd):
        name = cmd[0]
        p = Proc(name, self, stubborn=(name == "runner" and self.stubborn_runner))
        self.procs[name].append(p)
        self.events.append(("start", name, round(self.t, 1)))
        return p

    def clock(self):
        return self.t

    def sleep(self, d):
        self.t += d
        assert self.t < 100000, "the supervisor never returned"
        if self.hook:
            self.hook(self)

    def check(self, url):
        return self.healthy(self, url)

    @property
    def runner(self):
        return self.procs["runner"][-1] if self.procs["runner"] else None

    @property
    def tierfs(self):
        return self.procs["tierfs"][0]

    def starts(self, name):
        return [t for (what, n, t) in self.events if what == "start" and n == name]


def settings(tmp_path, **env):
    base = {"SUPERVISE_TIERFS": '["tierfs"]', "SUPERVISE_RUNNER": '["runner"]',
            "SUPERVISE_PAUSE_FILE": str(tmp_path / "runner.paused")}
    base.update(env)
    return sv.Settings(base)


def run(tmp_path, hook, **kw):
    env = kw.pop("env", {})
    w = World(hook, **kw)
    w.detached = []
    sup = sv.Supervisor(settings(tmp_path, **env), popen=w.popen, clock=w.clock, sleep=w.sleep, check=w.check,
                        detach=lambda p: w.detached.append(
                            (p, len(w.procs["tierfs"]), w.tierfs.rc if w.procs["tierfs"] else None)))
    w.sup = sup
    return w, sup.run()


# ------------------------------------------------------------------ order, restarts, exits

def test_runner_restarts_with_a_doubling_backoff_and_tierfs_stays_up(tmp_path):
    def hook(w):
        r = w.runner
        if r and r.rc is None and w.t - r.started >= 1:
            r.rc = 1  # every run crashes after a second
        if len(w.starts("runner")) == 6:
            w.sup.signal = signal.SIGTERM

    w, rc = run(tmp_path, hook, env={"SUPERVISE_BACKOFF": "10,40"})
    assert rc == 0
    s = w.starts("runner")
    gaps = [round(b - a) for a, b in zip(s, s[1:])]
    assert gaps == [11, 21, 41, 41, 41]  # 1 s run + 10, 20, 40, then capped at 40
    assert len(w.procs["tierfs"]) == 1
    assert [e for e in w.events if e[1] == "tierfs"][1:] == [("term", "tierfs", round(w.t, 1))]


def test_backoff_is_reset_by_a_long_run(tmp_path):
    def hook(w):
        r = w.runner
        n = len(w.starts("runner"))
        if r and r.rc is None and n <= 2 and w.t - r.started >= 1:
            r.rc = 1
        if r and r.rc is None and n == 3 and w.t - r.started >= 700:
            r.rc = 1
        if n == 4:
            w.sup.signal = signal.SIGTERM

    w, rc = run(tmp_path, hook, env={"SUPERVISE_BACKOFF": "10,300", "SUPERVISE_RESET_S": "600"})
    s = w.starts("runner")
    assert [round(b - a) for a, b in zip(s, s[1:])] == [11, 21, 710]  # 10, 20, then back to 10


def test_runner_starts_only_after_tierfs_answers(tmp_path):
    def healthy(w, url):
        return w.t >= 1030

    def hook(w):
        if w.runner:
            w.sup.signal = signal.SIGTERM

    w, rc = run(tmp_path, hook, healthy=healthy)
    assert rc == 0
    assert w.starts("runner")[0] >= 1030


def test_tierfs_exiting_before_it_answers_ends_the_container(tmp_path):
    def hook(w):
        if w.t >= 1002:
            w.tierfs.rc = 3

    w, rc = run(tmp_path, hook, healthy=lambda w, url: False)
    assert rc == 3
    assert w.procs["runner"] == []


def test_tierfs_that_never_answers_is_stopped(tmp_path):
    w, rc = run(tmp_path, None, healthy=lambda w, url: False, env={"SUPERVISE_TIERFS_WAIT_S": "5"})
    assert rc == 1
    assert ("term", "tierfs") in [e[:2] for e in w.events]
    assert w.procs["runner"] == []


def test_signal_while_waiting_for_tierfs(tmp_path):
    def hook(w):
        w.sup.signal = signal.SIGTERM

    w, rc = run(tmp_path, hook, healthy=lambda w, url: False)
    assert rc == 0
    assert w.tierfs.rc is not None and w.procs["runner"] == []


@pytest.mark.parametrize("tierfs_rc, want", [(-9, 1), (0, 1), (4, 4)])
def test_tierfs_dying_stops_the_runner_and_exits_non_zero(tmp_path, tierfs_rc, want):
    def hook(w):
        if w.runner and w.t >= 1010:
            w.tierfs.rc = tierfs_rc

    w, rc = run(tmp_path, hook)
    assert rc == want
    assert w.runner.rc is not None
    assert ("term", "runner") in [e[:2] for e in w.events]


def test_stop_order_is_runner_then_tierfs(tmp_path):
    def hook(w):
        if w.runner and w.t >= 1005:
            w.sup.signal = signal.SIGINT

    w, rc = run(tmp_path, hook)
    assert rc == 0
    terms = [e[1] for e in w.events if e[0] == "term"]
    assert terms == ["runner", "tierfs"]


def test_a_runner_that_ignores_sigterm_is_killed(tmp_path):
    def hook(w):
        if w.runner and w.t >= 1005:
            w.sup.signal = signal.SIGTERM

    w, rc = run(tmp_path, hook, stubborn_runner=True, env={"SUPERVISE_RUNNER_STOP_S": "7"})
    assert rc == 0
    names = [e[:2] for e in w.events if e[0] in ("term", "kill")]
    assert names == [("term", "runner"), ("kill", "runner"), ("term", "tierfs")]


# ------------------------------------------------------------------ pause file

def test_pause_file_stops_the_runner_and_keeps_it_stopped(tmp_path):
    pause = tmp_path / "runner.paused"

    def hook(w):
        if w.t >= 1010 and w.t < 1011:
            pause.touch()
        if w.t >= 1100 and pause.exists():
            pause.unlink()
        if w.t >= 1110:
            w.sup.signal = signal.SIGTERM

    w, rc = run(tmp_path, hook)
    assert rc == 0
    s = w.starts("runner")
    assert len(s) == 2
    assert 1100 <= s[1] < 1101  # resumed at once, no back-off
    term = [e for e in w.events if e[:2] == ("term", "runner")]
    assert 1010 <= term[0][2] < 1011
    assert len(w.procs["tierfs"]) == 1 and w.tierfs.rc is not None  # only stopped at the signal


def test_pause_file_present_at_start(tmp_path):
    (tmp_path / "runner.paused").touch()

    def hook(w):
        if w.t >= 1050:
            w.sup.signal = signal.SIGTERM

    w, rc = run(tmp_path, hook)
    assert rc == 0
    assert w.procs["runner"] == []


# ------------------------------------------------------------------ healthcheck and settings

def test_health(tmp_path, capsys):
    s = settings(tmp_path, TIERFS_HTTP="127.0.0.1:1", TIERING_HTTP="127.0.0.1:2")
    up = {s.tierfs_url, s.runner_url}
    assert sv.health(s, check=lambda u: u in up) == 0
    up = {s.tierfs_url}
    assert sv.health(s, check=lambda u: u in up) == 1
    assert "unhealthy: runner" in capsys.readouterr().out
    (tmp_path / "runner.paused").touch()
    assert sv.health(s, check=lambda u: u in up) == 0
    assert "ok (runner paused)" in capsys.readouterr().out
    up = set()
    assert sv.health(s, check=lambda u: u in up) == 1
    assert "unhealthy: tierfs" in capsys.readouterr().out


@pytest.mark.parametrize("spec, url", [
    (None, "http://127.0.0.1:9109/healthz"),
    ("127.0.0.1:9200", "http://127.0.0.1:9200/healthz"),
    (":9200", "http://127.0.0.1:9200/healthz"),
    ("0.0.0.0:9200", "http://127.0.0.1:9200/healthz"),
    ("localhost:9200", "http://localhost:9200/healthz"),
])
def test_local_url(spec, url):
    assert sv.local_url(spec, "127.0.0.1:9109") == url


def test_default_commands_and_timings(tmp_path):
    s = sv.Settings({})
    assert s.tierfs == ["/usr/local/bin/tierfs"]
    assert s.runner[1:] == ["-u", "-m", "offload.runner"]
    assert (s.backoff_min, s.backoff_max, s.reset_s, s.wait_s) == (10, 300, 600, 120)
    assert s.runner_url == "http://127.0.0.1:8471/healthz" and s.pause_file == "/state/runner.paused"


def test_bad_arguments():
    assert sv.main(["--nope"]) == 2


def test_a_second_supervisor_beside_a_running_tierfs_does_not_start(monkeypatch):
    monkeypatch.setattr(sv, "healthy", lambda url, timeout=3.0: True)
    monkeypatch.setattr(sv.Supervisor, "run", lambda self: pytest.fail("started: it detaches the live mount first"))
    assert sv.main([]) == 1


# ------------------------------------------------------------------ a mount left behind

@pytest.mark.parametrize("how", ["signal", "tierfs died"])
def test_a_left_mount_is_detached_before_start_and_after_tierfs_stops(tmp_path, how):
    def hook(w):
        if w.runner and w.t >= 1010:
            if how == "signal":
                w.sup.signal = signal.SIGTERM
            else:
                w.tierfs.rc = -9

    w, rc = run(tmp_path, hook, env={"TIERFS_MOUNT": "/mnt/addons/tierfs"})
    assert rc == (0 if how == "signal" else 1)
    first, last = w.detached[0], w.detached[-1]
    assert first[:2] == ("/mnt/addons/tierfs", 0)  # before tierfs was started
    assert last[0] == "/mnt/addons/tierfs" and last[2] is not None  # after tierfs exited


def test_no_mount_configured_detaches_nothing(tmp_path):
    w, rc = run(tmp_path, None, healthy=lambda w, url: False, env={"SUPERVISE_TIERFS_WAIT_S": "1"})
    assert w.detached == [(None, 0, None), (None, 1, w.tierfs.rc)]
    sv.detach(None)  # the real one returns at once


MOUNTINFO = r"""22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw
40 22 0:40 / /mnt/addons/tierfs rw,relatime shared:5 - xfs /dev/md1 rw
41 40 0:41 / /mnt/addons/tierfs rw,nosuid,nodev shared:6 - fuse.tierfs tierfs rw,user_id=0
42 22 0:42 / /mnt/my\040media rw shared:7 - fuse tierfs rw
43 22 0:43 / /mnt/other rw shared:8 - fuseblk /dev/sdb1 rw
"""


@pytest.mark.parametrize("path, want", [
    ("/mnt/addons/tierfs", True),
    ("/mnt/addons/tierfs/", True),
    ("/mnt/my media", True),
    ("/mnt/addons", False),
    ("/", False),
    ("/mnt/other", True),  # fuseblk is FUSE too, so it would be detached: TIERFS_MOUNT never points at one
])
def test_fuse_mounted_reads_mountinfo(path, want):
    assert sv.fuse_mounted(path, MOUNTINFO) is want


def test_fuse_mounted_ignores_a_plain_mount_at_the_path():
    assert sv.fuse_mounted("/mnt/addons/tierfs", MOUNTINFO.splitlines()[1]) is False


# ------------------------------------------------------------------ the arrs are held before tierfs starts

def _guarded(tmp_path, hook, guard, healthy, **env):
    w = World(hook, healthy=healthy)
    w.detached = []
    sup = sv.Supervisor(settings(tmp_path, **env), popen=w.popen, clock=w.clock, sleep=w.sleep,
                        check=w.check, detach=lambda p: None, guard=guard)
    w.sup = sup
    return w, sup.run()


def test_the_arrs_are_held_before_tierfs_starts_and_retried_until_one_answers(tmp_path):
    calls, ws = [], []

    def guard(env):
        w = ws[0]
        calls.append((round(w.t), len(w.procs["tierfs"])))
        return len(calls) >= 3  # the first two found an arr that did not answer

    def hook(w):
        if w.runner:
            w.sup.signal = signal.SIGTERM
    w = World(hook, healthy=lambda w, url: w.t >= 1060)
    ws.append(w)
    sup = sv.Supervisor(settings(tmp_path, SUPERVISE_GUARD_RETRY_S="10"), popen=w.popen, clock=w.clock,
                        sleep=w.sleep, check=w.check, detach=lambda p: None, guard=guard)
    w.sup = sup
    assert sup.run() == 0
    assert calls[0] == (1000, 0)  # before tierfs was started
    assert [t for t, _ in calls] == [1000, 1010, 1020]  # tried again while tierfs was not up, then done
    assert w.starts("runner")[0] >= 1060


def test_tierfs_that_came_up_while_an_arr_was_asked_is_not_stopped(tmp_path):
    ws = []

    def guard(env):
        if ws[0].procs["tierfs"]:
            ws[0].t += 30  # an arr that hangs: the ask outlasts what is left of the wait for tierfs
        return False

    def hook(w):
        if w.runner:
            w.sup.signal = signal.SIGTERM
    w = World(hook, healthy=lambda w, url: w.t >= 1020)
    ws.append(w)
    sup = sv.Supervisor(settings(tmp_path, SUPERVISE_TIERFS_WAIT_S="20", SUPERVISE_GUARD_RETRY_S="10"),
                        popen=w.popen, clock=w.clock, sleep=w.sleep, check=w.check, detach=lambda p: None, guard=guard)
    w.sup = sup
    assert sup.run() == 0
    assert w.starts("runner")


def test_a_guard_that_raises_never_keeps_tierfs_from_starting(tmp_path):
    def guard(env):
        raise RuntimeError("boom")

    def hook(w):
        if w.runner:
            w.sup.signal = signal.SIGTERM
    w, rc = _guarded(tmp_path, hook, guard, lambda w, url: True)
    assert rc == 0 and w.starts("tierfs") and w.starts("runner")


def test_a_container_start_after_a_killed_runner_holds_the_arrs_before_tierfs(tmp_path):
    """Power loss, OOM or SIGKILL: the runner never held the arrs. On the next start the arrs'
    overdue refresh may run while tierfs is still starting; the supervisor holds them first."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from test_arr_guard import FakeArr
    from tiering.offload import state as st

    db_path = str(tmp_path / "t.db")
    db = st.open_db(db_path)
    st.upsert(db, {"id": "a", "lib_path": "/lib/a.mkv", "state": "offloaded"})
    db.close()
    arr = FakeArr()
    try:
        arr.mount_up = False  # tierfs is not up yet: the links dangle
        seen = []

        def hook(w):
            if not seen:
                arr.scheduled_refresh()  # the arr's overdue refresh, while tierfs starts
                seen.append(dict(arr.files))
            if w.runner:
                w.sup.signal = signal.SIGTERM
        env = {"TIERING_DB": db_path, "RADARR_URL": arr.url, "RADARR_API_KEY": "k"}
        w, rc = _guarded(tmp_path, hook, sv.hold_arrs, lambda w, url: w.t >= 1010, **env)
        assert rc == 0
        assert seen == [{1: "a", 2: "b"}] and arr.cfg["rescanAfterRefresh"] == "never"
    finally:
        arr.close()


def test_no_state_db_holds_nothing(tmp_path):
    assert sv.hold_arrs({"TIERING_DB": str(tmp_path / "none.db")}) is True
    assert not (tmp_path / "none.db").exists()


# ------------------------------------------------------------------ the real process

FAKE = r'''
import http.server, os, signal, sys
name, port, logf = sys.argv[1], int(sys.argv[2]), sys.argv[3]
def note(msg):
    with open(logf, "a") as f:
        f.write(f"{name} {msg} {os.getpid()}\n")
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/healthz" else 404)
        self.end_headers()
    def log_message(self, *a):
        pass
srv = http.server.HTTPServer(("127.0.0.1", port), H)
def bye(*_):
    note("stopped")
    os._exit(0)
signal.signal(signal.SIGTERM, bye)
note("started")
srv.serve_forever(poll_interval=0.1)
'''


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _wait(pred, timeout=20, what="condition"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


class Real:
    def __init__(self, tmp_path):
        self.log = tmp_path / "events.log"
        self.log.touch()
        fake = tmp_path / "fake.py"
        fake.write_text(FAKE)
        tport, rport = _free_port(), _free_port()
        self.env = dict(os.environ, PYTHONPATH=os.path.join(REPO, "tiering"),
                        TIERFS_HTTP=f"127.0.0.1:{tport}", TIERING_HTTP=f"127.0.0.1:{rport}",
                        SUPERVISE_TIERFS=json.dumps([sys.executable, str(fake), "tierfs", str(tport), str(self.log)]),
                        SUPERVISE_RUNNER=json.dumps([sys.executable, str(fake), "runner", str(rport), str(self.log)]),
                        SUPERVISE_BACKOFF="0.3,0.3", SUPERVISE_PAUSE_FILE=str(tmp_path / "runner.paused"),
                        TIERFS_MOUNT="")  # nothing to detach
        self.p = subprocess.Popen([sys.executable, "-m", "offload.supervise"], env=self.env,
                                  cwd=os.path.join(REPO, "tiering"), stderr=subprocess.PIPE, text=True)

    def lines(self):
        return [ln.split() for ln in self.log.read_text().splitlines()]

    def pids(self, name, what="started"):
        return [int(p) for n, w, p in self.lines() if n == name and w == what]

    def health(self):
        return subprocess.run([sys.executable, "-m", "offload.supervise", "--health"], env=self.env,
                              cwd=os.path.join(REPO, "tiering"), capture_output=True, text=True).returncode

    def close(self):
        if self.p.poll() is None:
            self.p.kill()
        self.p.wait(10)
        for n, w, pid in self.lines():
            if w == "started":
                try:
                    os.kill(int(pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass


@pytest.fixture
def real(tmp_path):
    r = Real(tmp_path)
    yield r
    r.close()


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie still answers kill 0
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


def test_real_process_restart_health_and_stop(real):
    _wait(lambda: real.pids("runner"), what="the runner to start")
    _wait(lambda: real.health() == 0, what="both health checks")
    tierfs_pid = real.pids("tierfs")[0]
    first = real.pids("runner")[0]
    os.kill(first, signal.SIGKILL)
    _wait(lambda: len(real.pids("runner")) == 2, what="the runner to be started again")
    assert _alive(tierfs_pid) and real.pids("tierfs") == [tierfs_pid]
    _wait(lambda: real.health() == 0, what="health after the restart")

    real.p.send_signal(signal.SIGTERM)
    assert real.p.wait(20) == 0
    stopped = [n for n, w, _ in real.lines() if w == "stopped"]
    assert stopped == ["runner", "tierfs"]
    assert not _alive(tierfs_pid) and not _alive(real.pids("runner")[-1])


def test_real_process_tierfs_death_takes_the_runner_down(real):
    _wait(lambda: real.pids("runner"), what="the runner to start")
    runner_pid = real.pids("runner")[0]
    os.kill(real.pids("tierfs")[0], signal.SIGKILL)
    assert real.p.wait(20) == 1
    assert real.pids("runner", "stopped") == [runner_pid]
    assert "tierfs exited" in real.p.stderr.read()


def test_real_process_pause_file(real, tmp_path):
    _wait(lambda: real.pids("runner"), what="the runner to start")
    pause = tmp_path / "runner.paused"
    pause.touch()
    _wait(lambda: real.pids("runner", "stopped"), what="the runner to be paused")
    assert real.health() == 0  # tierfs answers, the runner is paused on purpose
    time.sleep(1)
    assert len(real.pids("runner")) == 1
    pause.unlink()
    _wait(lambda: len(real.pids("runner")) == 2, what="the runner to resume")
    assert len(real.pids("tierfs")) == 1 and real.p.poll() is None


# ------------------------------------------------------------------ safe stop, crash-loop alert

def test_default_runner_stop_leaves_time_for_a_swap(tmp_path):
    s = sv.Settings({})
    assert s.runner_stop_s >= 600 and s.crash_loop_n == 3


def test_runner_is_not_killed_while_it_finishes_its_swap(tmp_path):
    """A runner that needs 120 s to reach a safe point after SIGTERM is waited for, not SIGKILLed."""
    class Slow(Proc):
        def terminate(self):
            self.world.events.append(("term", self.name, round(self.world.t, 1)))
            self.term_at = self.world.t

        def poll(self):
            if self.rc is None and getattr(self, "term_at", None) is not None \
                    and self.world.t - self.term_at >= 120:
                self.rc = 0
            return self.rc

        def wait(self, timeout=None):
            if self.poll() is None:
                if self.world.t + timeout - self.term_at < 120:
                    self.world.t += timeout
                    raise subprocess.TimeoutExpired(self.name, timeout)
                self.world.t = self.term_at + 120
                self.poll()
            return self.rc

    def hook(w):
        if w.runner and w.t >= 1005:
            w.sup.signal = signal.SIGTERM

    w = World(hook)
    orig = w.popen

    def popen(cmd):
        if cmd[0] != "runner":
            return orig(cmd)
        p = Slow("runner", w)
        w.procs["runner"].append(p)
        w.events.append(("start", "runner", round(w.t, 1)))
        return p
    w.popen = popen
    sup = sv.Supervisor(settings(tmp_path), popen=w.popen, clock=w.clock, sleep=w.sleep, check=w.check,
                        detach=lambda p: None)
    w.sup = sup
    assert sup.run() == 0
    assert not [e for e in w.events if e[0] == "kill"]


def test_crash_loop_raises_an_alert_and_never_touches_tierfs(tmp_path):
    alerts = tmp_path / "alerts.jsonl"

    def hook(w):
        if w.runner and w.runner.rc is None and w.t - w.runner.started >= 1:
            w.runner.rc = 1
        if len(w.procs["runner"]) >= 6 and w.runner.rc is not None:
            w.sup.signal = signal.SIGTERM

    w, rc = run(tmp_path, hook, env={"SUPERVISE_BACKOFF": "2,8", "SUPERVISE_ALERTS": str(alerts)})
    assert rc == 0
    lines = [json.loads(x) for x in alerts.read_text().splitlines()]
    assert [x["kind"] for x in lines] == ["runner_crash_loop"]  # once per loop, not per exit
    assert len(w.starts("tierfs")) == 1
    assert [e for e in w.events if e[1] == "tierfs" and e[0] in ("term", "kill")] == [("term", "tierfs", w.events[-1][2])]


def test_crash_loop_is_posted_to_the_tiering_alert_route(tmp_path, monkeypatch):
    import threading
    from tiering.offload import alerting
    posted = []

    class Res:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class Opener:
        def open(self, req, timeout=None):
            posted.append((req.full_url, json.loads(req.data)))
            return Res()
    monkeypatch.setattr(alerting, "_OPENER", Opener())
    monkeypatch.setenv("TIERING_API", "http://api.example.test")
    monkeypatch.delenv("TIERING_ALERT_WEBHOOK_URL", raising=False)

    def hook(w):
        if w.runner and w.runner.rc is None and w.t - w.runner.started >= 1:
            w.runner.rc = 1
        if len(w.procs["runner"]) >= 6 and w.runner.rc is not None:
            w.sup.signal = signal.SIGTERM

    w, rc = run(tmp_path, hook, env={"SUPERVISE_BACKOFF": "2,8", "SUPERVISE_ALERTS": str(tmp_path / "a.jsonl")})
    assert rc == 0
    for t in threading.enumerate():
        if t.name == "alert-post":
            t.join(5)
    assert [b["kind"] for _, b in posted] == ["runner_crash_loop"]
    assert posted[0][0].endswith("/tiering/alert")


def test_a_long_run_rearms_the_crash_loop_alert(tmp_path):
    alerts = tmp_path / "alerts.jsonl"
    seen = {"n": 0}

    def hook(w):
        r = w.runner
        if r and r.rc is None:
            long_run = seen["n"] in (3,)  # the 4th run lasts past the reset window
            if w.t - r.started >= (700 if long_run else 1):
                r.rc = 1
                seen["n"] += 1
        if seen["n"] >= 9:
            w.sup.signal = signal.SIGTERM

    w, rc = run(tmp_path, hook, env={"SUPERVISE_BACKOFF": "2,2", "SUPERVISE_ALERTS": str(alerts)})
    assert rc == 0
    lines = alerts.read_text().splitlines()
    assert len([x for x in lines if "needs_you_closed" not in x]) == 2
    assert len([x for x in lines if "needs_you_closed" in x]) == 1  # the item closes when a run lasts


# ------------------------------------------------------------------ tierfs death while the runner stops slowly

def _detach_times(w, tierfs_died):
    """(time the mount was detached after tierfs died, time run() returned)."""
    return w.detach_t, w.t


def _slow_world(tmp_path, hook, **env):
    w = World(hook, stubborn_runner=True)  # the runner ignores SIGTERM until killed
    w.detach_t = []
    sup = sv.Supervisor(settings(tmp_path, TIERFS_MOUNT="/mnt/m", **env), popen=w.popen, clock=w.clock,
                        sleep=w.sleep, check=w.check,
                        detach=lambda p: w.detach_t.append(w.t))
    w.sup = sup
    return w, sup.run()


def test_tierfs_dying_detaches_its_mount_at_once_not_after_the_runner_stop(tmp_path):
    died = {}

    def hook(w):
        if w.runner and w.t >= 1010 and "t" not in died:
            died["t"] = w.t
            w.tierfs.rc = -9

    w, rc = _slow_world(tmp_path, hook)
    assert rc == 1
    # detach 0 is the start-up one; the next one must come within a second of the death, with the runner
    # (a 600 s stop) still running
    assert w.detach_t[1] - died["t"] <= 1
    assert w.t - died["t"] <= 30  # the runner is killed after the short dead-mount stop, not 600 s


def test_tierfs_dying_while_the_runner_stops_for_a_signal_is_seen(tmp_path):
    state = {}

    def hook(w):
        if w.runner and w.t >= 1010 and "sig" not in state:
            state["sig"] = w.t
            w.sup.signal = signal.SIGTERM
        elif "sig" in state and w.t >= state["sig"] + 50 and "dead" not in state:
            state["dead"] = w.t
            w.tierfs.rc = -9

    w, rc = _slow_world(tmp_path, hook)
    assert rc == 1
    assert w.detach_t[1] - state["dead"] <= 1
    assert w.t - state["dead"] <= 30


def test_tierfs_dying_while_the_runner_stops_for_a_pause_is_seen(tmp_path):
    state = {}
    pause = tmp_path / "runner.paused"

    def hook(w):
        if w.runner and w.t >= 1010 and "p" not in state:
            state["p"] = w.t
            pause.write_text("")
        elif "p" in state and w.t >= state["p"] + 50 and "dead" not in state:
            state["dead"] = w.t
            w.tierfs.rc = -9

    w, rc = _slow_world(tmp_path, hook)
    assert rc == 1
    assert state["dead"] - state["p"] < 100  # tierfs died while the runner was still stopping
    assert w.detach_t[1] - state["dead"] <= 1
    # the loop kept watching tierfs while the runner stopped: the mount was detached before the runner was
    # killed, not after a blocking stop
    kill = [t for (what, n, t) in w.events if what == "kill" and n == "runner"]
    assert kill and w.detach_t[1] < kill[0]
    assert w.t - state["dead"] <= 30


def test_default_alerts_file_follows_tiering_db(tmp_path):
    s = settings(tmp_path, TIERING_DB=str(tmp_path / "db" / "tiering.db"))
    assert s.alerts == str(tmp_path / "db" / "alerts.jsonl")
    assert settings(tmp_path).alerts == str(tmp_path / "alerts.jsonl")


def test_a_pause_resets_the_crash_loop_count(tmp_path):
    alerts = tmp_path / "alerts.jsonl"
    pause = tmp_path / "runner.paused"
    seen = {"n": 0, "paused": False}

    def hook(w):
        r = w.runner
        if r and r.rc is None and w.t - r.started >= 1 and not seen["paused"]:
            r.rc = 1
            seen["n"] += 1
            if seen["n"] == 2:  # two quick deaths, then a pause, then two more: never three in a row
                pause.write_text("")
                seen["paused"] = True
        if seen["paused"] and pause.exists() and w.runner.rc is not None and w.t > 1100:
            pause.unlink()
            seen["resumed"] = w.t
        if seen.get("resumed") and len(w.procs["runner"]) >= 4 and w.runner.rc is not None:
            w.sup.signal = signal.SIGTERM
        if seen.get("resumed") and w.runner.rc is None and w.t - w.runner.started >= 1:
            w.runner.rc = 1

    w, rc = run(tmp_path, hook, env={"SUPERVISE_BACKOFF": "2,2", "SUPERVISE_ALERTS": str(alerts),
                                     "SUPERVISE_CRASH_LOOP_N": "3"})
    assert rc == 0
    assert not alerts.exists() or alerts.read_text() == ""


def test_snapshot_metrics_writes_atomically_and_fails_silently(tmp_path):
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            ok = self.path == "/metrics"
            self.send_response(200 if ok else 404)
            self.end_headers()
            self.wfile.write(b"tierfs_manifests 3\n")

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    out = tmp_path / "tierfs-metrics.prom"
    sv.snapshot_metrics(f"http://127.0.0.1:{srv.server_port}/healthz", str(out))
    srv.shutdown()
    assert out.read_text() == "tierfs_manifests 3\n" and not (tmp_path / "tierfs-metrics.prom.tmp").exists()
    sv.snapshot_metrics("http://127.0.0.1:1/healthz", str(out))  # refused: no raise, old file kept
    assert out.exists()
    assert settings(tmp_path, TIERING_DB=str(tmp_path / "d" / "tiering.db")).prom == str(tmp_path / "d" / "tierfs-metrics.prom")
