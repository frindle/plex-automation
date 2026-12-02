"""The bulk restore drill (`runner bulk-restore`) through the real runner code: a dry run changes
nothing, verify-only proves the remote reads (and finds a dead one), --apply is killed in the
middle of a promote and the next call finishes every row with a hash check and an arr rescan,
and nothing it prints names a title or a path."""
import json
import os
import re
import signal
import subprocess
import sys

import stack as S

HERE = os.path.dirname(os.path.abspath(__file__))
A = "Movies/Alpha Movie (2001)/Alpha.Movie.2001.1080p.WEB-GRP.mkv"
B = "Movies/Bravo Movie (2002)/Bravo.Movie.2002.1080p.WEB-GRP.mkv"


def drill(stack, *args, kill_at="", **over):
    """One `bulk-restore` call with the runner's environment; (returncode, output)."""
    env = stack.env(E2E_KILL_AT=kill_at, **over)
    p = subprocess.run([sys.executable, os.path.join(HERE, "runner_shim.py"), "bulk-restore", *args],
                       cwd=os.path.join(S.REPO, "tiering"), env=env, capture_output=True,
                       text=True, timeout=300)
    return p.returncode, p.stdout + p.stderr


def tree(root):
    out = {}
    for dp, dn, fn in os.walk(root):
        for n in dn + fn:
            ls = os.lstat(os.path.join(dp, n))
            out[os.path.join(dp, n)] = (ls.st_mode, ls.st_size, ls.st_mtime_ns, ls.st_ino)
    return out


def no_names(text):
    assert not re.search(r"Alpha|Bravo|Movies/|/tmp/|tier-e2e", text), text


def test_bulk_restore_drill(stack):
    a, b = stack.add("a", A), stack.add("b", B)
    for f, m in zip((a, b), stack.radarr.movies):  # Radarr lists the folder of each movie
        m["path"] = os.path.dirname(f["arr"])
    stack.start()
    stack.wait_state([a, b], "offloaded")
    stack.stop()
    ids = {r["id"] for r in stack.rows()}
    assert len(ids) == 2

    # a dry run plans and touches nothing
    before, rows = tree(stack.disks[0]), stack.rows()
    rc, out = drill(stack)
    assert rc == 0 and "dry run: 2 rows" in out, out
    assert tree(stack.disks[0]) == before and stack.rows() == rows
    no_names(out)

    # verify-only: the remote answers STAT and sample reads for every offloaded row
    rc, out = drill(stack, "--verify-only", "--sample", "10", "--chunks", "2", "--seed", "1")
    assert rc == 0 and "2 of 2 offloaded rows sampled: 2 ok" in out, out
    no_names(out)
    assert tree(stack.disks[0]) == before and stack.rows() == rows

    # ... and finds a remote that cannot be read
    stack.zero(b, 0, b["size"])
    rc, out = drill(stack, "--verify-only", "--sample", "10", "--chunks", "3", "--seed", "1")
    row_b = stack.row(b)["id"]
    assert rc == 1 and f"failed {row_b}" in out and stack.row(a)["id"] not in out.split("failed")[1:], out
    no_names(out)
    with open(stack.zero_file, "w") as fh:
        json.dump({}, fh)

    # --apply is killed while the second chunk of the first promote is fetched
    rc, out = drill(stack, "--apply", "--min-free-gb", "0", kill_at="promote.fill2")
    assert rc == -signal.SIGKILL, out
    states = sorted(stack.state_of(f) for f in (a, b))
    assert states == ["offloaded", "promoting"], states
    stack.assert_intact([a, b])  # still readable right after the crash

    # the next call resumes the promoting row and finishes both, hash-checked; tierfs is
    # down, so no rescan is sent: the arr would see the dangling links of the rest
    plex = stack.plex
    plex.locations["Movies"] = [S.SHARE + "/Movies"]
    down = f"127.0.0.1:{S.free_port()}"  # nothing listens there
    rc, out = drill(stack, "--apply", "--min-free-gb", "0", TIERFS_HTTP=down,
                    TIERING_NOTIFY_HEALTH_WAIT_S="0")
    assert rc == 0 and "2 restored, 0 failed" in out and "0 rescanned" in out, out
    assert "2 rescans waiting" in out, out
    no_names(out)
    names = [c.get("name") for c in stack.radarr.commands]
    assert "RescanMovie" not in names and plex.refreshes == [], (names, plex.refreshes)
    for f in (a, b):
        assert stack.state_of(f) == "whole"
        assert not os.path.islink(f["disk"])
        assert S.sha256_file(f["disk"]) == f["sha256"]
        assert os.lstat(f["disk"]).st_mtime_ns == f["mtime_ns"]
    assert stack.leftovers() == []

    # tierfs is back: the waiting rescans go out, arr and a real Plex folder scan
    up = S.HealthServer()
    try:
        rc, out = drill(stack, "--apply", "--min-free-gb", "0", TIERFS_HTTP=up.addr)
    finally:
        up.close()
    assert rc == 0 and "2 rescanned" in out and "0 rescans waiting" in out, out
    no_names(out)
    names = [c.get("name") for c in stack.radarr.commands]
    assert names.count("RescanMovie") >= 2, names
    assert len(plex.refreshes) == 2, plex.refreshes

    # nothing is left to do
    rc, out = drill(stack, "--apply", "--min-free-gb", "0")
    assert rc == 0 and "0 rows to restore" in out, out
