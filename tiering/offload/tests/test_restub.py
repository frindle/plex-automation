"""Restub: rebuild a lost stub (and L) from the remote's head and tail only."""

import json
import os

import pytest

from tiering.offload import livestitch, ops, restub, usenet_read
from tiering.offload import state as st
from tiering.offload.tests.test_ops import ID, FakeReader, assert_offloaded, tree
from tiering.offload.tests.test_ops import env as env  # noqa: F401 (fixture)


class Kill(BaseException):
    """A crash: not caught by anything that catches Exception."""


class Gone(FakeReader):
    """The articles of the tail are gone: the remote answers zeros."""

    def __init__(self, data, tail_from):
        super().__init__(data)
        self.tail_from = tail_from

    def read_range(self, remote_path, offset, length):
        b = super().read_range(remote_path, offset, length)
        return bytes(len(b)) if offset >= self.tail_from else b


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setenv("TIERING_RESTUB_RETRY_S", "0")
    monkeypatch.setattr(ops, "_sleep", lambda s: None)


def offloaded(env):  # noqa: F811
    assert env.offload().ok
    assert_offloaded(env)
    return st.get(env.db, ID)


def run(env, reader=None, **kw):  # noqa: F811
    kw.setdefault("apply", True)
    kw.setdefault("alerts", str(env.root / "alerts.jsonl"))
    kw.setdefault("stub_roots", [str(env.root / "stubs")])
    return restub.restub(
        env.db, reader or FakeReader(env.data), manifest_dir=str(env.root / "manifests"),
        tierfs_mount=str(env.root / "mount"),
        path_map="", **kw)


def alerts(env):  # noqa: F811
    p = env.root / "alerts.jsonl"
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


def only_edges(reader, row):
    """Every read the reader saw is inside the head or the tail, never the middle."""
    hl, tl, size = row["head_len"], row["tail_len"], row["size"]
    calls = [c for c in reader.calls if c != (0, 1)]  # (0, 1) is the one-byte liveness probe
    for off, n in calls:
        assert off + n <= hl or off >= size - tl, (off, n)
    assert sum(n for _o, n in calls) == hl + tl


def test_missing_stub_rebuilt_from_head_and_tail_only(env):  # noqa: F811
    row = offloaded(env)
    os.unlink(env.stub)
    rd = FakeReader(env.data)
    s = run(env, rd)
    assert s["rebuilt"] == [ID] and not s["failed"] and not s["error"]
    assert_offloaded(env)
    only_edges(rd, row)
    assert st.get(env.db, ID)["state"] == "offloaded"
    assert not os.path.lexists(env.stub + restub.TMP_SUFFIX)


def test_corrupted_head_rebuilt(env):  # noqa: F811
    offloaded(env)
    with open(env.stub, "r+b") as f:
        f.seek(100)
        f.write(b"\x00" * 16)
    s = run(env)
    assert s["rebuilt"] == [ID]
    assert_offloaded(env)


def test_corrupted_tail_rebuilt(env):  # noqa: F811
    offloaded(env)
    with open(env.stub, "r+b") as f:
        f.seek(len(env.data) - 10)
        f.write(b"\x00" * 4)
    assert run(env)["rebuilt"] == [ID]
    assert_offloaded(env)


def _stitch_record(env, undo=()):  # noqa: F811
    d = livestitch.work_dir(env.stub, ID)
    os.makedirs(d)
    with open(os.path.join(d, livestitch.STATE), "w") as f:
        json.dump({"jobs": [{"state": "applied", "seq": 1, "A": 1000, "B": 2000,
                             "interior": [1], "undo": [list(u) for u in undo]}]}, f)
    return d


def test_rebuilt_stub_drops_its_live_stitch_record(env):  # noqa: F811
    offloaded(env)
    d = _stitch_record(env)
    with open(env.stub, "r+b") as f:
        f.seek(100)
        f.write(b"\x00" * 16)
    assert run(env)["rebuilt"] == [ID]
    assert not os.path.exists(d), "the record must go with the fill file it described"
    assert livestitch.applied(env.stub, ID) == []


def test_stitched_stub_with_patched_ends_is_not_taken_for_damaged(env):  # noqa: F811
    offloaded(env)
    with open(env.stub, "r+b") as f:  # a live stitch's cue patch in the head
        f.seek(100)
        f.write(bytes([env.data[100] ^ 0xFF]))
    d = _stitch_record(env, undo=[(100, env.data[100])])
    rd = FakeReader(env.data)
    s = run(env, rd)
    assert s["ok"] == [ID] and not s["rebuilt"] and rd.calls == []
    assert os.path.exists(d)


