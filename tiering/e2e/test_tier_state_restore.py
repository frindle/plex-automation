"""Restore drill: the offsite state archive brings back a tier that serves media.

backup/tiering-state-r2.sh is run for real, with test stand-ins only for the things outside the
box: `docker` (the tiering container's python for the SQLite snapshot, and rclone) and an
rclone remote that is a folder. The state folder is the e2e stack's own, under the real runner
and, in the real-mount CI steps, the real tierfs mount.

The recovery point is the archive's age: a file demoted after the backup has no row and no
manifest after the restore, and its library link dangles. The drill shows that, shows that
`--verify-links` counts it without printing a title or a path, and shows that the kept old folder
brings the file back.

Layout difference from a deployment: the stack keeps the tierfs event log as `events.jsonl` in the
state folder, not as `events/events.jsonl`, so the script is told to archive it as a single file.
"""
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import textwrap

import pytest

import stack as S

MOVIES = [f"Movies/Drill {c} (200{i})/Drill.{c}.200{i}.1080p.WEB-GRP.mkv"
          for i, c in enumerate("ABCD", 1)]
SCRIPT = os.path.join(S.REPO, "backup", "tiering-state-r2.sh")
STATE_FILES = ("tiering.db", "tiering.db-wal", "tiering.db-shm", "tiering.db.lock",
               "manifests", "nzb", "events.jsonl")

# The docker stand-in. `inspect` answers from DRILL_RUNNING and DRILL_STATE, `exec` runs the
# container's python on the state folder, `run` is rclone over a folder.
DOCKER = textwrap.dedent('''\
    #!{py}
    import os, shutil, subprocess, sys
    a = sys.argv[1:]
    state, remote = os.environ["DRILL_STATE"], os.environ["DRILL_REMOTE"]
    host = lambda p: state + p[len("/state"):] if p.startswith("/state") else p
    if a[0] == "inspect":
        if "Running" in a[2]:
            print(os.environ.get("DRILL_RUNNING", "false"))
        elif "Mounts" in a[2]:
            print(state)
        sys.exit(0)
    if a[0] == "exec":
        sys.exit(subprocess.call([sys.executable, "-c", a[4]] + [host(x) for x in a[5:]]))
    if a[0] == "run":
        local, i = "", 1
        while a[i] != "rclone/rclone":
            if a[i] == "-v" and ":/data:" in a[i + 1]:
                local = a[i + 1].split(":/data:")[0]
            i += 2 if a[i] == "-v" else 1
        rest = a[i + 1:]
        rest = rest[2:] if rest[0] == "--config" else rest
        sub, name = rest[0], os.path.basename(rest[1]) if len(rest) > 1 else ""
        if sub == "listremotes":
            print("r2: s3\\nr2crypt: crypt")
        elif sub == "copyto" and rest[1].startswith("/data/"):
            shutil.copyfile(os.path.join(local, name), os.path.join(remote, os.path.basename(rest[2])))
        elif sub == "copyto":
            shutil.copyfile(os.path.join(remote, name), os.path.join(local, os.path.basename(rest[2])))
        elif sub == "lsf":
            print("\\n".join(sorted(os.listdir(remote))))
        elif sub == "deletefile":
            os.unlink(os.path.join(remote, name))
''')


class Offsite:
    """The script, run against the stack's state folder with stand-ins for docker and the remote."""

    def __init__(self, stack):
        self.stack = stack
        self.base = os.path.join(stack.root, "offsite")
        self.remote = os.path.join(self.base, "remote")
        self.local = os.path.join(self.base, "local")
        self.log_path = os.path.join(self.base, "script.log")
        os.makedirs(self.remote)
        os.makedirs(os.path.join(self.base, "rclone"))
        self.docker = os.path.join(self.base, "docker")
        with open(self.docker, "w") as fh:
            fh.write(DOCKER.format(py=sys.executable))
        os.chmod(self.docker, 0o755)

    def run(self, *args, container_running=False, state=None, stamp="20261201_0615",
            mount=None):
        env = dict(os.environ)
        env.update({
            "ROOT": "", "DOCKER": self.docker, "LOCAL": self.local, "LOG": self.log_path,
            "LOCK_FILE": os.path.join(self.base, "script.lock"),
            "RCLONE_CONFIG_DIR": os.path.join(self.base, "rclone"),
            "NOTIFY_CMD": os.path.join(self.base, "no-notify"),
            "DIRS": "nzb manifests", "FILES": "events.jsonl only-paths.txt newznab_state.json",
            "STAMP": stamp, "TIERFS_MOUNT": mount or self.stack.mount,
            "DRILL_STATE": state or self.stack.state, "DRILL_REMOTE": self.remote,
            "DRILL_RUNNING": "true" if container_running else "false",
        })
        r = subprocess.run(["bash", SCRIPT, *args], env=env, capture_output=True, text=True,
                           timeout=300)
        return r.returncode, r.stdout + r.stderr

    def log(self):
        try:
            with open(self.log_path) as fh:
                return fh.read()
        except OSError:
            return ""

    def archives(self):
        return sorted(os.listdir(self.remote))


