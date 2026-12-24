"""Run tierfs and the offload runner together: the main process of the `tiering` container (tiering/Dockerfile,
docker-compose.tiering.yml).

tierfs is the FUSE mount that Plex and the arrs read offloaded files through. The runner moves files off and back
and works through that mount. So the mount comes up first and goes down last:
  0. Before tierfs starts, hold Radarr's and Sonarr's "rescan after refresh" (arr_guard.hold_at_start), while
     offloaded links exist: the links dangle until tierfs is up, and after a power loss, an OOM kill or a SIGKILL
     nothing else held the arrs, whose overdue refresh would drop the file records. An arr that did not answer is
     tried again every SUPERVISE_GUARD_RETRY_S (default 10) while tierfs is not up yet; the runner's own guard
     takes over once it runs and puts the owner's value back when the stack is healthy.
  1. Start tierfs and wait until its /healthz answers (SUPERVISE_TIERFS_WAIT_S, default 120 s). If it exits first
     or never answers, stop it and exit non-zero: Docker's restart policy tries again.
  2. Start the runner. Whenever the runner exits, start it again after a back-off (10 s, doubling up to 5 min, and
     back to 10 s once a run lasted 10 min). The mount stays up meanwhile, so playback is never touched.
  3. If tierfs exits on its own, stop the runner and exit non-zero, so Docker restarts both. The runner never runs
     without the mount. A tierfs that died leaves a dead FUSE mount at TIERFS_MOUNT, on the host too (the bind is
     shared), and Docker cannot bind that path again ("file exists" / "transport endpoint is not connected"), so
     the restart would fail for good. So before it starts tierfs and whenever it exits, the supervisor detaches any
     FUSE mount still at TIERFS_MOUNT; the detach reaches the host the same way the mount did.
  4. On SIGTERM or SIGINT (docker stop): stop the runner first (SIGTERM, SIGKILL after SUPERVISE_RUNNER_STOP_S,
     default 600), then tierfs, which unmounts (SUPERVISE_TIERFS_STOP_S, default 20). The compose file's
     stop_grace_period covers both, so `docker stop` can take about 11 minutes. (Unraid's array stop and shutdown
     use their own Docker stop time-out, which can cut this short: see the README.)
     What the runner does on SIGTERM is runner.py's part. Today it sets its stop event and joins its threads: it
     starts no new file, but the file in hand runs to its end, because neither the promote chunk loop nor a
     demote, the weekly check or a restore looks at the stop event. So a demote, a swap or a short promote
     finishes within the 600 s, and a long promote is still killed mid-fetch. A kill costs time, not data: each
     promote chunk is fdatasync'd before the fill file lists it, so the next start resumes the fill, and every
     offload, promote and restore step resumes after a crash (ops.py's crash points, tested in test_ops*.py). A
     stop check in those loops belongs to runner.py and ops.py; once it is there this default can come down.
     The wait never blocks the loop: tierfs is watched all the time. If it dies meanwhile, its dead mount is
     detached at once and the runner gets only SUPERVISE_RUNNER_DEAD_STOP_S (default 20) more. That is a
     deliberate trade: every offloaded library file dangles until Docker restarts the container with a new
     tierfs, so a quick restart is worth more than letting a promote's last steps (its sha256 check, its swap)
     finish; those resume on the next start, as above.
     A runner that keeps dying (SUPERVISE_CRASH_LOOP_N runs in a row, default 3, each ended within
     SUPERVISE_RESET_S of its start) writes a runner_crash_loop line to the alerts file, once per loop; a run of
     SUPERVISE_RESET_S or more, or a pause, re-arms it. The alerts file is SUPERVISE_ALERTS, else TIERING_ALERTS,
     else alerts.jsonl next to TIERING_DB (the runner's own default), else next to the pause file.
     tierfs is never restarted for it, and files that still have their local head and tail keep playing.
     A player reading an offloaded middle waits for the runner's promote (tierfs TIERFS_WAIT_S, 900 s, then EIO), so
     those reads fail while the runner is down: the alert says so. Serving them without a live runner needs a
     tierfs change and is not done here.
  5. Pausing offloading without touching the mount: while the pause file exists (SUPERVISE_PAUSE_FILE, default
     /state/runner.paused, so `${TIERING_STATE_DIR}/runner.paused` on the host), the runner is stopped and not
     started again. Delete the file and it starts within a second.
`python -m offload.supervise --health` is the healthcheck: exit 0 when both /healthz endpoints answer 200, or
tierfs's does and the runner is paused.

Before either starts, gpu.prepare gives ffmpeg the host's NVIDIA GPU when docker-compose.tiering-gpu.yml is
loaded (device nodes and driver library links; nothing in it can keep the container from starting).
Both programs read their own settings from the environment. TIERFS_HTTP and TIERING_HTTP (defaults 127.0.0.1:9109
and 127.0.0.1:8471) are read here too, so the checks reach the same ports.
For tests: SUPERVISE_TIERFS and SUPERVISE_RUNNER replace the commands (JSON lists), and SUPERVISE_BACKOFF="min,max",
SUPERVISE_RESET_S and the stop timeouts shorten the timings.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request

TIERFS_CMD = ["/usr/local/bin/tierfs"]
RUNNER_CMD = [sys.executable, "-u", "-m", "offload.runner"]
TICK = 0.2
# Health checks go straight to localhost, never through an http_proxy from the environment.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def log(msg: str) -> None:
    print(f"supervise: {msg}", file=sys.stderr, flush=True)


def _num(env, name, default) -> float:
    try:
        return float(env.get(name) or default)
    except ValueError:
        return float(default)


def local_url(spec: str | None, default: str) -> str:
    """The /healthz URL for a listen address such as 127.0.0.1:9109, :9109 or 0.0.0.0:9109."""
    host, _, port = (spec or default).rpartition(":")
    if host in ("", "0.0.0.0", "::", "[::]"):
        host = "127.0.0.1"
    return f"http://{host}:{port}/healthz"


class Settings:
    def __init__(self, env):
        self.tierfs = json.loads(env["SUPERVISE_TIERFS"]) if env.get("SUPERVISE_TIERFS") else list(TIERFS_CMD)
        self.runner = json.loads(env["SUPERVISE_RUNNER"]) if env.get("SUPERVISE_RUNNER") else list(RUNNER_CMD)
        self.tierfs_url = local_url(env.get("TIERFS_HTTP"), "127.0.0.1:9109")
        self.runner_url = local_url(env.get("TIERING_HTTP"), "127.0.0.1:8471")
        self.wait_s = _num(env, "SUPERVISE_TIERFS_WAIT_S", 120)
        lo, _, hi = (env.get("SUPERVISE_BACKOFF") or "10,300").partition(",")
        self.backoff_min = float(lo)
        self.backoff_max = max(self.backoff_min, float(hi or lo))
        self.reset_s = _num(env, "SUPERVISE_RESET_S", 600)
        self.runner_stop_s = _num(env, "SUPERVISE_RUNNER_STOP_S", 600)
        self.tierfs_stop_s = _num(env, "SUPERVISE_TIERFS_STOP_S", 20)
        self.runner_dead_stop_s = _num(env, "SUPERVISE_RUNNER_DEAD_STOP_S", 20)
        self.pause_file = env.get("SUPERVISE_PAUSE_FILE") or "/state/runner.paused"
        self.mount = env.get("TIERFS_MOUNT") or None
        self.guard_retry_s = _num(env, "SUPERVISE_GUARD_RETRY_S", 10)
        self.env = env
        self.crash_loop_n = max(1, int(_num(env, "SUPERVISE_CRASH_LOOP_N", 3)))
        # The same file the runner writes: TIERING_ALERTS, else alerts.jsonl next to TIERING_DB.
        base = env.get("TIERING_DB") or self.pause_file
        self.prom = os.path.join(os.path.dirname(os.path.abspath(base)), "tierfs-metrics.prom")
        self.alerts = (env.get("SUPERVISE_ALERTS") or env.get("TIERING_ALERTS")
                       or os.path.join(os.path.dirname(os.path.abspath(base)), "alerts.jsonl"))

    def paused(self) -> bool:
        return os.path.exists(self.pause_file)


def _unescape(s: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def fuse_mounted(path: str, mountinfo: str | None = None) -> bool:
    """Whether a FUSE file system is mounted exactly at path. Read from mountinfo, never by touching the path: a
    dead FUSE mount answers every stat with ENOTCONN."""
    if mountinfo is None:
        try:
            with open("/proc/self/mountinfo") as f:
                mountinfo = f.read()
        except OSError:
            return False
    want = os.path.normpath(path)
    for ln in mountinfo.splitlines():
        left, sep, right = ln.partition(" - ")
        f, r = left.split(), right.split()
        if sep and len(f) > 4 and r and _unescape(f[4]) == want and r[0].startswith("fuse"):
            return True
    return False


def detach(path: str | None) -> None:
    """Lazily unmount every FUSE mount stacked at path (MNT_DETACH, fusermount3 -u -z as the fallback)."""
    if not path:
        return
    for _ in range(8):  # one per stacked mount; never loops forever
        if not fuse_mounted(path):
            return
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.umount2(os.fsencode(path), 2) != 0:  # 2 = MNT_DETACH
            err = os.strerror(ctypes.get_errno())
            r = subprocess.run(["fusermount3", "-u", "-z", path], capture_output=True)
            if r.returncode != 0:
                log(f"could not detach the FUSE mount at {path}: {err}")
                return
        log(f"detached a FUSE mount left at {path}")


def healthy(url: str, timeout: float = 3.0) -> bool:
    try:
        with _OPENER.open(url, timeout=timeout) as r:
            return r.status == 200
    except Exception:  # refused, timed out, HTTP error, garbled reply: all mean "not healthy"
        return False


def snapshot_metrics(url: str, path: str, timeout: float = 3.0) -> None:
    """Copy tierfs's /metrics to `path` (tmp + rename) for the media-metrics collector, which cannot reach
    tierfs's loopback. Best effort: a failure leaves the old file to age out."""
    try:
        with _OPENER.open(url.replace("/healthz", "/metrics"), timeout=timeout) as r:
            body = r.read(1 << 20)
        tmp = path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(body)
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        log(f"metrics snapshot: {type(e).__name__}")