def test_a_stitch_record_that_cannot_be_read_now_is_no_reason_to_replace_the_stub(env, monkeypatch):  # noqa: F811
    offloaded(env)
    d = _stitch_record(env)
    path = os.path.join(d, livestitch.STATE)

    def flaky(p, *a, **kw):
        if p == path:
            raise OSError(5, "Input/output error")
        return open(p, *a, **kw)
    monkeypatch.setattr(livestitch, "open", flaky, raising=False)
    rd = FakeReader(env.data)
    s = run(env, rd)
    assert "OSError" in s["refused"][ID] and not s["rebuilt"] and rd.calls == []
    assert os.path.exists(path)


def test_missing_stub_and_l_both_restored(env):  # noqa: F811
    offloaded(env)
    os.unlink(env.stub)
    os.unlink(env.lib)
    s = run(env)
    assert s["rebuilt"] == [ID]
    assert_offloaded(env)
    assert os.readlink(env.lib) == env.entry


def test_missing_l_only_needs_no_remote(env):  # noqa: F811
    offloaded(env)
    os.unlink(env.lib)
    rd = FakeReader(env.data, fail_times=99)  # would fail if asked
    s = run(env, rd)
    assert s["rebuilt"] == [ID] and rd.calls == []
    assert os.readlink(env.lib) == env.entry


def test_healthy_is_noop_and_idempotent(env):  # noqa: F811
    offloaded(env)
    before = tree(env.root)
    rd = FakeReader(env.data)
    s = run(env, rd)
    assert s["ok"] == [ID] and not s["rebuilt"] and rd.calls == []
    assert tree(env.root) == before
    os.unlink(env.stub)
    run(env)
    s = run(env, rd)  # second run after a repair does nothing
    assert s["ok"] == [ID] and not s["rebuilt"]


def test_the_raw_disk_rule_of_a_caller_is_expanded(env, monkeypatch):  # noqa: F811
    offloaded(env)
    monkeypatch.setattr(restub.paths, "expand_disks", lambda rule, need_tail=True: [str(env.root / "stubs")])
    s = run(env, stub_roots=["/mnt/disk*/.stubs"])
    assert len(s["ok"]) == 1 and not s["refused"]


def test_missing_manifest_reported_not_rebuilt(env):  # noqa: F811
    offloaded(env)
    os.unlink(env.stub)
    os.unlink(env.manifest)
    rd = FakeReader(env.data)
    s = run(env, rd)
    assert ID in s["no_manifest"] and not s["rebuilt"] and rd.calls == []
    assert not os.path.lexists(env.stub)


def test_missing_chunk_list_reported(env):  # noqa: F811
    offloaded(env)
    os.unlink(env.stub)
    os.unlink(env.chunks)
    assert ID in run(env)["no_manifest"]
    assert not os.path.lexists(env.stub)


def test_damaged_chunk_list_reported(env):  # noqa: F811
    offloaded(env)
    os.unlink(env.stub)
    with open(env.chunks, "r+b") as f:
        b = f.read(1)[0]
        f.seek(0)
        f.write(bytes([b ^ 0xFF]))
    assert ID in run(env)["no_manifest"]


def test_article_gone_fails_row_with_alert_and_leaves_nothing(env):  # noqa: F811
    row = offloaded(env)
    os.unlink(env.stub)
    os.unlink(env.lib)
    s = run(env, Gone(env.data, row["size"] - row["tail_len"]))
    assert ID in s["failed"] and not s["rebuilt"]
    r = st.get(env.db, ID)
    assert r["state"] == "failed" and "cannot be read" in r["restore_note"]
    assert [a["kind"] for a in alerts(env)] == ["restub_unreadable"]
    assert not os.path.lexists(env.stub) and not os.path.lexists(env.stub + restub.TMP_SUFFIX)
    assert not os.path.lexists(env.lib)  # nothing half-written at L


def test_failed_row_not_retried(env):  # noqa: F811
    row = offloaded(env)
    os.unlink(env.stub)
    run(env, Gone(env.data, row["size"] - row["tail_len"]))
    rd = FakeReader(env.data)
    s = run(env, rd)
    assert not s["rebuilt"] and rd.calls == []


def test_altmount_down_refuses_and_writes_nothing(env):  # noqa: F811
    offloaded(env)
    os.unlink(env.stub)
    before = tree(env.root)
    s = run(env, FakeReader(env.data, fail_times=99))
    assert "down" in s["error"] and not s["rebuilt"]
    assert tree(env.root) == before
    assert st.get(env.db, ID)["state"] == "offloaded"


def test_remote_dies_midway_is_resumable_not_failed(env):  # noqa: F811
    offloaded(env)
    os.unlink(env.stub)

    class Dies(FakeReader):
        def read_range(self, remote_path, offset, length):
            if offset == 0 and length > 1:
                raise ConnectionError("gone mid-run")
            return super().read_range(remote_path, offset, length)

    s = run(env, Dies(env.data))
    assert "went away" in s["error"]
    assert st.get(env.db, ID)["state"] == "offloaded"
    assert not os.path.lexists(env.stub) and not os.path.lexists(env.stub + restub.TMP_SUFFIX)
    assert run(env)["rebuilt"] == [ID]
    assert_offloaded(env)


