"""The bulk restore drill (offload/bulk_restore.py): restore with a hash check, budgets, locks,
resume after a crash, reports without titles or paths, and the verify-only mode."""
import hashlib
import json
import os

import pytest

from tiering.offload import bulk_restore as br
from tiering.offload import ops
from tiering.offload import state as st
from tiering.offload.ops import Result
from tiering.offload.tests.test_ops import ID, MIB, MTIME_NS, Env, FakeReader, _punch_supported

TITLE = "Secret Title Of A Film"


def sha(b):
    return hashlib.sha256(b).hexdigest()


class Lib:
    """Rows in a real state DB, with a real file per row that a fake promote 'fills'."""

    def __init__(self, tmp, n=3, size=4 * MIB):
        self.tmp = tmp
        self.db = st.open_db(tmp / "state.db")
        self.data, self.rows = {}, []
        for i in range(n):
            id = f"{i:016x}"
            data = os.urandom(size)
            path = str(tmp / f"{TITLE} {i}.mkv")
            st.upsert(self.db, {"id": id, "lib_path": path, "stub_path": path + ".stub",
                                "state": "offloaded", "size": size, "head_len": MIB,
                                "tail_len": MIB, "sha256": sha(data), "title": TITLE,
                                "kind": "movie" if i % 2 == 0 else "episode"})
            self.data[id] = data
            self.rows.append(id)
        self.promoted, self.notified, self.out = [], [], []

    def promote(self, db, row):
        self.promoted.append(row["id"])
        with open(row["lib_path"], "wb") as f:
            f.write(self.data[row["id"]])
        st.set_state(db, row["id"], "whole")
        return Result(True, "whole", 5)

    def kw(self, **over):
        kw = dict(promote=self.promote, resolve=lambda r: r["lib_path"],
                  hash_file=ops._sha256_file,
                  notify=lambda row, p: self.notified.append(row["id"]) or {"arr": "RescanMovie 1"},
                  out=self.out.append)
        kw.update(over)
        return kw

    def state(self, id):
        return st.get(self.db, id)["state"]


@pytest.fixture
def lib(tmp_path):
    return Lib(tmp_path)


def run(lib, **opts):
    return br.restore(lib.db, st, br.Opts(**opts), **lib.kw())


def test_dry_run_plans_and_changes_nothing(lib):
    s = run(lib)
    assert s["dry_run"] and s["selected"] == 3 and s["would_restore"] == 3
    assert lib.promoted == [] and lib.notified == []
    assert all(lib.state(i) == "offloaded" for i in lib.rows)
    assert st.kv_get(lib.db, br.KV) is None
    assert st.events(lib.db) == []


def test_apply_restores_every_row_hashes_and_rescans(lib):
    s = run(lib, apply=True)
    assert s["restored"] == 3 and s["failed"] == 0 and s["rescanned"] == 3
    assert all(lib.state(i) == "whole" for i in lib.rows)
    assert sorted(lib.notified) == sorted(lib.rows)
    p = st.kv_get(lib.db, br.KV)
    assert p["done"] == 3 and p["finished"] and p["rescan_due"] == []
    assert "bulk_restore_done" in [e["kind"] for e in st.events(lib.db, lib.rows[0])]


def test_a_file_that_does_not_hash_right_after_the_promote_is_a_failure(lib):
    def bad(db, row):
        r = lib.promote(db, row)
        with open(row["lib_path"], "r+b") as f:
            f.write(b"\0" * 16)
        return r
    s = br.restore(lib.db, st, br.Opts(apply=True, ids=[lib.rows[1]]), **lib.kw(promote=bad))
    assert s["hash_bad"] == 1 and s["failed"] == 1 and s["restored"] == 0
    assert lib.notified == []  # no rescan of a file that does not match
    assert os.path.exists(st.get(lib.db, lib.rows[1])["lib_path"])  # nothing deleted
    assert "sha256" in st.kv_get(lib.db, br.KV)["failed"][lib.rows[1]]


def test_a_symlink_at_l_after_the_promote_is_a_failure(lib):
    def link(db, row):
        r = lib.promote(db, row)
        os.unlink(row["lib_path"])
        os.symlink("/nowhere", row["lib_path"])
        return r
    s = br.restore(lib.db, st, br.Opts(apply=True, ids=[lib.rows[0]]), **lib.kw(promote=link))
    assert s["hash_bad"] == 1


def test_failed_promote_is_reported_and_the_run_goes_on(lib):
    def promote(db, row):
        if row["id"] == lib.rows[0]:
            st.set_state(db, row["id"], "failed")
            return Result(False, "failed", 2, "sha256 mismatch")
        return lib.promote(db, row)
    s = br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(promote=promote))
    assert s["failed"] == 1 and s["restored"] == 2
    assert not st.kv_get(lib.db, br.KV)["finished"]


def test_failed_rows_are_not_selected(lib):
    st.set_state(lib.db, lib.rows[0], "failed")
    assert [r["id"] for r in br.select(lib.db, st, br.Opts())] == lib.rows[1:]


def test_byte_budget_defers_what_does_not_fit(lib):
    need = br.need_bytes(st.get(lib.db, lib.rows[0]))
    s = run(lib, apply=True, max_bytes=need * 2)
    assert s["restored"] == 2 and s["deferred"] == 1
    assert [lib.state(i) for i in lib.rows].count("offloaded") == 1
    nxt = run(lib, apply=True, max_bytes=need * 2)  # the next call does the rest
    assert nxt["restored"] == 1 and st.kv_get(lib.db, br.KV)["done"] == 3


def test_dry_run_counts_the_budget_too(lib):
    need = br.need_bytes(st.get(lib.db, lib.rows[0]))
    s = run(lib, max_bytes=need)
    assert s["would_restore"] == 1 and s["would_defer"] == 2


def test_file_budget(lib):
    s = run(lib, apply=True, max_files=1)
    assert s["restored"] == 1 and s["deferred"] == 2 and s["stopped"] == "file budget"


def test_whole_file_read_counter_stops_the_run(lib, tmp_path):
    from tiering.offload.bgreads import ReadCounter
    counter = ReadCounter(tmp_path / "state.db", 2)
    s = br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(counter=counter))
    assert s["restored"] == 2 and s["deferred"] == 1
    assert "counter" in s["stopped"]
    assert counter.used() == 2


