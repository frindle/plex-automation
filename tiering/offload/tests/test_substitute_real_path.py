"""The live substitute through the code a user's play really hits, with nothing stubbed between
the steps: `--mark-failed` and `--switch-live` by hand (runner.main -> Runner._switch ->
switch_live.auto_switch -> substitute.substitute_release), the hash build the runner resumes,
and then a real ops.promote of the substituted row. Real sqlite, a real stub, manifest, chunk
list and library link in a temp dir. The bytes are made here at run time: there is no media
file and no recorded answer. Only the two far ends are stand-ins, because CI has no Usenet and
no Plex: the reader that serves the release's bytes, and Plex's HTTP answers."""
import hashlib
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_substitute as TS  # noqa: E402

OLD = "aaaaaaaaaaaaaaaa"
MIB = TS.MIB


@pytest.fixture(autouse=True)
def _forget_lazy_imports():
    import offload
    had = {k for k in sys.modules if k.startswith("offload.")}
    attrs = set(vars(offload))
    yield
    for k in [k for k in sys.modules if k.startswith("offload.") and k not in had]:
        sys.modules.pop(k, None)
    for name in set(vars(offload)) - attrs:
        delattr(offload, name)


def promote(w, id, reader=None):
    from offload import ops
    return ops.promote(w.db, id, reader or w.reader, apply=True,
                       manifest_dir=str(w.tmp / "man"))


def lib_bytes(w):
    with open(w.lib, "rb") as f:
        return f.read()


# ---- a: a substituted row gets its integrity record and is promoted like any row

