"""The live substitute (offload.substitute): a release that is not the planned one, switched to
with no local copy. Fakes for the indexers, AltMount, the providers and Plex; real files for the
stub, the manifest and the library link."""
import json
import os
import subprocess
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import blake3  # noqa: E402
import pytest  # noqa: E402

MIB = 1 << 20
KIB = 1 << 10
SIZE = 64 * MIB
BLOCK = bytes(range(1, 256))
DATA = (BLOCK * (SIZE // len(BLOCK) + 1))[:SIZE]  # no zero byte anywhere
NEW_REMOTE = "/new/Movie.mkv"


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


class Reader:
    def __init__(self, files):
        self.files, self.reads = files, []

    def size(self, remote):
        return len(self.files[remote])

    def read_range(self, remote, off, n):
        self.reads.append((remote, off, n))
        return self.files[remote][off:off + n]


class Importer:
    def __init__(self, remote=NEW_REMOTE):
        self.remote, self.calls = remote, []

    def import_nzb(self, raw, title):
        self.calls.append((raw, title))
        return self.remote


def ids(raw):
    return frozenset(raw.decode().split(","))


class W:
    pass


def world(tmp_path, monkeypatch, *, planned=b"p1,p2", planned_stat="ok", found=b"n1,n2",
          found_stat="ok", data=DATA, spawn_now=False):
    from offload import ops, state as st, substitute as sub
    monkeypatch.setattr(ops, "_fs_type", lambda p: "xfs")
    w = W()
    w.tmp = tmp_path
    for d in ("lib", "stubs", "man", "arch"):
        (tmp_path / d).mkdir()
    monkeypatch.setenv("TIERFS_STUB_ROOTS", str(tmp_path / "stubs"))
    w.db = st.open_db(str(tmp_path / "t.db"))
    w.lib = str(tmp_path / "lib" / "Movie.mkv")
    old = tmp_path / "stubs" / "aaaaaaaaaaaaaaaa.mkv"
    old.write_bytes(b"old")
    os.symlink(str(old), w.lib)
    nzbs = {"own.nzb": b"o1,o2"}
    if planned is not None:
        nzbs["plan.nzb"] = planned
    w.nzbs, w.stat = nzbs, {}
    if planned is not None:
        w.stat[planned] = planned_stat
    w.stat[found] = found_stat
    st.upsert(w.db, {"id": "aaaaaaaaaaaaaaaa", "lib_path": w.lib, "stub_path": str(old),
                     "state": "offloaded", "size": 1000, "nzb_path": "own.nzb",
                     "nzb_path2": "plan.nzb" if planned is not None else None,
                     "release_name": "Movie", "title": "Movie", "year": 2000, "kind": "movie"})
    w.row = st.get(w.db, "aaaaaaaaaaaaaaaa")
    w.reader, w.importer = Reader({NEW_REMOTE: data}), Importer()
    w.scored, w.bg, w.t = [], [], [1000.0]

    def read_nzb(p):
        return w.nzbs[p]

    def score(row, indexers, own_ids, stop_at=None, verify=None, max_gone=None):
        w.scored.append(frozenset(own_ids))
        if found is None:
            return {"candidate": None, "note": "no alternative release found", "unsure": False}
        v = verify(found)
        if v is None:
            return {"candidate": None, "note": "restore path unchecked", "unsure": True}
        if not v:
            return {"candidate": None, "note": "alternatives found but none can be restored",
                    "unsure": False}
        return {"candidate": {"title": "Movie.Other.Upload", "nzb": found}, "note": "1"}

    def archive(raw, title):
        p = str(tmp_path / "arch" / f"{title}.nzb.gz")
        w.nzbs[p] = raw
        return p

    w.deps = sub.Deps(
        indexers=object(), importer=w.importer, reader=w.reader,
        stat_raw=lambda raw: w.stat[raw], read_nzb=read_nzb, archive=archive, ids_of=ids,
        score=score, manifest_dir=str(tmp_path / "man"), tierfs_mount="",
        clock=lambda: w.t[0], spawn=(lambda f: f()) if spawn_now else w.bg.append)
    w.sub = sub
    w.st = st
    return w


def new_row(w):
    return w.st.by_path(w.db, w.lib)


def man(w, id):
    with open(os.path.join(str(w.tmp / "man"), f"{id}.json")) as f:
        return json.load(f)


def test_planned_alternative_goes_live_with_no_local_copy(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert r.ok
    assert w.scored == []  # the planned release was good: nothing was searched
    row = new_row(w)
    assert row["id"] != "aaaaaaaaaaaaaaaa" and row["nzb_path"] == "plan.nzb"
    assert row["state"] == "offloaded" and row["size"] == SIZE
    old = w.st.get(w.db, "aaaaaaaaaaaaaaaa")
    assert old["state"] == "failed" and old["restore_note"] == "restored from the restore path"
    assert old["lib_path"] != w.lib
    # the library name points at the new stub; its middle is a hole (no full copy)
    assert os.path.basename(os.readlink(w.lib)) == f"{row['id']}.mkv"
    stub = row["stub_path"]
    with open(stub, "rb") as f:
        assert f.read(1024) == DATA[:1024]
        f.seek(row["head_len"] + 5 * MIB)
        assert f.read(4096) == b"\0" * 4096
    assert os.stat(stub).st_blocks * 512 < SIZE
    m = man(w, row["id"])
    assert m["pending"] is True and "chunks_b3" not in m
    kinds = [e["kind"] for e in w.st.events(w.db, "aaaaaaaaaaaaaaaa")]
    assert "release_dead" in kinds and "restore_done" in kinds
    # the middle was not read by the build step (only head and tail)
    assert all(off < row["head_len"] or off >= SIZE - row["tail_len"]
               for _, off, _ in w.reader.reads)


def test_planned_dead_then_unplanned_found(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, planned_stat="missing")
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert r.ok and len(w.scored) == 1
    assert {"o1", "o2", "p1", "p2"} <= w.scored[0]  # not our upload, not the dead planned one
    row = new_row(w)
    assert row["nzb_path"].endswith("Movie.Other.Upload.nzb.gz")
    ev = [e for e in w.st.events(w.db, "aaaaaaaaaaaaaaaa") if e["kind"] == "release_dead"][0]
    assert ev["detail"]["source"] == "unplanned" and ev["detail"]["nzb_path2"] == "plan.nzb"
    assert w.importer.calls and w.importer.calls[0][0] == b"n1,n2"


def test_planned_file_gone_is_dead_too(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    del w.nzbs["plan.nzb"]
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    assert len(w.scored) == 1


def test_planned_sharing_ids_with_our_nzb_is_not_an_alternative(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, planned=b"o2,x9")
    w.stat[b"o2,x9"] = "ok"
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    assert len(w.scored) == 1  # searched: the planned one was the same upload


def test_releases_a_live_rebuild_gave_up_on_are_not_picked_again(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    res = w.sub.choose(w.db, w.row, w.deps, True, avoid=frozenset({"p1", "z9"}))
    assert res["ok"] and res["source"] == "unplanned"  # the planned one was tried live already
    assert {"title": "the planned alternative", "why": "tried live already"} in res["rejected"]
    assert len(w.scored) == 1 and {"o1", "o2", "p1", "p2", "z9"} <= w.scored[0]


@pytest.mark.parametrize("named,refused", [(2160, True), (720, True), (1080, False), (0, False), (480, False)])
def test_a_planned_alternative_named_another_resolution_is_not_imported(tmp_path, monkeypatch, named, refused):
    # 12-13 L smoke: the planned one was imported, then refused by same_cut ("another resolution"),
    # 11 s while a viewer waited; its names say so before any import
    import dataclasses
    w = world(tmp_path, monkeypatch, found=None)
    monkeypatch.setattr(w.sub, "nzb_named_resolution", lambda raw: named if raw == b"p1,p2" else 0)
    d = dataclasses.replace(w.deps, probe=lambda head: {})
    row = {**w.row, "release_name": "Movie.2000.1080p.BluRay"}
    res = w.sub.choose(w.db, row, d, True)
    no = {"title": "the planned alternative", "why": "another resolution by its name"}
    assert (no in res["rejected"]) is refused
    if refused:
        assert not res["ok"] and w.importer.calls == []
    else:
        assert w.importer.calls and w.importer.calls[0][0] == b"p1,p2"


@pytest.mark.parametrize("named,ours,other", [(2160, 1080, True), (1080, 2160, True), (720, 1080, True),
                                              (1080, 1080, False), (0, 1080, False), (2160, 0, False),
                                              (576, 1080, False), (1080, 480, False)])
def test_other_res_refuses_only_another_known_class(named, ours, other):
    from offload import substitute as sub
    assert sub._other_res(named, ours) is other


def test_none_found_leaves_everything_alone(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, planned_stat="missing", found=None)
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and "no usable release" in r.reason
    assert not w.importer.calls
    assert os.path.basename(os.readlink(w.lib)) == "aaaaaaaaaaaaaaaa.mkv"
    assert w.st.get(w.db, "aaaaaaaaaaaaaaaa")["state"] == "offloaded"
    assert os.listdir(str(tmp_path / "man")) == []


def test_found_but_not_all_segments_is_not_used(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, planned_stat="missing", found_stat="missing")
    assert not w.sub.substitute_release(w.db, w.row, w.deps).ok
    assert not w.importer.calls


@pytest.mark.parametrize("fault,durable", [("rar_unreadable", True), ("other", False), ("transport", False),
                                           ("cut", True), ("subs", False)])
def test_a_junk_or_other_cut_planned_alternative_is_not_imported_again(tmp_path, monkeypatch, fault, durable):
    # 12-19: planned alternatives whose rars AltMount cannot open (bad volume number: a junk upload) were imported
    # again on every swap try and stayed the row's restore path
    import dataclasses
    from offload import altmount as am
    w = world(tmp_path, monkeypatch, found=None)
    real = w.importer.import_nzb

    def imp(raw, title):
        if fault in ("rar_unreadable", "other"):
            w.importer.calls.append((raw, title))
            raise am.ImportFailed("altmount import failed", fault)
        if fault == "transport":
            w.importer.calls.append((raw, title))
            raise am.AltMountError("altmount trouble while importing")
        return real(raw, title)
    w.importer.import_nzb = imp
    monkeypatch.setattr(w.sub, "own_facts", lambda row, d: {"duration_s": 6000.0})
    why = {"cut": "another cut: its run time differs by 1000 s",
           "subs": "fewer subtitle tracks, or lacks a language ours has"}.get(fault)
    monkeypatch.setattr(w.sub, "same_cut", lambda own, new, d, **k: why)
    d = dataclasses.replace(w.deps, probe=lambda head: {"duration_s": 5000.0})
    assert not w.sub.choose(w.db, w.row, d, True)["ok"]
    assert (w.sub.bad_releases(w.db, w.row["id"]) == ["plan.nzb"]) is durable
    n = len(w.importer.calls)
    w.t[0] += 10 * 86400
    res = w.sub.choose(w.db, w.row, d, True)
    assert (len(w.importer.calls) == n) is durable  # a lasting refusal is not imported again
    assert ({"title": "the planned alternative", "why": "failed its proof before"} in res["rejected"]) is durable


def test_unchecked_planned_never_guesses(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, planned_stat="unchecked")
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and "could not be checked" in r.reason
    assert w.scored == [] and not w.importer.calls


def test_unchecked_candidate_never_guesses(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, planned_stat="missing", found_stat="unchecked")
    assert not w.sub.substitute_release(w.db, w.row, w.deps).ok
    assert not w.importer.calls


def test_search_error_leaves_the_player_alone(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, planned_stat="missing")

    def boom(*a, **k):
        raise RuntimeError("no indexer answered")
    w.deps.score = boom
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and "live search failed" in r.reason and not w.importer.calls


def test_a_miss_is_not_searched_again_soon(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, planned_stat="missing", found=None)
    w.sub.substitute_release(w.db, w.row, w.deps)
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert len(w.scored) == 1 and "not asking again" in r.reason
    w.t[0] += w.deps.cooldown_s + 1
    w.sub.substitute_release(w.db, w.row, w.deps)
    assert len(w.scored) == 2


def test_a_miss_that_skipped_releases_does_not_hold_back_a_whole_file_swap(tmp_path, monkeypatch):
    # 12-13 LT2: the rebuild's last pick skipped the two releases it gave up on and missed; the
    # background replace (no skips) was then refused as "found nothing recently"
    w = world(tmp_path, monkeypatch, planned_stat="missing", found=None)
    w.sub.choose(w.db, w.row, w.deps, True, avoid=frozenset({"n1"}))
    r = w.sub.choose(w.db, w.row, w.deps, True, avoid=frozenset({"n1"}))
    assert len(w.scored) == 1 and "not asking again" in r["reason"]  # skips keep their cooldown
    w.sub.substitute_release(w.db, w.row, w.deps)
    assert len(w.scored) == 2  # a search with no skips is asked


def test_dry_run_changes_nothing(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    r = w.sub.substitute_release(w.db, w.row, w.deps, apply=False)
    assert r.ok and r.dry_run and not w.importer.calls
    assert os.path.basename(os.readlink(w.lib)) == "aaaaaaaaaaaaaaaa.mkv"


def test_missing_segments_in_the_head_stop_before_any_change(tmp_path, monkeypatch):
    bad = bytearray(DATA)
    bad[2 * MIB:2 * MIB + 200 * KIB] = b"\0" * (200 * KIB)
    w = world(tmp_path, monkeypatch, data=bytes(bad))
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and "missing segments" in r.reason
    assert os.path.basename(os.readlink(w.lib)) == "aaaaaaaaaaaaaaaa.mkv"
    assert os.listdir(str(tmp_path / "man")) == []


def test_hash_build_writes_the_chunk_list_and_drops_pending(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    row = new_row(w)
    assert man(w, row["id"])["pending"] is True and len(w.bg) == 1
    w.bg[0]()
    m = man(w, row["id"])
    assert "pending" not in m
    blob = open(os.path.join(str(tmp_path / "man"), f"{row['id']}.chunks"), "rb").read()
    assert m["chunks_b3"] == blake3.blake3(blob).hexdigest()
    head, tail = row["head_len"], row["tail_len"]
    n = -(-(SIZE - tail - head) // (4 * MIB))
    assert len(blob) == 32 * n
    assert blob[:32] == blake3.blake3(DATA[head:head + 4 * MIB]).digest()


def test_hash_build_stops_on_a_zero_run_and_stays_pending(tmp_path, monkeypatch):
    bad = bytearray(DATA)
    bad[30 * MIB:30 * MIB + 200 * KIB] = b"\0" * (200 * KIB)  # in the middle
    w = world(tmp_path, monkeypatch, data=bytes(bad))
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    row = new_row(w)
    w.bg[0]()
    assert man(w, row["id"])["pending"] is True
    assert not os.path.exists(os.path.join(str(tmp_path / "man"), f"{row['id']}.chunks"))
    assert [e for e in w.st.events(w.db, row["id"]) if e["kind"] == "substitute_hash_failed"]


def test_hash_build_reads_a_chunk_again_after_a_dropped_stream(tmp_path, monkeypatch):
    # AltMount closed the stream early once, 10 GB in on the live run: the chunk is read again
    import http.client
    w = world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    row = new_row(w)
    monkeypatch.setattr(w.sub, "HASH_READ_PAUSES", (0.0, 0.0, 0.0))
    real, calls = w.deps.reader.read_range, []

    def flaky(*a):
        calls.append(a)
        if len(calls) == 3:
            raise http.client.IncompleteRead(b"x" * 10, 99)
        return real(*a)
    monkeypatch.setattr(w.deps.reader, "read_range", flaky)
    assert w.sub.hash_build(w.db, row["id"], w.deps) is True
    assert "pending" not in man(w, row["id"])
    assert not [e for e in w.st.events(w.db, row["id"]) if e["kind"] == "substitute_hash_failed"]


def test_hash_build_read_that_keeps_failing_is_a_fault_not_a_bad_release(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    row = new_row(w)
    monkeypatch.setattr(w.sub, "HASH_READ_PAUSES", (0.0, 0.0))

    def broken(*a):
        raise OSError("connection reset")
    monkeypatch.setattr(w.deps.reader, "read_range", broken)
    out = {}
    assert w.sub.hash_build(w.db, row["id"], w.deps, out=out) is False
    assert out["kind"] == "fault"
    assert man(w, row["id"])["pending"] is True


def test_hash_build_ends_at_once_when_the_process_is_stopping(tmp_path, monkeypatch):
    # a runner shutdown (SIGTERM) must not wait for a whole-file read through the mount
    w = world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    row = new_row(w)
    reads = []
    real = w.deps.reader.read_range
    monkeypatch.setattr(w.deps.reader, "read_range", lambda *a: reads.append(a) or real(*a))
    monkeypatch.setattr(w.sub, "STOP", threading.Event())
    w.sub.STOP.set()
    assert w.sub.hash_build(w.db, row["id"], w.deps) is False
    assert reads == [] and man(w, row["id"])["pending"] is True
    assert not [e for e in w.st.events(w.db, row["id"]) if e["kind"] == "substitute_hash_failed"]


def test_switch_happens_while_the_hash_is_still_being_built(tmp_path, monkeypatch):
    import test_auto_switch as A
    from offload import switch_live as sl
    monkeypatch.setattr(A, "NEW_SIZE", SIZE)
    monkeypatch.setattr(sl, "SCAN_POLL_S", 0.0)
    w = world(tmp_path, monkeypatch)
    fp = A.FakePlex(w.lib)
    seen = {}

    def mapper(t, old, new, od, nd):
        row = new_row(w)
        seen["pending"] = man(w, row["id"]).get("pending")
        seen["chunks"] = os.path.exists(os.path.join(str(tmp_path / "man"), f"{row['id']}.chunks"))
        return {"ok": True, "new_s": t + 3.0, "why": ""}

    clock = A.Clock()
    res = sl.auto_switch(w.db, w.row, fp.plex, apply=True, restore=w.sub.make_restore(w.deps),
                         search=True, tierfs_mount="/mnt/tfs", mapper=mapper,
                         sleep=clock.sleep, clock=clock.now, scan_timeout=20, confirm_timeout=6)
    assert res["outcome"] == "switched" and len(fp.sent("/player/playback/playMedia")) == 1
    assert seen == {"pending": True, "chunks": False}  # the player moved before any hash existed
    w.bg[0]()  # now the background read finishes
    assert "pending" not in man(w, new_row(w)["id"])


def test_auto_switch_with_nothing_found_alerts_and_leaves_the_player(tmp_path, monkeypatch):
    import test_auto_switch as A
    from offload import switch_live as sl
    w = world(tmp_path, monkeypatch, planned_stat="missing", found=None)
    fp = A.FakePlex(w.lib)
    clock = A.Clock()
    res = sl.auto_switch(w.db, w.row, fp.plex, apply=True, restore=w.sub.make_restore(w.deps),
                         search=True, tierfs_mount="/mnt/tfs", mapper=A.ok_map,
                         sleep=clock.sleep, clock=clock.now, scan_timeout=20, confirm_timeout=6)
    assert res["outcome"] == "no_restore_path"
    assert not fp.sent("/player/playback/playMedia") and not w.importer.calls


def test_hash_build_stops_when_its_row_is_retired_midway(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    monkeypatch.setattr(w.sub, "HASH_RECHECK_CHUNKS", 1)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    row = new_row(w)
    real, before = w.reader.read_range, len(w.reader.reads)

    def read_then_retire(remote, off, n):
        with w.db:
            w.db.execute("UPDATE files SET state='failed' WHERE id=?", (row["id"],))
        return real(remote, off, n)

    w.reader.read_range = read_then_retire
    w.bg[0]()
    assert len(w.reader.reads) - before == 1  # one chunk, then the recheck stops it
    assert man(w, row["id"])["pending"] is True
    assert not os.path.exists(os.path.join(str(tmp_path / "man"), f"{row['id']}.chunks"))


def test_hash_build_of_a_row_retired_after_its_last_read_writes_no_hash(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    row = new_row(w)
    real, end = w.reader.read_range, row["size"] - row["tail_len"]

    def retire_at_the_end(remote, off, n):
        if off + n >= end:
            with w.db:
                w.db.execute("UPDATE files SET state='failed' WHERE id=?", (row["id"],))
        return real(remote, off, n)

    w.reader.read_range = retire_at_the_end
    w.bg[0]()
    assert w.st.get(w.db, row["id"])["sha256"] == row["sha256"]
    assert man(w, row["id"])["pending"] is True
    assert [e for e in w.st.events(w.db, row["id"]) if e["kind"] == "substitute_hash_failed"]


@pytest.mark.parametrize("play_ms,want", [(None, 0.20), (7200 * 1000, 1 / 6), (1500 * 1000, 0.20)])
def test_a_swap_head_head_is_the_smaller_of_twenty_minutes_and_twenty_percent(tmp_path, monkeypatch, play_ms, want):
    from offload import ops
    w = world(tmp_path, monkeypatch)
    w.st.upsert(w.db, {"id": "aaaaaaaaaaaaaaaa", "play_ms": play_ms})
    seen = []
    real = ops.plan_layout
    monkeypatch.setattr(ops, "plan_layout", lambda lib, size, frac=0.20: seen.append(frac) or real(lib, size, frac))
    assert w.sub.substitute_release(w.db, w.st.get(w.db, "aaaaaaaaaaaaaaaa"), w.deps).ok
    assert seen == [pytest.approx(want)]


def test_a_runner_stop_during_the_fetch_rolls_back_and_defers(tmp_path, monkeypatch):
    # 12-13..12-20: row 6290d514's swap was killed 13 times mid-fetch by the supervisor after a stop;
    # a stop now ends the fetch at the next piece, rolls back, and is a deferral (no try, no bad release)
    w = world(tmp_path, monkeypatch)
    monkeypatch.setattr(w.sub, "STOP", threading.Event())
    monkeypatch.setattr(w.sub.ops, "CHUNK", MIB)
    real, writes = w.sub._pwrite_all, []

    def pwrite(*a):
        writes.append(a)
        w.sub.STOP.set()
        return real(*a)
    monkeypatch.setattr(w.sub, "_pwrite_all", pwrite)
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok and r.reason == w.sub.STOPPED
    assert len(writes) == 1  # ended at the next piece
    assert os.path.basename(os.readlink(w.lib)) == "aaaaaaaaaaaaaaaa.mkv"
    assert w.sub.journal_all(w.db) == {} and w.sub.bad_releases(w.db, w.row["id"]) == []
    assert w.sub._deferred(w.db, w.row["id"], w.deps) == w.sub.STOPPED


@pytest.mark.parametrize("new,ext,why", [
    ({"vcodec": "h264", "bit_depth": 10, "hdr": []}, ".mkv", "video codec h264"),
    ({"vcodec": "hevc", "bit_depth": 8, "hdr": []}, ".mkv", "bit depth 8"),
    ({"vcodec": "hevc", "bit_depth": 10, "hdr": ["pq"]}, ".mkv", "HDR"),
    ({"vcodec": "hevc", "bit_depth": 10, "hdr": []}, ".mp4", "container"),
    ({"vcodec": "hevc", "bit_depth": 10, "hdr": []}, ".MKV", None),
])
def test_class_kept(new, ext, why):
    from offload import substitute as sub
    own = {"vcodec": "hevc", "bit_depth": 10, "hdr": []}
    no = sub.class_kept(own, new, ".mkv", ext)
    assert (no is None) if why is None else (why in no and no.startswith(sub.DURABLE_REFUSALS))


def test_class_kept_holds_nothing_unknown_to_account():
    from offload import substitute as sub
    own = {"vcodec": None, "bit_depth": None, "hdr": None}
    assert sub.class_kept(own, {"vcodec": "h264", "bit_depth": 8, "hdr": ["pq"]}, ".mkv", ".mkv") is None


@pytest.mark.parametrize("donor,vcodec,bits,taken", [(False, "h264", 8, False), (False, "hevc", 10, True),
                                                      (True, "h264", 8, True)])
def test_a_release_must_be_our_format_class_unless_it_is_a_donor(tmp_path, monkeypatch, donor, vcodec, bits, taken):
    import dataclasses
    w = world(tmp_path, monkeypatch, found=None)
    monkeypatch.setattr(w.sub, "own_facts", lambda row, d: {"vcodec": "hevc", "bit_depth": 10, "hdr": []})
    monkeypatch.setattr(w.sub, "same_cut", lambda *a, **k: None)
    d = dataclasses.replace(w.deps, donor=donor,
                            probe=lambda head: {"vcodec": vcodec, "bit_depth": bits, "hdr": []})
    res = w.sub.choose(w.db, w.row, d, True)
    assert res["ok"] is taken
    if not taken:
        assert w.sub.bad_releases(w.db, w.row["id"]) == ["plan.nzb"]


@pytest.mark.parametrize("fact,ours,theirs", [("cc", False, True), ("interlaced", False, True),
                                              ("vstreams", 1, 2), ("height", 1080, 2160)])
def test_class_kept_each_new_fact(fact, ours, theirs):
    from offload import substitute as sub
    own = {"vcodec": "hevc", "bit_depth": 10, "hdr": [], fact: ours}
    assert sub.class_kept(own, {**own, fact: ours}, ".mkv", ".mkv") is None
    no = sub.class_kept(own, {**own, fact: theirs}, ".mkv", ".mkv")
    assert no and no.startswith(sub.DURABLE_REFUSALS)
    assert sub.class_kept({**own, "height": 1080}, {**own, "height": 800}, ".mkv", ".mkv") is None  # same class


def _probed_swap(tmp_path, monkeypatch, probe_set=True, bad_head=False):
    # 12-22 Grey's S14E08: the probed head was fine, the bytes written to the stub were not
    import dataclasses
    w = world(tmp_path, monkeypatch, found=None)
    w.st.upsert(w.db, {"id": w.row["id"], "play_ms": 100000})
    w.row = w.st.get(w.db, w.row["id"])
    monkeypatch.setattr(w.sub, "own_facts", lambda row, d: {"duration_s": 100.0})
    monkeypatch.setattr(w.sub, "same_cut", lambda own, new, d, **k: None if new["duration_s"] == 100.0
                        else f"another cut: its run time differs by {int(abs(100 - new['duration_s']))} s")
    first = []

    def read_range(remote, off, n):
        data = DATA[off:off + n]
        if off == 0 and bad_head:
            if first:
                return b"X" * len(data)
            first.append(1)
        return data
    w.reader.read_range = read_range
    probe = (lambda head: {"duration_s": 100.0 if head[:1] == DATA[:1] else 5.0}) if probe_set else None
    return w, dataclasses.replace(w.deps, probe=probe)


def test_a_swap_whose_written_head_is_not_the_probed_one_is_refused(tmp_path, monkeypatch):
    w, d = _probed_swap(tmp_path, monkeypatch, bad_head=True)
    r = w.sub.substitute_release(w.db, w.row, d)
    assert not r.ok and "not what was probed" in r.reason and "run time" in r.reason
    assert os.path.basename(os.readlink(w.lib)) == "aaaaaaaaaaaaaaaa.mkv"
    assert w.sub.journal_all(w.db) == {} and os.listdir(w.tmp / "stubs") == ["aaaaaaaaaaaaaaaa.mkv"]
    assert w.sub.bad_releases(w.db, w.row["id"]) == ["plan.nzb"]


@pytest.mark.parametrize("probe_set", [True, False])
def test_a_swap_with_a_matching_written_head_or_no_probe_goes_through(tmp_path, monkeypatch, probe_set):
    w, d = _probed_swap(tmp_path, monkeypatch, probe_set=probe_set)
    r = w.sub.substitute_release(w.db, w.row, d)
    assert r.ok, r.reason
    assert os.path.basename(os.readlink(w.lib)) != "aaaaaaaaaaaaaaaa.mkv"


def _probe_raising_on_written_head(exc):
    calls = []

    def probe(head):
        calls.append(1)
        if len(calls) > 1:  # the first call is _accept's, on the remote head
            raise exc
        return {"duration_s": 100.0}
    return probe


@pytest.mark.parametrize("exc,bad", [(ValueError("junk"), True), (subprocess.TimeoutExpired("ffmpeg", 1), False),
                                     (OSError(12, "no memory"), False)])
def test_a_probe_that_raises_on_the_written_head_marks_only_a_bytes_fault_bad(tmp_path, monkeypatch, exc, bad):
    import dataclasses
    w, d = _probed_swap(tmp_path, monkeypatch)
    d = dataclasses.replace(d, probe=_probe_raising_on_written_head(exc))
    r = w.sub.substitute_release(w.db, w.row, d)
    assert not r.ok and type(exc).__name__ in r.reason
    assert w.sub.bad_releases(w.db, w.row["id"]) == (["plan.nzb"] if bad else [])
    assert os.path.basename(os.readlink(w.lib)) == "aaaaaaaaaaaaaaaa.mkv"


@pytest.mark.parametrize("exc,bad", [(ValueError("junk"), True), (OSError(12, "no memory"), False)])
def test_a_probe_that_raises_on_the_remote_head_marks_only_a_bytes_fault_bad(tmp_path, monkeypatch, exc, bad):
    import dataclasses
    w, d = _probed_swap(tmp_path, monkeypatch)

    def probe(head):
        raise exc
    r = w.sub.substitute_release(w.db, w.row, dataclasses.replace(d, probe=probe))
    assert not r.ok
    assert w.sub.bad_releases(w.db, w.row["id"]) == (["plan.nzb"] if bad else [])


def test_a_torrent_only_row_gets_a_donor_and_a_usenet_row_with_an_unreadable_nzb_does_not(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    res = w.sub.choose(w.db, {**w.row, "nzb_path": None, "remote_path": "/torrent/abc"}, w.deps, True)
    assert res["ok"] and res["source"] == "planned"  # no message-ids of its own to keep clear of
    res = w.sub.choose(w.db, {**w.row, "nzb_path": None, "remote_path": "/r/Movie.mkv"}, w.deps, True)
    assert not res["ok"] and "own NZB" in res["reason"]


def test_a_hash_build_reads_under_the_limit_of_what_nobody_watches(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    asked = []
    monkeypatch.setattr(w.sub.pacing, "ask", lambda n, watched=False: asked.append((n, watched)))
    w.bg[0]()
    assert asked and all(not wt for _, wt in asked)
    assert sum(n for n, _ in asked) >= SIZE - new_row(w)["head_len"] - new_row(w)["tail_len"]


def test_the_import_of_a_proof_waits_for_whoever_watches_and_that_of_a_swap_does_not(tmp_path, monkeypatch):
    import dataclasses
    w = world(tmp_path, monkeypatch, found=None)
    d = dataclasses.replace(w.deps, probe=lambda head: {})
    log = []
    monkeypatch.setattr(w.sub.pacing, "give_way", lambda: log.append(len(w.importer.calls)))
    w.sub.choose(w.db, w.row, d, True)
    assert log == [] and len(w.importer.calls) == 1
    with w.sub.nntp_stat.later():
        w.sub.choose(w.db, w.row, d, True)
    assert log == [1] and len(w.importer.calls) == 2  # before the import