def test_a_busy_row_is_deferred_not_failed(lib):
    def promote(db, row):
        if row["id"] == lib.rows[0]:
            return Result(False, None, 0, ops._BUSY)
        return lib.promote(db, row)
    s = br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(promote=promote))
    assert s["deferred"] == 1 and s["restored"] == 2 and s["failed"] == 0
    assert lib.state(lib.rows[0]) == "offloaded"


def test_a_row_a_switch_holds_is_skipped(lib):
    s = br.restore(lib.db, st, br.Opts(apply=True),
                   **lib.kw(grab_running=lambda db, id: id == lib.rows[2]))
    assert s["restored"] == 2 and s["deferred"] == 1 and lib.rows[2] not in lib.promoted


def reader_down(lib):
    """What the real promote does when the reader fails: a read-error event, state promoting."""
    def promote(db, row):
        st.log_event(db, row["id"], "promote_read_error", {"reason": "remote down"})
        return Result(False, "promoting", 0, "remote down")
    return promote


def test_a_remote_that_answers_nothing_stops_after_three(tmp_path):
    lib = Lib(tmp_path, n=6)
    s = br.restore(lib.db, st, br.Opts(apply=True),
                   **lib.kw(promote=reader_down(lib)))
    assert s["restored"] == 0 and s["deferred"] == 6
    assert "in a row" in s["stopped"]


def test_stop_signal_ends_the_run_between_rows(lib):
    import threading
    stop = threading.Event()

    def promote(db, row):
        stop.set()
        return lib.promote(db, row)
    s = br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(promote=promote, stop=stop))
    assert s["restored"] == 1 and s["stopped"] == "stop signal"


class Crash(BaseException):  # a kill: nothing catches it
    pass


def test_resume_after_a_crash_mid_run(lib):
    def promote(db, row):
        if row["id"] == lib.rows[1]:
            st.set_state(db, row["id"], "promoting", step=1)  # what a killed promote leaves
            raise Crash()
        return lib.promote(db, row)
    with pytest.raises(Crash):
        br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(promote=promote))
    assert lib.state(lib.rows[0]) == "whole" and lib.state(lib.rows[1]) == "promoting"
    lib.promoted.clear()
    s = run(lib, apply=True)
    # the promoting row is resumed first, the untouched one after; the done row is not redone
    assert lib.promoted == [lib.rows[1], lib.rows[2]]
    assert s["restored"] == 2 and s["done_total"] == 3


def test_a_promote_that_was_not_rescanned_before_a_crash_is_rescanned_first(lib):
    run(lib, apply=True, ids=[lib.rows[0]])
    p = st.kv_get(lib.db, br.KV)
    p["rescan_due"], p["finished"] = [lib.rows[0]], False  # killed between the promote and the rescan
    st.kv_set(lib.db, br.KV, p)
    lib.notified.clear()
    run(lib, apply=True)
    assert lib.notified[0] == lib.rows[0]
    assert st.kv_get(lib.db, br.KV)["rescan_due"] == []


def test_a_failed_rescan_does_not_undo_the_restore(lib):
    def boom(row, p):
        raise RuntimeError("arr down")
    s = br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(notify=boom))
    assert s["restored"] == 3 and s["rescan_failed"] == 3 and s["failed"] == 0
    assert all(lib.state(i) == "whole" for i in lib.rows)


def test_filters(lib):
    assert [r["id"] for r in br.select(lib.db, st, br.Opts(kind="episode"))] == [lib.rows[1]]
    assert [r["id"] for r in br.select(lib.db, st, br.Opts(ids=[lib.rows[2]]))] == [lib.rows[2]]
    assert len(br.select(lib.db, st, br.Opts(limit=2))) == 2


def test_output_has_no_titles_or_paths(lib):
    def promote(db, row):
        st.set_state(db, row["id"], "failed")
        return Result(False, "failed", 0, f"cannot stat L: {row['lib_path']}: gone")
    br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(promote=promote))
    text = "\n".join(lib.out) + json.dumps(st.kv_get(lib.db, br.KV)) + json.dumps(
        [e["detail"] for e in st.events(lib.db)])
    assert TITLE not in text and str(lib.tmp) not in text and "Film" not in text
    assert "failed" in text and lib.rows[0] in text


def test_clean():
    assert br.clean("cannot stat /a/b c/d.mkv: no") == "cannot stat <path>"
    assert br.clean("mismatch at 5") == "mismatch at 5"
    assert len(br.clean("x" * 500)) == 120


# ---- verify-only

def test_verify_reports_ok_missing_and_bad_reads_and_writes_nothing(lib):
    before = (st.list_files(lib.db), st.events(lib.db), st.kv_get(lib.db, br.KV))
    bad_stat, bad_read = lib.rows[0], lib.rows[1]
    reads = []

    def read_chunk(row, off):
        reads.append((row["id"], off))
        assert row["head_len"] <= off < row["size"] - row["tail_len"]
        return row["id"] != bad_read

    s = br.verify(lib.db, st, br.Opts(verify_only=True, chunks=2, seed=1),
                  stat_sample=lambda row, n, rng: "missing" if row["id"] == bad_stat else "ok",
                  read_chunk=read_chunk, out=lib.out.append)
    assert s["sampled"] == 3 and s["ok"] == 1 and s["stat_missing"] == 1 and s["read_bad"] == 1
    assert sorted(s["failed"]) == sorted([bad_stat, bad_read])
    assert len(reads) == 6
    assert (st.list_files(lib.db), st.events(lib.db), st.kv_get(lib.db, br.KV)) == before
    assert TITLE not in "\n".join(lib.out)


def test_verify_unchecked_is_neither_ok_nor_a_fault(lib):
    s = br.verify(lib.db, st, br.Opts(verify_only=True), stat_sample=lambda *a: "unchecked",
                  read_chunk=lambda *a: True)
    assert s["unchecked"] == 3 and s["ok"] == 0 and s["failed"] == []


def test_verify_samples_and_honours_the_byte_budget(tmp_path):
    lib = Lib(tmp_path, n=10)
    s = br.verify(lib.db, st, br.Opts(verify_only=True, sample=4, chunks=1, seed=3,
                                      max_bytes=2 * 4 * MIB),
                  stat_sample=lambda *a: "ok", read_chunk=lambda *a: True)
    assert s["sampled"] == 2 and s["skipped_budget"] == 2