def test_a_server_error_on_the_reads_never_fails_the_row(env):  # noqa: F811
    # a 5xx says nothing of the release: the row stays offloaded and a rerun rebuilds it
    from tiering.offload import altmount
    offloaded(env)
    os.unlink(env.stub)

    class Sick(FakeReader):
        def read_range(self, remote_path, offset, length):
            if length > 1:
                raise altmount.AltMountError("webdav status 503")
            return super().read_range(remote_path, offset, length)

    s = run(env, Sick(env.data))
    assert ID in s["refused"] and not s["failed"] and not s["error"] and not s["rebuilt"]
    assert st.get(env.db, ID)["state"] == "offloaded" and alerts(env) == []
    assert not os.path.lexists(env.stub) and not os.path.lexists(env.stub + restub.TMP_SUFFIX)
    assert run(env)["rebuilt"] == [ID]
    assert_offloaded(env)


def test_a_stub_that_is_fine_under_the_lock_is_not_rebuilt(env, monkeypatch):  # noqa: F811
    # the look before the lock can be stale: a live rebuild patched the stub while it was hashed
    offloaded(env)
    ino = os.stat(env.stub).st_ino
    real, looks = restub._stub_problem, []

    def problem(stub, man):
        looks.append(stub)
        return "head does not match" if len(looks) == 1 else real(stub, man)
    monkeypatch.setattr(restub, "_stub_problem", problem)
    rd = FakeReader(env.data)
    s = run(env, rd)
    assert s["ok"] == [ID] and not s["rebuilt"] and not s["refused"]
    assert os.stat(env.stub).st_ino == ino and [c for c in rd.calls if c != (0, 1)] == []
    assert_offloaded(env)


def test_dry_run_writes_nothing(env):  # noqa: F811
    offloaded(env)
    os.unlink(env.stub)
    os.unlink(env.lib)
    before = tree(env.root)
    rd = FakeReader(env.data)
    s = run(env, rd, apply=False)
    assert s["would_rebuild"] == [ID] and not s["rebuilt"] and s["dry_run"]
    assert rd.calls == [] and tree(env.root) == before
    assert not alerts(env)


def test_apply_needs_env_switch(env, monkeypatch):  # noqa: F811
    offloaded(env)
    os.unlink(env.stub)
    monkeypatch.delenv("TIERING_APPLY")
    assert "TIERING_APPLY" in run(env)["error"]
    assert not os.path.lexists(env.stub)


def test_cap_defers_the_rest(env):  # noqa: F811
    offloaded(env)
    os.unlink(env.stub)
    s = run(env, cap=0)
    assert s["deferred"] == [ID] and not s["rebuilt"]
    assert not os.path.lexists(env.stub)


def test_resume_after_crash_with_stale_temp(env):  # noqa: F811
    offloaded(env)
    os.unlink(env.stub)
    with open(env.stub + restub.TMP_SUFFIX, "wb") as f:  # a killed run left this
        f.write(b"junk")
    assert run(env)["rebuilt"] == [ID]
    assert_offloaded(env)
    assert not os.path.lexists(env.stub + restub.TMP_SUFFIX)


def test_crash_between_stub_and_l_resumes(env, monkeypatch):  # noqa: F811
    offloaded(env)
    os.unlink(env.stub)
    os.unlink(env.lib)

    def boom(plan):
        raise Kill

    monkeypatch.setattr(restub, "_restore_l", boom)
    with pytest.raises(Kill):
        run(env)
    monkeypatch.undo()
    assert os.path.isfile(env.stub) and not os.path.lexists(env.lib)
    monkeypatch.setenv("TIERING_APPLY", "1")
    rd = FakeReader(env.data, fail_times=99)  # the stub is good: no remote needed
    s = run(env, rd)
    assert s["rebuilt"] == [ID] and rd.calls == []
    assert_offloaded(env)


def test_crash_while_fetching_leaves_no_temp(env):  # noqa: F811
    offloaded(env)
    os.unlink(env.stub)

    class Dies(FakeReader):
        def read_range(self, remote_path, offset, length):
            if offset == 0 and length > 1:
                raise Kill
            return super().read_range(remote_path, offset, length)

    with pytest.raises(Kill):
        run(env, Dies(env.data))
    assert not os.path.lexists(env.stub) and not os.path.lexists(env.stub + restub.TMP_SUFFIX)
    assert run(env)["rebuilt"] == [ID]


