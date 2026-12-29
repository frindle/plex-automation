"""Plex's background jobs against the daily byte budget, on the real tierfs mount.

A reader named like a Plex Transcoder and given a job's command line reads a whole offloaded file.
The job must never start a promote (no want, no fill file, the row stays offloaded), what it reads
must be right, a job that starts with budget left reads its file to the end, the next one is refused with
a clean read error right away, and the next UTC day's budget lets it go on. A player is never refused.
Needs the real mount (E2E_TIERFS_BIN), so it is skipped on the emulated one.
"""
import datetime
import hashlib
import json
import os
import subprocess
import sys
import time

import pytest

import stack as S

pytestmark = pytest.mark.skipif(not S.TIERFS_BIN, reason="needs the real tierfs mount")

MOVIE = "Movies/Alpha Movie (2001)/Alpha.Movie.2001.1080p.WEB-GRP.mkv"
BUDGET = 20 * S.MIB
SIZE = 160 * S.MIB  # head 1/5, tail 32 MiB, so about 96 MiB of middle comes from the remote
WAIT_S = int(os.environ.get("E2E_WAIT_S", "30"))

# What each Plex background job passes to the transcoder (the file is the -i argument).
JOBS = {
    "preview_thumbnails": ["-vf", "fps=0.1,scale=320:-1", "/cfg/Library/Contents/Indexes/tmp/img-%06d.jpg"],
    "intro_credits": ["-ac", "1", "-ar", "8000", "-f", "flac", "/cfg/Transcode/Detection/a.flac"],
    "loudness": ["-af", "loudnorm=I=-23", "-f", "null", "-"],
    "deep_analysis": ["-ac", "1", "-ar", "16000", "-f", "wav", "/cfg/Transcode/track-0001.wav"],
    "chapter_thumbnails": ["-vf", "fps=0.01", "-f", "image2", "/cfg/Library/thumb-%d.jpg"],
    "optimize": ["-codec:0", "h264", "-f", "mp4", "/data/Plex Versions/Optimized for TV/out.mp4"],
}

READER = """#!{py}
import hashlib, sys
args = sys.argv[1:]
path = args[args.index("-i") + 1]
h, n = hashlib.sha256(), 0
try:
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
            n += len(b)
except OSError as e:
    print(n, h.hexdigest())
    print("read error", e.errno, file=sys.stderr)
    sys.exit(3)
print(n, h.hexdigest())
"""


def reader_script(stack):
    d = os.path.join(stack.root, "tc")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "Plex Transcoder")  # the process name tierfs reads is the script's file name
    with open(p, "w") as fh:
        fh.write(READER.format(py=sys.executable))
    os.chmod(p, 0o755)
    return p


def run_job(stack, f, job, timeout=90):
    """-> (exit code, bytes read, sha256 of them, seconds)."""
    t = time.monotonic()
    r = subprocess.run([reader_script(stack), "-i", f["disk"]] + JOBS[job], capture_output=True, timeout=timeout)
    n, _, digest = r.stdout.decode().partition(" ")
    return r.returncode, int(n), digest.strip(), time.monotonic() - t


def prefix_sha(stack, f, n):
    h, left = hashlib.sha256(), n
    with open(os.path.join(stack.remote, f["remote"]), "rb") as fh:
        while left:
            b = fh.read(min(S.MIB, left))
            h.update(b)
            left -= len(b)
    return h.hexdigest()


def budget_file(stack):
    with open(os.path.join(stack.manifests, "bg_budget.json")) as fh:
        return json.load(fh)


def assert_no_promote(stack, f):
    assert stack.tierfs_events("want") == [], "a background job asked for a promote"
    assert not [n for n in os.listdir(stack.manifests) if n.endswith(".fill")], "a fill file appeared"
    assert stack.state_of(f) == "offloaded"