def test_verify_a_raising_reader_is_a_bad_read(lib):
    def boom(row, off):
        raise ConnectionError("down")
    s = br.verify(lib.db, st, br.Opts(verify_only=True), stat_sample=lambda *a: "ok",
                  read_chunk=boom)
    assert s["read_bad"] == 3


def test_verify_only_looks_at_offloaded_rows(lib):
    st.set_state(lib.db, lib.rows[0], "failed")
    st.set_state(lib.db, lib.rows[1], "promoting")
    s = br.verify(lib.db, st, br.Opts(verify_only=True), stat_sample=lambda *a: "ok",
                  read_chunk=lambda *a: True)
    assert s["offloaded"] == 1


def test_sample_ids_is_a_uniform_cap():
    import random
    got = br.sample_ids(iter(range(1000)), 10, random.Random(0))
    assert len(got) == 10 and len(set(got)) == 10
    assert br.sample_ids(iter(range(3)), 10, random.Random(0)) == [0, 1, 2]


# ---- command line

def test_parse():
    o = br.parse(["--apply", "--kind", "movie", "--id", "a", "--id", "b", "--limit", "5",
                  "--max-bytes", "9"])
    assert o.apply and o.kind == "movie" and o.ids == {"a", "b"} and o.limit == 5 and o.max_bytes == 9
    for bad in (["--nope"], ["--kind", "x"], ["--limit"], ["--limit", "x"], ["--limit", "-1"],
                ["--apply", "--verify-only"]):
        assert isinstance(br.parse(bad), str), bad


def env_for(tmp_path, **over):
    e = {"TIERING_DB": str(tmp_path / "state.db"), "TIERFS_MANIFESTS": str(tmp_path / "m"),
         "TIERING_APPLY": "1",
         "TIERING_GATE_PATH_MAP": "/m=/d"}
    e.update(over)
    return e


def test_main_apply_needs_the_apply_env(tmp_path):
    assert br.main(["--apply"], env_for(tmp_path, TIERING_APPLY="0")) == 2


def test_main_refuses_while_a_runner_holds_the_lock(tmp_path):
    from tiering.offload import runner
    held = runner.acquire_lock(str(tmp_path / "state.db"))
    try:
        assert br.main(["--apply"], env_for(tmp_path), deps={"st": st}) == 1
    finally:
        held.close()


def test_main_dry_run_takes_no_lock_and_exits_zero(lib, tmp_path):
    from tiering.offload import runner
    held = runner.acquire_lock(str(tmp_path / "state.db"))
    try:
        d = {"st": st, "promote": lib.promote, "resolve": lambda r: r["lib_path"],
             "hash_file": ops._sha256_file, "notify": lambda *a: {}}
        assert br.main([], env_for(tmp_path), deps=d) == 0
    finally:
        held.close()
    assert lib.promoted == []


def test_main_exit_codes(lib, tmp_path):
    d = {"st": st, "promote": lambda db, row: Result(False, "failed", 0, "x"),
         "resolve": lambda r: r["lib_path"], "hash_file": ops._sha256_file,
         "notify": lambda *a: {}}
    assert br.main(["--apply"], env_for(tmp_path), deps=d) == 1
    d = {"st": st, "stat_sample": lambda *a: "ok", "read_chunk": lambda *a: True}
    assert br.main(["--verify-only"], env_for(tmp_path), deps=d) == 0
    d["read_chunk"] = lambda *a: False
    assert br.main(["--verify-only"], env_for(tmp_path), deps=d) == 1


def test_runner_main_dispatches_the_drill(tmp_path, capsys):
    from tiering.offload import runner
    assert runner.main(["bulk-restore", "--nope"], env_for(tmp_path)) == 2


# ---- with the real promote

@pytest.mark.skipif(not _punch_supported(), reason="no PUNCH_HOLE")
def test_real_promote_end_to_end(tmp_path):
    e = Env(tmp_path)
    assert e.offload().state == "offloaded"
    e.fake_tierfs()
    reader = FakeReader(e.data)
    notified = []
    s = br.restore(
        e.db, st, br.Opts(apply=True),
        promote=lambda db, row: ops.promote(db, row["id"], reader, apply=True,
                                            manifest_dir=str(e.root / "manifests")),
        resolve=lambda r: r["lib_path"], hash_file=ops._sha256_file,
        notify=lambda row, p: notified.append(row["id"]) or {"arr": "RescanMovie 1"})
    assert s["restored"] == 1 and s["failed"] == 0 and notified == [ID]
    assert st.get(e.db, ID)["state"] == "whole"
    assert not os.path.islink(e.lib) and e.read_lib() == e.data
    # the hash-and-atime step keeps the mtime to the nanosecond: the row's mtime_ns still matches,
    # so a later offload does not see a changed file
    assert os.stat(e.lib).st_mtime_ns == MTIME_NS
    # a second call has nothing left to do
    again = br.restore(e.db, st, br.Opts(apply=True), promote=None, resolve=None, hash_file=None,
                       notify=lambda *a: {})
    assert again["selected"] == 0


@pytest.mark.skipif(not _punch_supported(), reason="no PUNCH_HOLE")
def test_real_promote_with_a_corrupt_remote_fails_and_keeps_the_link(tmp_path):
    e = Env(tmp_path)
    assert e.offload().state == "offloaded"
    e.fake_tierfs()
    reader = FakeReader(e.data, corrupt_at=12 * MIB + 5)
    s = br.restore(
        e.db, st, br.Opts(apply=True),
        promote=lambda db, row: ops.promote(db, row["id"], reader, apply=True,
                                            manifest_dir=str(e.root / "manifests")),
        resolve=lambda r: r["lib_path"], hash_file=ops._sha256_file,
        notify=lambda *a: {})
    assert s["failed"] == 1 and s["restored"] == 0
    assert st.get(e.db, ID)["state"] == "failed" and os.path.islink(e.lib)


# ---- round 2: review findings

