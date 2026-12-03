"""A real runner process for test_runner_stop.py: runner.main() with the real state module and the real
ops.promote / ops.demote, a fake Plex and a fake remote. Prints READY, then runs until SIGTERM.

usage: stop_child.py ROOT MODE      MODE: promote_slow | promote_fast | demote
Markers (empty files in ROOT/mark): step-N after the demote's step N is recorded."""
import hashlib
import os
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, REPO)

from tiering.offload import ops, plex_watch, runner  # noqa: E402
from tiering.offload import state as st  # noqa: E402

root, mode = sys.argv[1], sys.argv[2]
ID = "0123456789abcdef"
LIB = os.path.join(root, "lib", "Movie (2020).mkv")
HOLD = float(os.environ.get("STOP_CHILD_HOLD_S", "4"))


class SlowReader:
    """The remote: the file's bytes, chunk reads that take DELAY seconds."""

    def __init__(self, data, delay):
        self.data, self.delay = data, delay

    def read_range(self, remote_path, offset, length):
        time.sleep(self.delay)
        return self.data[offset:offset + length]


def mark(name):
    open(os.path.join(root, "mark", name), "w").close()


ops._fs_type = lambda p: "xfs"  # the temp dir counts as a real disk file system (as in conftest)
os.environ.setdefault("TIERING_PROC_CANARY", "canary-proc")
os.environ["TIERING_PROMOTE_RETRY_S"] = "0"
os.environ["TIERING_APPLY"] = "1"

mount, manifests = os.path.join(root, "mount"), os.path.join(root, "manifests")
reader = SlowReader(open(os.path.join(root, "remote.bin"), "rb").read(),
                    {"promote_slow": 2.0}.get(mode, 0.0))


def fake_tierfs():
    m = os.path.join(manifests, f"{ID}.json")
    entry = os.path.join(mount, f"{ID}.mkv")
    if os.path.exists(m) and not os.path.lexists(entry):
        os.symlink(os.path.join(root, "stubs", f"{ID}.mkv"), entry)


def promote(db, row, apply, want=None, urgent=None, pause=None, stop=None):
    return ops.promote(db, row["id"], reader, apply=apply, manifest_dir=manifests, want=want,
                       urgent=urgent, pause=pause, stop=stop)


def demote(db, row, apply, head_frac=None, stop=None):
    def after(step):
        fake_tierfs()
        mark(f"step-{step}")
        if step in (3, 4):  # the window in which the test sends SIGTERM
            time.sleep(HOLD)
    return ops.demote(db, row, manifest_dir=manifests, tierfs_mount=mount, apply=apply,
                      stub_root=os.path.join(root, "stubs"), open_check=lambda p: [], open_poll=0.01,
                      mount_wait=2.0, after_step=after, stop=stop)


env = {
    "TIERING_DB": os.path.join(root, "state.db"), "TIERING_APPLY": "1",
    "TIERING_GATE_PATH_MAP": f"{root}/lib=/data", "TIERFS_STUB_ROOTS": os.path.join(root, "stubs"),
    "TIERFS_MOUNT": mount, "TIERFS_MANIFESTS": manifests,
    "TIERFS_EVENTS": os.path.join(root, "events.jsonl"), "TIERING_HTTP": "127.0.0.1:0",
    "TIERING_PASS_SECONDS": "0.3", "TIERING_DEMOTE_WINDOW": "00:00-24:00",
    "TIERING_ALERTS": os.path.join(root, "alerts.jsonl"), "TIERING_ONLY_PATHS": "all",
}
cfg = runner.Config.from_env(env)

dur = {LIB: 2 * 3600 * 1000}
plex_watch.library_items = lambda: [{"ratingKey": "1", "type": "movie", "addedAt": 0, "section": "Movies",
                                     "files": [LIB], "durations": dur}]
plex_watch.play_history = lambda since: []
plex_watch.sessions = lambda: []
plex_watch.on_deck = lambda: []
plex_watch.in_progress = lambda: []

Q = type("Q", (), {"ok": False, "reasons": ["no_exact_nzb"], "fields": {}, "steps": {}, "read_bytes": 0})
deps = runner.Deps(st, promote, demote, lambda row: Q(), lambda p: "free")
print("READY", flush=True)
sys.exit(runner.main([], env, deps))