def restart_tierfs(stack):
    stack.tierfs.terminate()
    try:
        stack.tierfs.wait(20)
    except subprocess.TimeoutExpired:
        stack.tierfs.kill()
        stack.tierfs.wait(10)
    subprocess.run(["fusermount3", "-u", "-z", stack.mount], capture_output=True)
    S.wait_until(lambda: not os.path.ismount(stack.mount), 20, what="the old mount to go")
    stack._start_tierfs()


@pytest.fixture
def small(make_stack, monkeypatch):
    monkeypatch.setenv("TIERFS_BG_BYTES_PER_DAY", str(BUDGET))
    stack = make_stack()
    f = stack.add("m", MOVIE, size=SIZE)
    stack.start()
    stack.wait_state(f, "offloaded")
    return stack, f


@pytest.mark.parametrize("job", sorted(JOBS))
def test_a_spent_budget_stops_the_next_job_not_the_running_one(small, job):
    stack, f = small
    code, n, digest, _ = run_job(stack, f, job)
    assert (code, n, digest) == (0, f["size"], f["sha256"]), "a job must not be cut off in the middle of a file"
    spent = budget_file(stack)["spent_bytes"]
    assert spent >= BUDGET
    code, n, digest, secs = run_job(stack, f, job)
    assert code == 3, "the job must end in a read error once the budget is spent"
    assert 0 < n < f["size"]
    assert digest == prefix_sha(stack, f, n), "the bytes read before the refusal are wrong"
    assert secs < WAIT_S, "a refused read must not wait out TIERFS_WAIT_S"
    b = budget_file(stack)
    assert b["limit_bytes"] == BUDGET
    assert b["spent_bytes"] == spent, "a refused job fetched something"
    assert_no_promote(stack, f)


@pytest.mark.parametrize("job", sorted(JOBS))
def test_job_finishes_within_the_default_budget(make_stack, job):
    stack = make_stack()
    f = stack.add("m", MOVIE, size=SIZE)
    stack.start()
    stack.wait_state(f, "offloaded")
    code, n, digest, _ = run_job(stack, f, job)
    assert (code, n, digest) == (0, f["size"], f["sha256"])
    b = budget_file(stack)
    assert 0 < b["spent_bytes"] < b["limit_bytes"] and b["limit_bytes"] == (1 << 63) - 1
    assert_no_promote(stack, f)


def test_next_day_budget_lets_the_job_go_on(small):
    stack, f = small
    run_job(stack, f, "loudness")
    code, _, _, _ = run_job(stack, f, "loudness")
    assert code == 3
    # the file says it was spent yesterday; a new day starts at zero
    b = budget_file(stack)
    yesterday = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    with open(os.path.join(stack.manifests, "bg_budget.json"), "w") as fh:
        json.dump({"day": yesterday, "spent_bytes": b["spent_bytes"], "limit_bytes": b["limit_bytes"]}, fh)
    restart_tierfs(stack)
    code, n2, digest, _ = run_job(stack, f, "loudness")
    assert (code, n2, digest) == (0, f["size"], f["sha256"]), "the new day's budget should carry the job to the end"
    b2 = budget_file(stack)
    assert b2["day"] != yesterday and 0 < b2["spent_bytes"] <= f["size"]
    assert_no_promote(stack, f)


def test_restart_keeps_the_days_spending(small):
    stack, f = small
    run_job(stack, f, "loudness")
    spent = budget_file(stack)["spent_bytes"]
    assert spent >= BUDGET
    restart_tierfs(stack)
    assert budget_file(stack)["spent_bytes"] == spent
    code, _, _, _ = run_job(stack, f, "deep_analysis")
    assert code == 3, "the spent budget was forgotten at the restart"
    assert budget_file(stack)["spent_bytes"] <= spent + S.CHUNK


def test_player_is_not_refused_with_the_budget_spent(small):
    stack, f = small
    run_job(stack, f, "optimize")
    assert budget_file(stack)["spent_bytes"] >= BUDGET
    t = time.monotonic()
    assert stack.player_read(f) == f["sha256"]
    assert time.monotonic() - t < WAIT_S + 30