def test_a_promote_that_raises_does_not_stop_the_run_or_block_later_calls(lib):
    def promote(db, row):
        if row["id"] == lib.rows[0]:
            st.set_state(db, row["id"], "promoting", step=1)
            raise ops.OpsError(f"refusing: {os.path.dirname(row['lib_path'])} is {TITLE}")
        return lib.promote(db, row)
    for _ in range(5):
        s = br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(promote=promote))
    assert lib.state(lib.rows[1]) == lib.state(lib.rows[2]) == "whole"
    text = "\n".join(lib.out) + json.dumps(st.kv_get(lib.db, br.KV))
    assert TITLE not in text and str(lib.tmp) not in text and "OpsError" in text
    p = st.kv_get(lib.db, br.KV)
    assert p["errors"][lib.rows[0]] == br.MAX_ERRORS  # given up after N attempts
    assert s["stuck"] == 1 and s["selected"] == 0
    assert "promoting" in s["remaining"] and s["remaining"]["promoting"] == 1


def test_a_kill_during_the_hash_after_the_promote_is_finished_by_the_next_call(lib):
    boom = {"on": True}

    def hash_file(path):
        if boom["on"]:
            raise Crash()
        return ops._sha256_file(path)
    with pytest.raises(Crash):
        br.restore(lib.db, st, br.Opts(apply=True, ids=[lib.rows[0]]),
                   **lib.kw(hash_file=hash_file))
    assert lib.state(lib.rows[0]) == "whole"
    assert st.kv_get(lib.db, br.KV)["rescan_due"] == []  # the old window
    boom["on"] = False
    s = run(lib, apply=True)
    assert lib.notified[0] == lib.rows[0]  # hashed and rescanned first
    assert s["restored"] == 3 and s["done_total"] == 3 and s["rescanned"] == 3
    assert "bulk_restore_done" in [e["kind"] for e in st.events(lib.db, lib.rows[0])]


def test_no_rescan_while_tierfs_is_down(lib):
    up = {"v": False}
    s = br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(healthy=lambda: up["v"]))
    assert s["restored"] == 3 and s["rescanned"] == 0 and s["rescan_deferred"] == 3
    assert lib.notified == []
    p = st.kv_get(lib.db, br.KV)
    assert sorted(p["rescan_due"]) == sorted(lib.rows) and not p["finished"]
    up["v"] = True
    s = br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(healthy=lambda: up["v"]))
    assert s["rescanned"] == 3 and sorted(lib.notified) == sorted(lib.rows)
    assert st.kv_get(lib.db, br.KV)["rescan_due"] == []


def test_a_deferred_plex_scan_is_not_a_rescan(lib):
    answers = iter([{"arr": "RescanMovie 1", "plex": "deferred: tierfs is not healthy"},
                    {"arr": "RescanMovie 1", "plex": "scanned folder"}])
    s = br.restore(lib.db, st, br.Opts(apply=True, ids=[lib.rows[0]]),
                   **lib.kw(notify=lambda row, p: next(answers)))
    assert s["rescanned"] == 0 and s["rescan_deferred"] == 1
    assert st.kv_get(lib.db, br.KV)["rescan_due"] == [lib.rows[0]]
    s = br.restore(lib.db, st, br.Opts(apply=True, ids=[lib.rows[0]]),
                   **lib.kw(notify=lambda row, p: next(answers)))
    assert s["rescanned"] == 1 and st.kv_get(lib.db, br.KV)["rescan_due"] == []


def test_bytes_of_failed_promotes_count_against_the_budget(tmp_path):
    lib = Lib(tmp_path, n=4)
    need = br.need_bytes(st.get(lib.db, lib.rows[0]))

    def fail(db, row):
        lib.promoted.append(row["id"])
        st.set_state(db, row["id"], "failed")
        return Result(False, "failed", 2, "sha256 mismatch")
    s = br.restore(lib.db, st, br.Opts(apply=True, max_bytes=need), **lib.kw(promote=fail))
    assert len(lib.promoted) == 1 and s["failed"] == 1 and s["deferred"] == 3


def test_main_apply_checks_manifests_and_remote_before_taking_slots(tmp_path):
    for over in ({"TIERFS_MANIFESTS": ""}, {"TIERFS_REMOTE_BASE": ""}):
        e = {**env_for(tmp_path, TIERFS_REMOTE_BASE="http://x"), **over}
        e = {k: v for k, v in e.items() if v != ""}
        assert br.main(["--apply"], e) == 2


def test_remaining_rows_by_state_are_reported(lib):
    st.set_state(lib.db, lib.rows[0], "failed")
    st.set_state(lib.db, lib.rows[1], "offloading")
    s = run(lib)
    assert s["remaining"] == {"failed": 1, "offloading": 1, "offloaded": 1}
    assert "1 failed" in "\n".join(lib.out) and "1 offloading" in "\n".join(lib.out)
    s = run(lib, apply=True)
    assert s["remaining"] == {"failed": 1, "offloading": 1}
    assert any("1 failed, 1 offloading" in ln for ln in lib.out)


def test_disk_floor_defers_a_row(lib):
    need = br.need_bytes(st.get(lib.db, lib.rows[0]))
    free = {lib.rows[0]: 10 * 1024 ** 3, lib.rows[1]: 10 * 1024 ** 3 + need - 1,
            lib.rows[2]: 10 * 1024 ** 3 + need}
    s = br.restore(lib.db, st, br.Opts(apply=True, min_free=10 * 1024 ** 3),
                   **lib.kw(free=lambda row: free[row["id"]]))
    assert s["restored"] == 1 and s["low_disk"] == 2 and s["deferred"] == 2
    assert lib.promoted == [lib.rows[2]]


def test_dry_run_counts_the_read_counter_and_needs_no_wiring(lib, tmp_path):
    from tiering.offload.bgreads import ReadCounter
    counter = ReadCounter(tmp_path / "state.db", 2)
    assert counter.take()
    s = br.restore(lib.db, st, br.Opts(), **lib.kw(counter=counter))
    assert s["would_restore"] == 1 and s["would_defer"] == 2 and s["counter_used"] == 1
    assert counter.used() == 1  # a plan takes nothing


def test_main_dry_run_wires_nothing_and_creates_no_database(tmp_path):
    e = env_for(tmp_path)
    e.pop("TIERFS_REMOTE_BASE", None)
    assert br.main([], e) == 2  # no database: not created
    assert not (tmp_path / "state.db").exists()
    st.open_db(tmp_path / "state.db").close()
    assert br.main([], e) == 0  # no TIERFS_REMOTE_BASE needed


