"""A real SIGTERM against a real runner process (stop_child.py: runner.main with the real state module and
the real ops.promote / ops.demote, a fake Plex and a slow fake remote). docker stop must not wait for a
whole promote, must never stop inside a demote's swap, and everything it leaves resumes."""
import hashlib
import os
import signal
import subprocess
import sys
import time

import pytest

from tiering.offload import ops, runner
from tiering.offload import state as st

HERE = os.path.dirname(os.path.abspath(__file__))
CHILD = os.path.join(HERE, "stop_child.py")
MIB = 1024 * 1024
ID = "0123456789abcdef"
MTIME_NS = 1711393377123456789


def _punch_supported(d):
    p = os.path.join(d, "probe")
    try:
        with open(p, "wb") as f:
            f.write(b"x" * (4 * MIB))
        fd = os.open(p, os.O_RDWR)
        try:
            ops.punch_hole(fd, MIB, MIB)
        finally:
            os.close(fd)
        return True
    except OSError:
        return False


def test_the_two_stop_reasons_agree():
    assert runner.STOPPED_REASON == ops.STOPPED


class Site:
    def __init__(self, root):
        self.root = str(root)
        for d in ("lib", "stubs", "manifests", "mount", "mark"):
            os.mkdir(os.path.join(self.root, d))
        open(os.path.join(self.root, "events.jsonl"), "w").close()
        self.lib = os.path.join(self.root, "lib", "Movie (2020).mkv")
        self.data = os.urandom(48 * MIB)
        with open(self.lib, "wb") as f:
            f.write(self.data)
        os.utime(self.lib, ns=(MTIME_NS, MTIME_NS))
        with open(os.path.join(self.root, "remote.bin"), "wb") as f:
            f.write(self.data)
        self.sha = hashlib.sha256(self.data).hexdigest()
        self.stub = os.path.join(self.root, "stubs", f"{ID}.mkv")
        self.entry = os.path.join(self.root, "mount", f"{ID}.mkv")
        self.fill = os.path.join(self.root, "manifests", f"{ID}.fill")
        self.db = st.open_db(os.path.join(self.root, "state.db"))
        self.row = {"id": ID, "lib_path": self.lib, "remote_path": "/r/Movie.mkv",
                    "nzb_path": "/n/Movie.nzb", "rating_key": "1", "kind": "movie", "sha256": self.sha}
        st.upsert(self.db, self.row)

    def kw(self, **extra):
        kw = dict(stub_root=os.path.join(self.root, "stubs"),
                  manifest_dir=os.path.join(self.root, "manifests"),
                  tierfs_mount=os.path.join(self.root, "mount"), apply=True,
                  open_check=lambda p: [], open_poll=0.01, mount_wait=1.0)
        kw.update(extra)
        return kw

    def fake_tierfs(self):
        if os.path.exists(os.path.join(self.root, "manifests", f"{ID}.json")) \
                and not os.path.lexists(self.entry):
            os.symlink(self.stub, self.entry)

    def offload_fully(self):
        res = ops.offload(self.db, self.row, **self.kw(after_step=lambda s: self.fake_tierfs()))
        assert res.ok and res.state == "offloaded", res

    def stop_after_step_1(self):
        class Crash(Exception):
            pass

        def hook(step):
            if step == 1:
                raise Crash

        with pytest.raises(Crash):
            ops.offload(self.db, self.row, **self.kw(after_step=hook))

    def row_now(self):
        return st.get(self.db, ID)

    def fill_lines(self):
        try:
            with open(self.fill) as f:
                return [x for x in f.read().split("\n") if x.strip()]
        except OSError:
            return []

    def sha_of(self, path):
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()


@pytest.fixture
def site(tmp_path):
    if not _punch_supported(str(tmp_path)):
        pytest.skip("filesystem does not support FALLOC_FL_PUNCH_HOLE")
    s = Site(tmp_path)
    yield s
    s.db.close()