def test_substituted_row_gets_a_sha256_and_promotes_like_any_row(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    row = TS.new_row(w)
    assert not row.get("sha256") and TS.man(w, row["id"])["pending"] is True
    w.bg[0]()
    row = TS.new_row(w)
    assert row["sha256"] == hashlib.sha256(TS.DATA).hexdigest()
    assert "pending" not in TS.man(w, row["id"])
    r = promote(w, row["id"])
    assert r.ok and r.state == "whole", r.reason
    assert not os.path.islink(w.lib) and lib_bytes(w) == TS.DATA
    assert w.st.get(w.db, row["id"])["state"] == "whole"
    kinds = [e["kind"] for e in w.st.events(w.db, row["id"])]
    assert "substitute_hashed" in kinds and "promote_start" in kinds


def test_a_play_before_the_hash_build_promotes_the_substituted_row_too(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    row = TS.new_row(w)
    r = promote(w, row["id"])
    assert r.ok and r.state == "whole", r.reason
    assert not os.path.islink(w.lib) and lib_bytes(w) == TS.DATA
    assert w.st.get(w.db, row["id"])["sha256"] == hashlib.sha256(TS.DATA).hexdigest()
    w.bg[0]()  # the build comes too late: it leaves the row alone
    assert w.st.get(w.db, row["id"])["state"] == "whole" and lib_bytes(w) == TS.DATA


def test_promote_of_a_substituted_row_refuses_bytes_that_were_not_hashed(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    w.bg[0]()
    row = TS.new_row(w)
    bad = bytearray(TS.DATA)
    bad[row["head_len"] + 5 * MIB + 17] ^= 0xFF  # the remote serves something else later
    r = promote(w, row["id"], TS.Reader({TS.NEW_REMOTE: bytes(bad)}))
    assert not r.ok and r.reason == "chunk mismatch"
    assert os.path.islink(w.lib)  # nothing was swapped over the library name


def test_hash_build_refuses_a_stub_whose_head_changed(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    row = TS.new_row(w)
    with open(row["stub_path"], "r+b") as f:
        f.seek(4096)
        f.write(b"\xff\xfe\xfd")
    w.bg[0]()
    row = TS.new_row(w)
    assert not row.get("sha256") and TS.man(w, row["id"])["pending"] is True
    ev = [e for e in w.st.events(w.db, row["id"]) if e["kind"] == "substitute_hash_failed"]
    assert ev and "head" in ev[0]["detail"]["reason"]


def test_hash_build_runs_once_across_processes(tmp_path, monkeypatch):
    from offload import ops
    w = TS.world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    with ops._id_lock(w.db, f"{nid}.hash") as held:  # another process is building it
        assert held
        assert w.sub.hash_build(w.db, nid, w.deps) is None
    assert TS.man(w, nid)["pending"] is True
    assert w.sub.hash_build(w.db, nid, w.deps) is True


# ---- b: `--switch-live` by hand is the automatic switch's path

def hand(tmp_path, monkeypatch, w, apply=True):
    """The by-hand command's settings and deps on the world `w`: the runner's own Deps, the
    real substitute as its switch target, and the hash build left to the runner."""
    import test_auto_switch as A
    from offload import ops, runner
    from offload import switch_live as sl
    monkeypatch.setattr(A, "NEW_SIZE", TS.SIZE)
    monkeypatch.setattr(sl, "SCAN_POLL_S", 0.0)
    (tmp_path / "ev").mkdir(exist_ok=True)
    env = {"TIERING_DB": str(tmp_path / "t.db"), "TIERING_ALERTS": str(tmp_path / "alerts.jsonl"),
           "TIERFS_STUB_ROOTS": str(tmp_path / "stubs"), "TIERFS_MOUNT": str(tmp_path / "stubs"),
           "TIERFS_MANIFESTS": str(tmp_path / "man"),
           "TIERFS_EVENTS": str(tmp_path / "ev" / "events.jsonl"),
           "TIERING_GATE_PATH_MAP": f"{tmp_path / 'lib'}=/data"}
    if apply:
        env["TIERING_APPLY"] = "1"
    w.deps.spawn = w.sub.no_spawn  # as wiring.substitute_deps(short_lived=True) sets it
    h = TS.W()
    h.promoted = []

    def do_promote(db, row, apply):
        h.promoted.append(row["id"])
        return ops.promote(db, row["id"], w.reader, apply=apply, manifest_dir=env["TIERFS_MANIFESTS"])

    h.deps = runner.Deps(w.st, do_promote, None, None, None,
                         substitute=w.sub.make_restore(w.deps),
                         hash_resume=lambda db, id: w.sub.hash_build(db, id, w.deps))
    h.env, h.runner, h.fp, h.clock = env, runner, A.FakePlex(w.lib), A.Clock()
    h.kw = dict(plex=h.fp.plex, mapper=A.ok_map, sleep=h.clock.sleep, clock=h.clock.now,
                scan_timeout=20, confirm_timeout=6)
    return h


def alerts(h):
    try:
        with open(h.env["TIERING_ALERTS"]) as f:
            return [json.loads(x) for x in f if x.strip()]
    except OSError:
        return []


def test_by_hand_switch_is_the_substitute_path_and_the_row_is_normal_afterwards(
        tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch, planned=None)  # no planned alternative: a live search
    h = hand(tmp_path, monkeypatch, w)
    # the release is made unobtainable the way the owner does it: no row is edited here
    assert h.runner.main(["--mark-failed", OLD], env=h.env, deps=h.deps) == 0
    assert w.st.get(w.db, OLD)["state"] == "failed"
    assert h.runner.switch_main(["--switch-live", OLD], h.env, h.deps, **h.kw) == 0
    assert len(h.fp.sent("/player/playback/playMedia")) == 1
    assert len(w.scored) == 1  # the indexers were asked: the search path, not a full restore
    row = TS.new_row(w)
    assert row["id"] != OLD and row["state"] == "offloaded"
    assert os.path.basename(os.readlink(w.lib)) == f"{row['id']}.mkv"  # same name, no local copy
    assert os.stat(row["stub_path"]).st_blocks * 512 < TS.SIZE
    # the owner is told, and the event holds how long the swap took
    a = [x for x in alerts(h) if x["kind"] == "auto_switch"]
    assert len(a) == 1 and a[0]["id"] == OLD and a[0]["why"] == "by hand" and "took_s" in a[0]
    ev = [e["detail"] for e in w.st.events(w.db, OLD) if e["kind"] == "auto_switch"]
    assert ev[-1]["outcome"] == "switched" and ev[-1]["confirmed"] == 1 and "took_s" in ev[-1]
    assert [e for e in w.st.events(w.db, OLD) if e["kind"] == "substitute_pick"]
    # the by-hand process left the hash build to the runner: its promote waits, with no failure
    assert TS.man(w, row["id"])["pending"] is True and not w.bg
    cfg = h.runner.Config.from_env(h.env)
    run = h.runner.Runner(cfg, h.deps)
    run._promote_one(run.db(), row["id"], row)
    assert h.promoted == [] and run.fails == {} and not alerts(h)[1:]
    run._resume_hashes()
    run.join()
    assert "pending" not in TS.man(w, row["id"])
    row = TS.new_row(w)
    assert row["sha256"] == hashlib.sha256(TS.DATA).hexdigest()
    run._promote_one(run.db(), row["id"], row)
    assert h.promoted == [row["id"]] and run.fails == {}
    assert w.st.get(w.db, row["id"])["state"] == "whole"
    assert not os.path.islink(w.lib) and lib_bytes(w) == TS.DATA


def test_a_substitute_that_is_no_longer_the_rows_file_is_not_fetched_for_its_hash(
        tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    h = hand(tmp_path, monkeypatch, w)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok  # hash build left to the runner
    nid = TS.new_row(w)["id"]
    assert h.runner.main(["--mark-failed", nid], env=h.env, deps=h.deps) == 0
    n = len(w.reader.reads)
    assert w.sub.hash_build(w.db, nid, w.deps) is None
    run = h.runner.Runner(h.runner.Config.from_env(h.env), h.deps)
    run._resume_hashes()
    run.join()
    assert len(w.reader.reads) == n and not run.hash_resumed  # nothing was read for it
    assert TS.man(w, nid)["pending"] is True
    assert h.runner.main(["--mark-failed", nid, "--undo"], env=h.env, deps=h.deps) == 0
    run._resume_hashes()  # the row's file again: built at the next pass
    run.join()
    assert "pending" not in TS.man(w, nid) and TS.new_row(w)["sha256"]


def test_by_hand_switch_with_no_candidate_tells_the_owner_and_leaves_the_row(
        tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch, planned_stat="missing", found=None)
    h = hand(tmp_path, monkeypatch, w)
    assert h.runner.main(["--mark-failed", OLD], env=h.env, deps=h.deps) == 0
    before = w.st.get(w.db, OLD)
    assert h.runner.switch_main(["--switch-live", OLD], h.env, h.deps, **h.kw) == 1
    assert not h.fp.sent("/player/playback/playMedia") and not w.importer.calls
    after = w.st.get(w.db, OLD)
    assert {k: after[k] for k in after if k != "updated_ts"} == \
        {k: before[k] for k in before if k != "updated_ts"}
    assert os.path.basename(os.readlink(w.lib)) == f"{OLD}.mkv"
    assert os.listdir(str(tmp_path / "man")) == []
    a = [x for x in alerts(h) if x["kind"] == "auto_switch_no_restore_path"]
    assert len(a) == 1 and a[0]["id"] == OLD and "no usable release" in a[0]["reason"]
    ev = [e["detail"] for e in w.st.events(w.db, OLD) if e["kind"] == "substitute_failed"]
    assert ev and ev[-1]["why"] == {"articles gone": 1}  # the planned one, and why it was dropped
    # the row is back as it was with the owner's own undo
    assert h.runner.main(["--mark-failed", OLD, "--undo"], env=h.env, deps=h.deps) == 0
    assert w.st.get(w.db, OLD)["state"] == "offloaded"


def test_by_hand_dry_run_changes_nothing(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    h = hand(tmp_path, monkeypatch, w, apply=False)
    assert h.runner.switch_main(["--switch-live", OLD], h.env, h.deps, **h.kw) == 0
    assert not h.fp.sent("/player/playback/playMedia") and not w.importer.calls
    assert w.st.get(w.db, OLD)["state"] == "offloaded" and not alerts(h)
    ev = [e["detail"] for e in w.st.events(w.db, OLD) if e["kind"] == "auto_switch"]
    assert ev[-1]["outcome"] == "dry_run"