def test_verify_limit_applies_after_the_state_filter(lib):
    st.set_state(lib.db, lib.rows[0], "promoting")
    s = br.verify(lib.db, st, br.Opts(verify_only=True, limit=1), stat_sample=lambda *a: "ok",
                  read_chunk=lambda *a: True)
    assert s["sampled"] == 1 and s["offloaded"] == 1


def test_a_second_sigint_restores_the_default_handler(lib, tmp_path):
    import signal
    d = {"st": st, "promote": lib.promote, "resolve": lambda r: r["lib_path"],
         "hash_file": ops._sha256_file, "notify": lambda *a: {}}
    old = signal.getsignal(signal.SIGINT)

    def promote(db, row):
        signal.raise_signal(signal.SIGINT)  # first Ctrl-C: only asks to stop
        assert signal.getsignal(signal.SIGINT) is signal.SIG_DFL
        return lib.promote(db, row)
    d["promote"] = promote
    try:
        br.main(["--apply"], env_for(tmp_path), deps=d)
    finally:
        signal.signal(signal.SIGINT, old)
    assert len(lib.promoted) == 1  # stopped between rows


# ---- round 3: review findings

def refuse(db, row):
    """A promote's refusal about the row itself: state promoting, no stall event."""
    return Result(False, "promoting", 0, "stub is missing")


def test_permanent_refusals_on_promoting_rows_go_stuck_and_do_not_end_every_call(tmp_path):
    lib = Lib(tmp_path, n=7)
    bad = lib.rows[:3]
    for i in bad:
        st.set_state(lib.db, i, "promoting", step=1)  # promoting rows sort first

    def promote(db, row):
        return refuse(db, row) if row["id"] in bad else lib.promote(db, row)
    for _ in range(br.MAX_ERRORS + 1):
        s = br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(promote=promote))
    assert all(lib.state(i) == "whole" for i in lib.rows[3:])  # the healthy rows got restored
    assert s["stuck"] == 3 and s["selected"] == 0 and "in a row" not in s["stopped"]
    assert st.kv_get(lib.db, br.KV)["errors"] == {i: br.MAX_ERRORS for i in bad}


def test_a_reader_stall_is_not_a_row_error(tmp_path):
    lib = Lib(tmp_path, n=2)
    br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(promote=reader_down(lib)))
    assert st.kv_get(lib.db, br.KV)["errors"] == {}


def test_a_promote_that_commits_whole_and_then_raises_is_still_hashed_and_rescanned(lib):
    def promote(db, row):
        lib.promote(db, row)
        raise RuntimeError("sqlite error after set_state")
    s = br.restore(lib.db, st, br.Opts(apply=True, ids=[lib.rows[0]]), **lib.kw(promote=promote))
    assert s["restored"] == 1 and s["failed"] == 0 and lib.notified == [lib.rows[0]]
    p = st.kv_get(lib.db, br.KV)
    assert p["done"] == 1 and p["errors"] == {} and p["inflight"] is None


def test_a_refusal_that_leaves_the_row_offloaded_costs_no_slot_and_no_bytes(tmp_path):
    from tiering.offload.bgreads import ReadCounter
    lib = Lib(tmp_path, n=4)
    counter = ReadCounter(tmp_path / "state.db", 25)
    need = br.need_bytes(st.get(lib.db, lib.rows[0]))

    tried = []

    def promote(db, row):
        tried.append(row["id"])
        return Result(False, "offloaded", 0, "manifest or chunk list unreadable")
    s = br.restore(lib.db, st, br.Opts(apply=True, max_bytes=need), **lib.kw(promote=promote,
                                                                               counter=counter))
    assert counter.used() == 0  # every slot given back
    # no bytes charged either: a budget of one row still lets every row be tried
    assert tried == lib.rows and s["deferred"] == 0 and s["failed"] == 4 and s["stopped"] == ""
    assert s["bytes_to_fetch"] == 4 * need


def test_precheck_stops_a_row_before_a_slot_is_taken(tmp_path):
    from tiering.offload.bgreads import ReadCounter
    lib = Lib(tmp_path, n=4)
    counter = ReadCounter(tmp_path / "state.db", 25)
    s = br.restore(lib.db, st, br.Opts(apply=True),
                   **lib.kw(counter=counter, precheck=lambda row: "manifest directory is not readable"))
    assert s["failed"] == 4 and counter.used() == 0 and lib.promoted == []
    assert all(lib.state(i) == "offloaded" for i in lib.rows)
    assert st.kv_get(lib.db, br.KV)["errors"] == {}  # fixable from outside: tried again next call
    s = br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(counter=counter, precheck=lambda r: ""))
    assert s["restored"] == 4


def test_give_back_removes_one_background_entry(tmp_path):
    from tiering.offload.bgreads import ReadCounter
    st.open_db(tmp_path / "state.db").close()
    c = ReadCounter(tmp_path / "state.db", 5)
    c.note()
    assert c.take() and c.used() == 2
    c.give_back()
    assert c.used() == 1


def test_error_counts_of_whole_rows_and_rows_outside_the_filter_do_not_hold_the_run_open(lib):
    p = {"started_ts": 1, "done": 0, "bytes": 0, "failed": {}, "rescan_due": [],
         "rescan_failed": 0, "finished": False,
         "errors": {lib.rows[0]: br.MAX_ERRORS, lib.rows[1]: br.MAX_ERRORS}}
    st.kv_set(lib.db, br.KV, p)
    st.set_state(lib.db, lib.rows[0], "whole")  # the runner promoted it meanwhile
    s = run(lib, apply=True, ids=[lib.rows[2]])  # rows[1] is outside this filter
    assert s["stuck"] == 0 and s["restored"] == 1
    p = st.kv_get(lib.db, br.KV)
    assert lib.rows[0] not in p["errors"] and p["finished"]


def test_limit_does_not_count_stuck_rows(tmp_path):
    lib = Lib(tmp_path, n=3)
    st.set_state(lib.db, lib.rows[2], "promoting", step=1)  # promoting sorts first
    p = {"started_ts": 1, "done": 0, "bytes": 0, "failed": {}, "rescan_due": [],
         "rescan_failed": 0, "finished": False, "errors": {lib.rows[2]: br.MAX_ERRORS}}
    st.kv_set(lib.db, br.KV, p)
    s = run(lib, apply=True, limit=1)
    assert s["restored"] == 1 and s["stuck"] == 1
    assert [r["id"] for r in br.select(lib.db, st, br.Opts(limit=1), skip={lib.rows[2]})] == [lib.rows[1]]