def test_stub_root_not_present_refused(env):  # noqa: F811
    offloaded(env)
    os.unlink(env.stub)
    os.rmdir(env.root / "stubs")
    s = run(env)
    assert ID in s["refused"] and "stub root" in s["refused"][ID]
    assert not (env.root / "stubs").exists()  # never created


def test_regular_file_at_l_is_not_touched(env):  # noqa: F811
    offloaded(env)
    os.unlink(env.stub)
    os.unlink(env.lib)
    with open(env.lib, "wb") as f:
        f.write(b"a new import")
    s = run(env)
    assert ID in s["refused"] and not s["rebuilt"]
    assert open(env.lib, "rb").read() == b"a new import"
    assert not os.path.lexists(env.stub)


def test_twin_copy_used_when_first_is_gone(env):  # noqa: F811
    offloaded(env)
    st.upsert(env.db, {"id": ID, "twin_remote_path": "/r2/Movie.mkv"})
    os.unlink(env.stub)

    class Two(FakeReader):
        def read_range(self, remote_path, offset, length):
            b = super().read_range(remote_path, offset, length)
            return bytes(len(b)) if remote_path == "/r/Movie.mkv" else b

    assert run(env, Two(env.data))["rebuilt"] == [ID]
    assert_offloaded(env)


def test_cli_dry_run_and_runner_subcommand(env, monkeypatch, capsys):  # noqa: F811
    from tiering.offload import runner
    offloaded(env)
    os.unlink(env.stub)
    for k, v in {"TIERING_DB": str(env.root / "state.db"),
                 "TIERFS_MANIFESTS": str(env.root / "manifests"),
                 "TIERFS_MOUNT": str(env.root / "mount"),
                 "TIERFS_STUB_ROOTS": str(env.root / "stubs")}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("tiering.offload.altmount.WebDavReader", lambda: FakeReader(env.data))
    assert restub.main(["restub"]) == 0
    out = capsys.readouterr().out
    assert "would_rebuild: 1" in out and not os.path.lexists(env.stub)
    assert runner.main(["restub", "--apply"]) == 0
    assert os.path.isfile(env.stub)


def test_a_rebuilt_stub_does_not_keep_a_stale_fill_file(env):  # noqa: F811
    offloaded(env)
    fill = ops.fill_path(str(env.root / "manifests"), ID)
    with open(fill, "w") as f:
        f.write("%d\n" % st.get(env.db, ID)["head_len"])  # claims a middle chunk
    os.unlink(env.stub)
    assert run(env)["rebuilt"] == [ID]
    assert not os.path.lexists(fill)


def test_a_short_write_leaves_no_gap_in_the_rebuilt_stub(env, monkeypatch):  # noqa: F811
    """A disk that fills answers a write with fewer bytes than asked. The hash is taken of the
    bytes read, so it cannot tell: the rest must still be written."""
    row = offloaded(env)
    os.unlink(env.stub)
    real = os.pwrite
    monkeypatch.setattr(os, "pwrite", lambda fd, b, off: real(fd, bytes(b[:max(1, len(b) // 2)]), off))
    assert run(env)["rebuilt"] == [ID]
    monkeypatch.undo()
    hl, tl = row["head_len"], row["tail_len"]
    with open(env.stub, "rb") as f:
        assert f.read(hl) == env.data[:hl]
        f.seek(len(env.data) - tl)
        assert f.read() == env.data[-tl:]


@pytest.mark.parametrize("err, kind", [
    (usenet_read.ProviderDown("x"), restub._Down), (usenet_read.NoConnection("x"), restub._Down),
    (usenet_read.Permanent("x"), restub._Unreadable)])
def test_an_outage_seen_by_the_direct_reader_is_down_not_unreadable(err, kind):
    class R:
        def read_range(self, remote_path, offset, length):
            raise err

    with pytest.raises(kind):
        restub._piece(R(), "r", 0, 1)


def test_a_torrent_only_row_is_refused_with_its_reason_and_nothing_is_read(env):  # noqa: F811
    offloaded(env)
    assert st.update_if(env.db, ID, "offloaded", remote_path="/torrent/abc")
    os.unlink(env.stub)
    rd = FakeReader(env.data)
    s = run(env, rd)
    assert not s["rebuilt"] and rd.calls == []
    assert "torrent" in json.dumps(s)


@pytest.mark.parametrize("lost", ["nothing", "lib"])
def test_a_torrent_only_row_with_an_intact_stub_is_not_refused_and_gets_its_link_back(env, lost):  # noqa: F811
    offloaded(env)
    assert st.update_if(env.db, ID, "offloaded", remote_path="/torrent/abc")
    if lost == "lib":
        os.unlink(env.lib)
    rd = FakeReader(env.data)
    s = run(env, rd)
    assert not s["refused"] and rd.calls == []
    assert s["rebuilt"] == ([ID] if lost == "lib" else [])
    assert os.readlink(env.lib) == env.entry