def stop(name: str, proc, timeout: float) -> None:
    if proc is None or proc.poll() is not None:
        return
    log(f"stopping {name}")
    proc.terminate()
    try:
        proc.wait(timeout)
    except subprocess.TimeoutExpired:
        log(f"{name} did not stop within {timeout:.0f}s: killing it")
        proc.kill()
        proc.wait()


def write_alert(path: str, kind: str, **detail) -> None:
    """Append one line to the runner's alerts file (same shape as the runner's own alerts)."""
    rec = {"ts": time.time(), "kind": kind, "id": "supervise", **detail}
    log(f"ALERT {kind} {json.dumps(detail, sort_keys=True)}")
    try:
        with open(path, "a") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
    except OSError as e:
        log(f"cannot write the alerts file: {type(e).__name__}")
    try:  # also to TIERING_API/tiering/alert (posted on a non-daemon thread, so it outlives a quick exit)
        from . import alerting
        alerting.channel_from_env(os.environ).deliver(kind, "supervise", detail)
    except Exception as e:  # noqa: BLE001  # delivery is best effort
        log(f"alert delivery failed: {type(e).__name__}")


def _exit_code(rc) -> int:
    return rc if isinstance(rc, int) and rc > 0 else 1


def hold_arrs(env) -> bool:
    """arr_guard.hold_at_start, logged. True when there is nothing to try again (no arr failed)."""
    try:
        from . import arr_guard
        res = arr_guard.hold_at_start(env)
    except Exception as e:  # noqa: BLE001  # never keeps tierfs from starting
        log(f"arr guard: {type(e).__name__}")
        return True
    for name, r in sorted(res.items()):
        log(f"arr guard {name}: {r}")
    return not any(str(r).startswith("failed") for r in res.values())