def test_the_hash_does_not_leave_a_fresh_atime(lib):
    old = 1_000_000_000

    def promote(db, row):
        r = lib.promote(db, row)
        os.utime(row["lib_path"], (old, old))
        return r

    def hash_file(path):  # a read bumps atime, as on a real mount
        os.utime(path, (time_now(), os.stat(path).st_mtime))
        return ops._sha256_file(path)
    br.restore(lib.db, st, br.Opts(apply=True, ids=[lib.rows[0]]),
               **lib.kw(promote=promote, hash_file=hash_file))
    ls = os.stat(st.get(lib.db, lib.rows[0])["lib_path"])
    assert ls.st_atime == ls.st_mtime == old


def time_now():
    import time
    return time.time()


def test_a_plex_failure_is_a_failed_rescan(lib):
    s = br.restore(lib.db, st, br.Opts(apply=True),
                   **lib.kw(notify=lambda row, p: {"arr": "RescanMovie 1", "plex": "failed: X"}))
    assert s["restored"] == 3 and s["rescan_failed"] == 3 and s["rescanned"] == 0


def test_episodes_of_one_series_and_folder_are_rescanned_once_per_call(tmp_path):
    lib = Lib(tmp_path, n=5)
    for i in lib.rows:
        st.upsert(lib.db, {"id": i, "kind": "episode", "tvdb_id": 77})
    s = run(lib, apply=True)
    assert s["restored"] == 5 and s["rescanned"] == 5 and len(lib.notified) == 1


def test_a_grab_lock_error_defers_the_row_not_the_run(lib):
    def grab(db, id):
        if id == lib.rows[0]:
            raise OSError("stale lock")
        return False
    s = br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(grab_running=grab))
    assert s["restored"] == 2 and s["deferred"] == 1 and lib.state(lib.rows[0]) == "offloaded"


def test_the_lock_refusal_names_the_pause_file(tmp_path, caplog):
    from tiering.offload import runner
    held = runner.acquire_lock(str(tmp_path / "state.db"))
    try:
        with caplog.at_level("ERROR"):
            assert br.main(["--apply"], env_for(tmp_path), deps={"st": st}) == 1
    finally:
        held.close()
    assert "SUPERVISE_PAUSE_FILE" in caplog.text and "tierfs" in caplog.text


# ---- round 4: review findings

def dead_reader_promote(lib, dead):
    """The real read-error accounting (ops._read_error) for the dead rows, a plain promote for
    the others."""
    def promote(db, row):
        if row["id"] not in dead:
            return lib.promote(db, row)
        st.set_state(db, row["id"], "promoting", step=0)
        return ops._read_error(db, row["id"], ConnectionError("gone"), 0)
    return promote


def test_a_release_that_is_gone_fails_after_the_ops_limit_and_frees_the_run(tmp_path, monkeypatch):
    # read errors fail a row only once they also span TIERING_READ_ERROR_SPAN_S (an outage
    # must never fail it); 0 here so READ_ERROR_LIMIT alone decides, as in test_ops
    monkeypatch.setenv("TIERING_READ_ERROR_SPAN_S", "0")
    lib = Lib(tmp_path, n=7)
    dead = set(lib.rows[:3])
    for i in dead:
        st.set_state(lib.db, i, "promoting", step=0)  # promoting rows sort first
    for call in range(ops.READ_ERROR_LIMIT):
        s = br.restore(lib.db, st, br.Opts(apply=True),
                       **lib.kw(promote=dead_reader_promote(lib, dead)))
    # as with plain promotes: failed after READ_ERROR_LIMIT consecutive read errors
    assert all(lib.state(i) == "failed" for i in dead)
    s = br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(promote=dead_reader_promote(lib, dead)))
    assert all(lib.state(i) == "whole" for i in lib.rows[3:])
    assert "in a row" not in s["stopped"]


def test_no_drill_event_between_two_read_errors_of_a_row(tmp_path):
    lib = Lib(tmp_path, n=1)
    br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(promote=dead_reader_promote(lib, set(lib.rows))))
    kinds = [e["kind"] for e in st.events(lib.db, lib.rows[0])]
    assert "bulk_restore_deferred" not in kinds and kinds.count("promote_read_error") == 1


@pytest.mark.skipif(not _punch_supported(), reason="no PUNCH_HOLE")
def test_real_promote_with_a_dead_reader_ends_failed_not_promoting_forever(tmp_path, monkeypatch):
    monkeypatch.setenv("TIERING_PROMOTE_RETRY_S", "0")
    monkeypatch.setenv("TIERING_READ_ERROR_SPAN_S", "0")  # see the test above
    monkeypatch.setattr(ops, "_sleep", lambda s: None)
    e = Env(tmp_path)
    assert e.offload().state == "offloaded"
    e.fake_tierfs()
    reader = FakeReader(e.data, fail_times=10 ** 6)
    for _ in range(ops.READ_ERROR_LIMIT):
        br.restore(e.db, st, br.Opts(apply=True),
                   promote=lambda db, row: ops.promote(db, row["id"], reader, apply=True,
                                                       manifest_dir=str(e.root / "manifests")),
                   resolve=lambda r: r["lib_path"], hash_file=ops._sha256_file,
                   notify=lambda *a: {})
    assert st.get(e.db, ID)["state"] == "failed" and os.path.islink(e.lib)


@pytest.mark.skipif(not _punch_supported(), reason="no PUNCH_HOLE")
def test_real_promote_with_a_missing_stub_goes_stuck(tmp_path):
    e = Env(tmp_path)
    assert e.offload().state == "offloaded"
    e.fake_tierfs()
    st.set_state(e.db, ID, "promoting", step=0)
    os.unlink(e.stub)
    tried = []

    def promote(db, row):
        tried.append(1)
        return ops.promote(db, row["id"], FakeReader(e.data), apply=True,
                           manifest_dir=str(e.root / "manifests"))
    for _ in range(br.MAX_ERRORS + 1):
        s = br.restore(e.db, st, br.Opts(apply=True), promote=promote,
                       resolve=lambda r: r["lib_path"], hash_file=ops._sha256_file,
                       notify=lambda *a: {})
    assert len(tried) == br.MAX_ERRORS and s["stuck"] == 1 and s["selected"] == 0
    assert st.get(e.db, ID)["state"] == "promoting" and os.path.islink(e.lib)