def start(site, mode, **env):
    e = {**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(os.path.dirname(HERE))), **env}
    p = subprocess.Popen([sys.executable, CHILD, site.root, mode], stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, env=e)
    assert p.stdout.readline().strip() == b"READY", "the runner process did not start"
    return p


def wait_for(pred, what, timeout=60.0, proc=None):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.05)
    log = ""
    if proc is not None:
        proc.kill()
        log = proc.stdout.read().decode(errors="replace")[-4000:]
    raise AssertionError(f"timed out waiting for {what}\n{log}")


def sigterm(p, limit=30.0):
    t0 = time.monotonic()
    p.send_signal(signal.SIGTERM)
    try:
        rc = p.wait(timeout=limit)
    except subprocess.TimeoutExpired:
        p.kill()
        raise AssertionError(f"the runner did not stop within {limit} s of SIGTERM:\n"
                             + p.stdout.read().decode(errors="replace")[-3000:])
    out = p.stdout.read().decode(errors="replace")
    return rc, time.monotonic() - t0, out


def test_sigterm_in_a_running_promote_stops_at_a_chunk_and_the_next_run_finishes_it(site):
    site.offload_fully()
    st.set_state(site.db, ID, "promoting", step=0)
    p = start(site, "promote_slow")
    try:
        wait_for(lambda: len(site.fill_lines()) >= 2, "two chunks of the middle to be filled")
        kept_before = len(site.fill_lines())
        rc, took, out = sigterm(p)
    finally:
        if p.poll() is None:
            p.kill()
    assert rc == 0, out[-2000:]
    assert took < 30, took
    row = site.row_now()
    assert row["state"] == "promoting", (row["state"], out[-2000:])
    assert os.path.islink(site.lib)  # not swapped
    kept = site.fill_lines()
    assert len(kept) >= kept_before >= 2, "the fill file keeps every chunk written before the stop"
    assert not [x for x in kept if x.startswith("failed")]
    # the next start resumes from the fill file: only the chunks still missing are read
    p2 = start(site, "promote_fast")
    try:
        wait_for(lambda: (site.row_now() or {}).get("state") == "whole", "the promote to finish")
    finally:
        rc2, _, out2 = sigterm(p2)
    assert rc2 == 0, out2[-2000:]
    assert os.path.isfile(site.lib) and not os.path.islink(site.lib)
    assert site.sha_of(site.lib) == site.sha


def test_sigterm_before_a_demotes_swap_leaves_the_file_whole_and_the_next_run_offloads_it(site):
    site.stop_after_step_1()
    p = start(site, "demote", STOP_CHILD_HOLD_S="6")
    try:
        wait_for(lambda: os.path.exists(os.path.join(site.root, "mark", "step-3")), "step 3 of the demote", proc=p)
        rc, took, out = sigterm(p)
    finally:
        if p.poll() is None:
            p.kill()
    assert rc == 0, out[-2000:]
    assert not os.path.exists(os.path.join(site.root, "mark", "step-4")), "the swap must not run"
    assert os.path.isfile(site.lib) and not os.path.islink(site.lib)
    assert site.sha_of(site.lib) == site.sha
    row = site.row_now()
    assert row["state"] == "offloading" and row["step"] == 3
    p2 = start(site, "demote", STOP_CHILD_HOLD_S="0")
    try:
        wait_for(lambda: (site.row_now() or {}).get("state") == "offloaded", "the demote to finish")
    finally:
        rc2, _, out2 = sigterm(p2)
    assert rc2 == 0, out2[-2000:]
    assert os.path.islink(site.lib)


def test_sigterm_after_a_demotes_swap_lets_it_run_to_offloaded(site):
    site.stop_after_step_1()
    p = start(site, "demote", STOP_CHILD_HOLD_S="3")
    try:
        wait_for(lambda: os.path.exists(os.path.join(site.root, "mark", "step-4")), "the swap of the demote", proc=p)
        rc, took, out = sigterm(p)
    finally:
        if p.poll() is None:
            p.kill()
    assert rc == 0, out[-2000:]
    assert site.row_now()["state"] == "offloaded", out[-2000:]
    assert os.path.islink(site.lib)
    assert took < 30