def stop_tierfs(stack):
    if not stack.real:
        return  # the emulator follows the manifests
    stack.tierfs.terminate()
    try:
        stack.tierfs.wait(20)
    except subprocess.TimeoutExpired:
        stack.tierfs.kill()
        stack.tierfs.wait(10)
    subprocess.run(["fusermount3", "-u", "-z", stack.mount], capture_output=True)
    S.wait_until(lambda: not os.path.ismount(stack.mount), 20, what="tierfs to unmount")


def start_tierfs(stack):
    if stack.real:
        stack._start_tierfs()


def damage(stack):
    """Move the state folder's contents to a side folder, as the README says, and keep them."""
    side = stack.state + ".damaged"
    os.makedirs(side)
    for n in STATE_FILES:
        p = os.path.join(stack.state, n)
        if os.path.lexists(p):
            os.rename(p, os.path.join(side, n))
    return side


def db_ids(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return {r[0] for r in c.execute("SELECT id FROM files")}
    finally:
        c.close()


def library_tree(stack):
    out = {}
    for d in stack.disks:
        for dp, dn, fn in os.walk(d):
            for n in dn + fn:
                p = os.path.join(dp, n)
                out[p] = os.readlink(p) if os.path.islink(p) else os.lstat(p).st_size
    return out


def offload_three(stack):
    fs = [stack.add(f"m{i}", MOVIES[i]) for i in range(3)]
    stack.start()
    stack.wait_state(fs, "offloaded", timeout=120)
    return fs


def test_restored_state_serves_media_and_shows_the_recovery_point(stack):
    fs = offload_three(stack)
    ids = {r["id"] for r in stack.rows()}
    assert len(ids) == 3
    off = Offsite(stack)

    # 1. Back up while the runner is live.
    rc, out = off.run(container_running=True)
    assert rc == 0, out + off.log()
    assert len(off.archives()) == 1 and "offloaded rows: 3, manifests: 3" in off.log()

    # 2. A fourth file is demoted AFTER the backup. Then the box dies (SIGKILL: a -wal is left).
    stack.stop()
    late = stack.add("late", MOVIES[3])
    stack.start()
    stack.wait_state(late, "offloaded", timeout=120)
    late_row = stack.row(late)
    late_id = late_row["id"]
    late_target = os.readlink(late["disk"])
    first_nzb = os.path.basename(stack.row(fs[0])["nzb_path"])
    stack.stop(signal.SIGKILL)
    stop_tierfs(stack)

    # 3. The state folder is lost. Keep the damaged one. Plant what a careless clean-up leaves:
    #    the dead database's -wal and -shm, and a newer nzb and note than the archive holds.
    side = damage(stack)
    for n in ("tiering.db-wal", "tiering.db-shm"):
        src = os.path.join(side, n)
        with open(os.path.join(stack.state, n), "wb") as fh:
            fh.write(open(src, "rb").read() if os.path.exists(src) else b"junk")
    os.makedirs(stack.nzb)
    os.makedirs(stack.manifests)
    for rel, body in ((f"nzb/{first_nzb}", b"newer nzb"), ("nzb/newer-note.nzb", b"newest"),
                      ("manifests/newer-note.txt", b"newest")):
        with open(os.path.join(stack.state, rel), "wb") as fh:
            fh.write(body)

    # 4. Restore.
    rc, out = off.run("--restore", stack.state)
    assert rc == 0, out
    assert not os.path.exists(os.path.join(stack.state, "tiering.db-wal"))
    assert not os.path.exists(os.path.join(stack.state, "tiering.db-shm"))
    assert db_ids(os.path.join(stack.state, "tiering.db")) == ids, "the snapshot's rows must win"
    assert late_id not in db_ids(os.path.join(stack.state, "tiering.db"))
    with open(os.path.join(stack.state, "nzb", first_nzb), "rb") as fh:
        assert fh.read() == b"newer nzb", "a newer file on disk was overwritten"
    assert os.path.exists(os.path.join(stack.state, "nzb", "newer-note.nzb"))
    assert os.path.exists(os.path.join(stack.manifests, "newer-note.txt"))
    for i in ids:
        assert os.path.exists(os.path.join(stack.manifests, f"{i}.json"))
        assert os.path.exists(os.path.join(stack.manifests, f"{i}.chunks"))
    assert not os.path.exists(os.path.join(stack.manifests, f"{late_id}.json"))

    # 5. --verify-links: counts only, nothing deleted, the dangling link is named in a private list.
    before = library_tree(stack)
    medias = [os.path.join(d, "Media") for d in stack.disks]
    rc, out = off.run("--verify-links", stack.state, *medias)
    assert rc == 3, out
    text = out + off.log().split("=== verify-links")[-1]  # this run's lines, not the earlier restore's
    assert "library links into tierfs: 4; rows in the restored database: 3; links the database lacks: 1" in text
    assert "kept old state folder" in text and "Radarr/Sonarr" in text and "Nothing was deleted" in text
    for secret in ("Drill", "Movies", stack.root, late_id):
        assert secret not in text, f"the log names {secret!r}"
    listing = os.path.join(off.local, "dangling-links.txt")
    assert oct(os.stat(listing).st_mode & 0o777) == "0o600"
    with open(listing) as fh:
        rows = [ln.rstrip("\n").split("\t") for ln in fh if ln.strip()]
    assert rows == [[late["disk"], late_id]]
    assert library_tree(stack) == before, "--verify-links changed the library"

    # 6. Start the stack. The restore left runner.paused: the operator removes it once reconciled.
    # Every restored file serves through the mount; the late one dangles.
    assert os.path.exists(os.path.join(stack.state, "runner.paused"))
    os.remove(os.path.join(stack.state, "runner.paused"))
    start_tierfs(stack)
    stack.start()
    S.wait_until(lambda: all(stack.state_of(f) == "offloaded" for f in fs), 60,
                 what="the restored rows to be offloaded\n" + stack.log_tail())
    stack.assert_intact(fs)
    with pytest.raises(OSError):
        stack.read_through(late)
    assert os.readlink(late["disk"]) == late_target, "the dangling link must be left as it was"
    assert stack.row(late) is None

    # 7. A promote from the restored state brings a file back whole, with the right hash.
    stack.plex.play(fs[1]["rk"])
    stack.wait_state(fs[1], "whole", timeout=120)
    assert not os.path.islink(fs[1]["disk"])
    assert S.sha256_file(fs[1]["disk"]) == fs[1]["sha256"]
    stack.assert_intact([fs[0], fs[2]])

    # 8. The kept old folder brings the late file back: its files, then its row.
    stack.stop()
    stop_tierfs(stack)
    old = sqlite3.connect(os.path.join(side, "tiering.db"))
    old.row_factory = sqlite3.Row
    row = dict(old.execute("SELECT * FROM files WHERE id=?", (late_id,)).fetchone())
    old.close()
    for rel in (f"manifests/{late_id}.json", f"manifests/{late_id}.chunks",
                os.path.relpath(row["nzb_path"], stack.state),
                os.path.relpath(row["nzb_path2"], stack.state)):
        dst = os.path.join(stack.state, rel)
        if not os.path.exists(dst):
            shutil.copy2(os.path.join(side, rel), dst)
    db = sqlite3.connect(os.path.join(stack.state, "tiering.db"))
    db.executescript(f"ATTACH '{os.path.join(side, 'tiering.db')}' AS old; "
                     f"INSERT OR IGNORE INTO files SELECT * FROM old.files WHERE id = '{late_id}'; ")
    db.commit()
    db.close()
    start_tierfs(stack)
    stack.start()
    stack.wait_state(late, "offloaded", timeout=60)
    assert stack.read_through(late) == late["sha256"]
    stack.plex.play(late["rk"])
    stack.wait_state(late, "whole", timeout=120)
    assert S.sha256_file(late["disk"]) == late["sha256"]


def test_restore_refuses_while_the_stack_runs(stack):
    fs = offload_three(stack)
    off = Offsite(stack)
    rc, out = off.run(container_running=True)
    assert rc == 0, out + off.log()
    n_manifests = len(os.listdir(stack.manifests))
    ids = db_ids(stack.db_path)

    def untouched():
        assert len(os.listdir(stack.manifests)) == n_manifests
        assert db_ids(stack.db_path) == ids
        assert not [n for n in os.listdir(off.local) if n.startswith("restore-")]

    # the container (runner and tierfs live in it) is up
    rc, out = off.run("--restore", stack.state, container_running=True)
    assert rc == 1 and "container tiering is running" in out, out
    untouched()
    # the runner runs on its own, outside the container: it holds the lock beside the database
    assert stack.runner.poll() is None
    # (on a real mount tierfs is up too and is refused first: point the check at another mount
    # so this step isolates the runner's lock)
    rc, out = off.run("--restore", stack.state, mount=os.path.join(stack.root, "no-such-mount"))
    assert rc == 1 and "runner still holds" in out and "Nothing was restored" in out, out
    untouched()
    # the runner is stopped but tierfs is still mounted
    stack.stop()
    fresh = os.path.join(stack.root, "fresh-state")
    rc, out = off.run("--restore", fresh)
    if stack.real:
        assert rc == 1 and "tierfs is still mounted" in out, out
        assert not os.path.exists(os.path.join(fresh, "tiering.db"))
        stop_tierfs(stack)
        # nothing runs now: the restore goes through
        rc, out = off.run("--restore", fresh)
    assert rc == 0, out  # (the emulator has no mount, so the first try is already that one)
    assert db_ids(os.path.join(fresh, "tiering.db")) == ids
    untouched()