@pytest.mark.skipif(not _punch_supported(), reason="no PUNCH_HOLE")
def test_the_real_precheck_names_a_missing_chunk_list_and_manifest(tmp_path, monkeypatch):
    monkeypatch.setenv("TIERFS_REMOTE_BASE", "http://127.0.0.1:9")
    from tiering.offload import runner
    e = Env(tmp_path)
    assert e.offload().state == "offloaded"
    cfg = runner.Config.from_env({"TIERING_DB": str(e.root / "state.db"),
                                  "TIERFS_MANIFESTS": str(e.root / "manifests"),
                                  "TIERING_APPLY": "0"})
    pre = br._wire_restore(cfg, {"TIERFS_REMOTE_BASE": "http://x"})["precheck"]
    row = st.get(e.db, ID)
    assert pre(row) == ""
    os.rename(e.chunks, e.chunks + ".gone")
    assert "chunk list" in pre(row)
    os.rename(e.chunks + ".gone", e.chunks)
    os.unlink(e.manifest)
    assert "manifest" in pre(row)


def test_a_busy_row_gives_its_slot_back(tmp_path):
    from tiering.offload.bgreads import ReadCounter
    lib = Lib(tmp_path, n=3)
    counter = ReadCounter(tmp_path / "state.db", 25)
    br.restore(lib.db, st, br.Opts(apply=True),
               **lib.kw(counter=counter, promote=lambda db, row: Result(False, None, 0, "busy")))
    assert counter.used() == 0


def test_the_prefill_space_check_fetched_nothing(tmp_path):
    from tiering.offload.bgreads import ReadCounter
    lib = Lib(tmp_path, n=4)
    counter = ReadCounter(tmp_path / "state.db", 25)
    need = br.need_bytes(st.get(lib.db, lib.rows[0]))
    tried = []

    def promote(db, row):
        tried.append(row["id"])
        st.log_event(db, row["id"], "promote_disk_full",
                     {"reason": "not enough free space beside the stub to fill the middle"})
        return Result(False, "promoting", 0, "no space")
    s = br.restore(lib.db, st, br.Opts(apply=True, max_bytes=need),
                   **lib.kw(counter=counter, promote=promote))
    assert counter.used() == 0 and tried == lib.rows and s["stopped"] == ""


def test_a_fill_that_finished_is_charged_even_if_the_promote_stopped_after_it(tmp_path):
    from tiering.offload.bgreads import ReadCounter
    lib = Lib(tmp_path, n=3)
    counter = ReadCounter(tmp_path / "state.db", 25)
    need = br.need_bytes(st.get(lib.db, lib.rows[0]))

    def promote(db, row):  # filled and hashed, then the swap refused: step moved, no event
        st.set_state(db, row["id"], "promoting", step=1)
        return Result(False, "promoting", 1, "tmp exists and is not ours")
    s = br.restore(lib.db, st, br.Opts(apply=True, max_bytes=need),
                   **lib.kw(counter=counter, promote=promote))
    assert counter.used() == 1 and s["deferred"] == 3  # one tried and charged; two over the budget


def test_a_damaged_stub_with_the_remote_down_counts_as_a_remote_stall(tmp_path):
    lib = Lib(tmp_path, n=6)

    def promote(db, row):
        st.log_event(db, row["id"], "promote_repair_wait", {"reason": "remote down"})
        return Result(False, "promoting", 0, "remote down")
    s = br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(promote=promote))
    assert "in a row" in s["stopped"] and st.kv_get(lib.db, br.KV)["errors"] == {}


def test_a_series_is_rescanned_after_the_last_episode_of_it_in_the_call(tmp_path):
    lib = Lib(tmp_path, n=5)
    for i in lib.rows:
        st.upsert(lib.db, {"id": i, "kind": "episode", "tvdb_id": 77})
    seen_states = []

    def notify(row, p):
        seen_states.append([lib.state(i) for i in lib.rows])
        return {"arr": "RescanSeries 1"}
    s = br.restore(lib.db, st, br.Opts(apply=True, max_files=3), **lib.kw(notify=notify))
    assert s["restored"] == 3 and s["rescanned"] == 3 and len(seen_states) == 1
    assert seen_states[0].count("whole") == 3  # sent after the call's last swap
    assert st.kv_get(lib.db, br.KV)["rescan_due"] == []
    s = br.restore(lib.db, st, br.Opts(apply=True), **lib.kw(notify=notify))
    assert s["restored"] == 2 and len(seen_states) == 2  # the later episodes get their own


def test_a_plex_only_failure_says_which_side_failed(lib):
    br.restore(lib.db, st, br.Opts(apply=True, ids=[lib.rows[0]]),
               **lib.kw(notify=lambda row, p: {"arr": "RescanMovie 1", "plex": "failed: X"}))
    ev = [e for e in st.events(lib.db, lib.rows[0]) if e["kind"] == "bulk_restore_rescan_incomplete"]
    assert ev and ev[0]["detail"] == {"arr": "ok", "plex": "failed"}


# ------------------------------------------------------------------ the direct reader (front end dead)

def _direct(tmp_path, monkeypatch, err=None, corrupt_at=None, errs=1 << 30):
    """An offloaded row and the real wiring with the direct reader selected. The provider is
    faked where the reader meets it (usenet_read.UsenetFile): `err` is what the
    first `errs` reads raise, `corrupt_at` a wrong byte it returns."""
    from tiering.offload import runner
    from tiering.offload import usenet_read as ur
    monkeypatch.setattr(ops, "_sleep", lambda s: None)
    monkeypatch.delenv("TIERFS_REMOTE_BASE", raising=False)  # no front end is set up: none may be asked
    e = Env(tmp_path)
    assert e.offload().state == "offloaded"
    e.fake_tierfs()
    nzb = tmp_path / "m.nzb"
    nzb.write_bytes(b"<nzb/>")
    assert st.update_if(e.db, ID, "offloaded", nzb_path=str(nzb))
    made, asked = [], []

    class File(FakeReader):
        def __init__(self, raw, cfg, size, conn_factory=None, alts=()):
            super().__init__(e.data, corrupt_at=corrupt_at)
            self.args, self.closed, self.failed = (raw, cfg.host, size, len(alts)), False, None
            self.down = [(0.0, None)]
            made.append(self)

        def read(self, off, n):
            if err is not None and len(asked) < errs:
                asked.append(off)
                raise err
            return self.read_range(None, off, n)

        def close(self):
            self.closed = True
    monkeypatch.setattr(ur, "UsenetFile", File)
    cfg = runner.Config.from_env({"TIERING_DB": str(e.root / "state.db"),
                                  "TIERFS_MANIFESTS": str(e.root / "manifests"), "TIERING_APPLY": "0"})
    wire = br._wire_restore(cfg, {br.DIRECT_ENV: "1", "NNTP_PRIMARY_HOST": "news.invalid"})

    def go():
        return br.restore(e.db, st, br.Opts(apply=True), promote=wire["promote"], precheck=wire["precheck"],
                          resolve=lambda r: r["lib_path"], hash_file=ops._sha256_file, notify=lambda *a: {})
    return e, go, made