class Supervisor:
    def __init__(self, settings: Settings, popen=subprocess.Popen, clock=time.monotonic, sleep=time.sleep,
                 check=healthy, detach=detach, guard=hold_arrs, alert=None):
        self.s = settings
        self.popen = popen
        self.clock = clock
        self.sleep = sleep
        self.check = check
        self.detach = detach
        self.guard = guard
        self.guard_done, self.guard_next = False, 0.0
        self.alert = alert or (lambda kind, **d: write_alert(self.s.alerts, kind, **d))
        self.signal = None
        self.runner_starts = 0

    def _hold_arrs(self) -> None:
        """Hold the arrs before tierfs is up; an arr that did not answer is tried again later."""
        try:
            self.guard_done = bool(self.guard(self.s.env))
        except Exception as e:  # noqa: BLE001
            log(f"arr guard: {type(e).__name__}")
            self.guard_done = True
        self.guard_next = self.clock() + self.s.guard_retry_s

    def on_signal(self, signum, _frame=None) -> None:
        self.signal = signum

    def _wait_for_tierfs(self, tierfs):
        """None once tierfs answers, else the exit code to return."""
        s = self.s
        deadline = self.clock() + s.wait_s
        while not self.check(s.tierfs_url):
            if not self.guard_done and self.clock() >= self.guard_next:
                self._hold_arrs()
            if self.signal:
                stop("tierfs", tierfs, s.tierfs_stop_s)
                return 0
            rc = tierfs.poll()
            if rc is not None:
                log(f"tierfs exited ({rc}) before its health check answered")
                return _exit_code(rc)
            # asked once more: the arr guard above can take long (an arr that hangs); tierfs may have come up meanwhile
            if self.clock() > deadline and not self.check(s.tierfs_url):
                log(f"tierfs did not answer its health check within {s.wait_s:.0f}s")
                stop("tierfs", tierfs, s.tierfs_stop_s)
                return 1
            self.sleep(0.5)
        return None

    def _stop_runner(self, runner, tierfs, timeout):
        """Stop the runner without blocking the loop: SIGTERM, then poll it and tierfs until it exits or
        `timeout` passes (then SIGKILL). None when tierfs stayed up; else tierfs's exit code, when it died
        meanwhile: its dead mount is detached at once and the runner gets only runner_dead_stop_s more."""
        s = self.s
        if runner is None or runner.poll() is not None:
            return None
        log("stopping runner")
        runner.terminate()
        deadline = self.clock() + timeout
        trc = None
        while runner.poll() is None:
            if trc is None:
                trc = tierfs.poll()
                if trc is not None:
                    log(f"tierfs exited ({trc}) while the runner was stopping: detaching its mount now")
                    self.detach(s.mount)
                    deadline = min(deadline, self.clock() + s.runner_dead_stop_s)
            if self.clock() >= deadline:
                log(f"runner did not stop within {timeout:.0f}s: killing it")
                runner.kill()
                try:
                    runner.wait(10)
                except subprocess.TimeoutExpired:
                    pass
                break
            self.sleep(TICK)
        return None if trc is None else _exit_code(trc)

    def run(self) -> int:
        self.detach(self.s.mount)
        try:
            return self._run()
        finally:
            self.detach(self.s.mount)

    def _run(self) -> int:
        s = self.s
        self._hold_arrs()  # before tierfs: its links dangle until it is up
        log("starting tierfs")
        tierfs = self.popen(s.tierfs)
        rc = self._wait_for_tierfs(tierfs)
        if rc is not None:
            return rc
        log("tierfs is up")
        runner = None
        started = next_start = self.clock()
        backoff = s.backoff_min
        quick_deaths = 0
        alerted = False
        was_paused = False
        next_prom = 0.0
        while True:
            if self.signal:
                log(f"signal {self.signal}: stopping the runner, then tierfs")
                rc = self._stop_runner(runner, tierfs, s.runner_stop_s)
                if rc is not None:
                    return rc
                stop("tierfs", tierfs, s.tierfs_stop_s)
                return 0
            rc = tierfs.poll()
            if rc is not None:
                log(f"tierfs exited ({rc}): detaching its mount, then stopping the runner so Docker restarts")
                self.detach(s.mount)  # first: every L symlink dangles until this
                self._stop_runner(runner, tierfs, s.runner_dead_stop_s)
                return _exit_code(rc)
            now = self.clock()
            if s.paused():
                if not was_paused:
                    log(f"{s.pause_file} exists: the runner is paused (tierfs stays up); delete it to resume")
                    was_paused = True
                rc = self._stop_runner(runner, tierfs, s.runner_stop_s)
                if rc is not None:
                    return rc
                runner, next_start, backoff = None, now, s.backoff_min
                quick_deaths, alerted = 0, False
            elif was_paused:
                log("pause file gone: resuming the runner")
                was_paused = False
            elif runner is None:
                if now >= next_start:
                    log("starting the runner")
                    runner = self.popen(s.runner)
                    self.runner_starts += 1
                    started = now
            else:
                rc = runner.poll()
                if rc is not None:
                    ran = now - started
                    if ran >= s.reset_s:
                        if alerted:
                            self.alert("needs_you_closed", needs_you={"key": "crash_loop", "close": True,
                                                                      "outcome": "The runner runs again."})
                        backoff = s.backoff_min
                        quick_deaths, alerted = 0, False
                    else:
                        quick_deaths += 1
                    if quick_deaths >= s.crash_loop_n and not alerted:
                        alerted = True
                        self.alert("runner_crash_loop", exits=quick_deaths, last_rc=rc, needs_you={
                                       "key": "crash_loop", "title": "The tiering runner keeps crashing", "actions": ["leave"],
                                       "text": "The runner stops within moments of every start. Files already on the library "
                                               "disk play; offloaded ones cannot be read until it runs again."},
                                   note="tierfs stays up; files with a local head and tail play, but reads of an "
                                        "offloaded middle wait for a promote and fail after TIERFS_WAIT_S")
                    log(f"runner exited ({rc}) after {ran:.0f}s; starting it again in {backoff:.0f}s "
                        "(tierfs stays up)")
                    runner, next_start = None, now + backoff
                    backoff = min(backoff * 2, s.backoff_max)
            if now >= next_prom:
                next_prom = now + 60
                snapshot_metrics(s.tierfs_url, s.prom)
            self.sleep(TICK)


def health(s: Settings, check=healthy) -> int:
    paused = s.paused()
    bad = [name for name, url in (("tierfs", s.tierfs_url), ("runner", s.runner_url))
           if not (name == "runner" and paused) and not check(url)]
    print("unhealthy: " + ", ".join(bad) if bad else "ok (runner paused)" if paused else "ok")
    return 1 if bad else 0


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    s = Settings(os.environ)
    if argv == ["--health"]:
        return health(s)
    if argv:
        print("usage: python -m offload.supervise [--health]", file=sys.stderr)
        return 2
    if healthy(s.tierfs_url):
        # a second copy beside the running one (started by hand inside the container): its first step would detach
        # the mount every stream reads through. At a container start nothing answers yet.
        log("tierfs already answers its health check: a supervisor runs here, not starting a second one")
        return 1
    try:
        from . import gpu
        gpu.prepare(os.environ, log)  # before the children start, so their ffmpeg finds the device nodes and driver
    except Exception as e:  # noqa: BLE001  # the GPU is optional: encodes run on the CPU without it
        log(f"gpu: {type(e).__name__}: {e}")
    sup = Supervisor(s)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, sup.on_signal)
    return sup.run()


if __name__ == "__main__":
    sys.exit(main())