@pytest.mark.skipif(not _punch_supported(), reason="no PUNCH_HOLE")
def test_the_direct_reader_brings_a_file_home_with_no_front_end(tmp_path, monkeypatch):
    e, go, made = _direct(tmp_path, monkeypatch)
    s = go()
    assert s["restored"] == 1 and s["failed"] == 0 and s["hash_bad"] == 0, s
    assert st.get(e.db, ID)["state"] == "whole" and not os.path.islink(e.lib) and e.read_lib() == e.data
    # one reader for the precheck and the promote, over the row's own NZB, closed after
    assert [f.args for f in made] == [(b"<nzb/>", "news.invalid", len(e.data), 0)] and made[0].closed


@pytest.mark.skipif(not _punch_supported(), reason="no PUNCH_HOLE")
def test_a_wrong_byte_from_the_direct_reader_swaps_nothing(tmp_path, monkeypatch):
    e, go, made = _direct(tmp_path, monkeypatch, corrupt_at=10 * MIB + 4096)  # in the middle
    s = go()
    assert s["restored"] == 0 and s["failed"] == 1, s
    assert st.get(e.db, ID)["state"] == "failed" and os.path.islink(e.lib)


@pytest.mark.skipif(not _punch_supported(), reason="no PUNCH_HOLE")
def test_an_upload_the_direct_reader_cannot_read_is_refused_before_its_promote(tmp_path, monkeypatch):
    from tiering.offload import usenet_read as ur
    e, go, made = _direct(tmp_path, monkeypatch, err=ur.Permanent("compressed"))
    s = go()
    assert s["restored"] == 0 and s["failed"] == 1, s
    # no promote ran: the row is as it was, and no read error counts against it
    assert st.get(e.db, ID)["state"] == "offloaded" and os.path.islink(e.lib)
    assert "promote_read_error" not in {ev["kind"] for ev in st.events(e.db, ID)}
    assert made[0].closed


@pytest.mark.skipif(not _punch_supported(), reason="no PUNCH_HOLE")
def test_a_promote_cut_short_by_the_dead_front_end_is_refused_too(tmp_path, monkeypatch):
    """Promoting rows come first: three packed ones would end every direct call on read errors."""
    from tiering.offload import usenet_read as ur
    e, go, made = _direct(tmp_path, monkeypatch, err=ur.Permanent("compressed"))
    assert st.update_if(e.db, ID, "offloaded", state="promoting", step=0)
    s = go()
    assert s["failed"] == 1 and s["deferred"] == 0, s
    assert "promote_read_error" not in {ev["kind"] for ev in st.events(e.db, ID)}


@pytest.mark.skipif(not _punch_supported(), reason="no PUNCH_HOLE")
@pytest.mark.parametrize("kind", ["ProviderDown", "NoConnection"])
def test_the_promote_waits_out_an_outage_of_the_providers(tmp_path, monkeypatch, kind):
    from tiering.offload import usenet_read as ur
    e, go, made = _direct(tmp_path, monkeypatch, err=getattr(ur, kind)("provider network"), errs=3)
    monkeypatch.setenv("TIERING_PROMOTE_RETRY_S", "600")
    s = go()
    assert s["restored"] == 1 and s["failed"] == 0, s
    assert "bulk_restore_failed" not in {ev["kind"] for ev in st.events(e.db, ID)}


def test_the_front_end_stays_the_reader_unless_the_direct_one_is_selected(tmp_path, monkeypatch, caplog):
    from tiering.offload import altmount, runner
    monkeypatch.delenv("TIERFS_REMOTE_BASE", raising=False)
    cfg = runner.Config.from_env({"TIERING_DB": str(tmp_path / "state.db"), "TIERING_APPLY": "0"})
    for env in ({}, {br.DIRECT_ENV: "0"}):
        with pytest.raises(altmount.AltMountError):  # the WebDAV reader, which needs its base
            br._wire_restore(cfg, env)
    with caplog.at_level("ERROR"):
        assert br.main(["--apply"], env_for(tmp_path)) == 2
    assert "TIERFS_REMOTE_BASE is not set" in caplog.text
    caplog.clear()
    direct = env_for(tmp_path, **{br.DIRECT_ENV: "1"})
    with caplog.at_level("ERROR"):  # selected: the front end's address is not asked for, a provider is
        assert br.main(["--apply"], direct) == 2
        assert "TIERFS_REMOTE_BASE" not in caplog.text and "needs a provider" in caplog.text
        assert br.main(["--apply"], {**direct, "NNTP_PRIMARY_HOST": "news.invalid"}) == 2
    assert "no state database" in caplog.text


def test_the_real_precheck_refuses_a_torrent_only_row(tmp_path, monkeypatch):
    monkeypatch.setenv("TIERFS_REMOTE_BASE", "http://127.0.0.1:9")
    from tiering.offload import runner
    e = Env(tmp_path)
    assert e.offload().state == "offloaded"
    cfg = runner.Config.from_env({"TIERING_DB": str(e.root / "state.db"),
                                  "TIERFS_MANIFESTS": str(e.root / "manifests"),
                                  "TIERING_APPLY": "0"})
    pre = br._wire_restore(cfg, {"TIERFS_REMOTE_BASE": "http://x"})["precheck"]
    assert "torrent" in pre({**st.get(e.db, ID), "remote_path": "/torrent/abc"})
