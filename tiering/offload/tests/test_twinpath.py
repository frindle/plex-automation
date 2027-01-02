"""A twin on the row's own AltMount path is no second copy (two uploads of one release name share one path)."""
import os
import sys
import threading

import pytest
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(__file__))
from tiering.offload import qualify, runner  # noqa: E402
from tiering.offload import state as st  # noqa: E402
from tiering.offload import substitute as sub  # noqa: E402

BODY = bytes(range(256)) * 8  # 2 KiB


def row(tmp_path, **kw):
    stub = tmp_path / "stub.mkv"
    with open(stub, "wb") as f:
        f.truncate(len(BODY) * 3)
        f.write(BODY)
        f.seek(len(BODY) * 3 - 512)
        f.write(BODY[-512:])
    return {"id": "r1", "kind": "movie", "state": "offloaded", "remote_path": "/own/x.mkv", "nzb_path": "own.nzb", "size": len(BODY) * 3,
            "head_len": len(BODY), "tail_len": 512, "stub_path": str(stub), "title": "T", "release_name": "T.2000",
            "twin_nzb_path": "twin.nzb", "twin_remote_path": "/own/x.mkv", **kw}


def test_a_twin_on_the_own_path_is_no_readable_twin():
    r = {"remote_path": "/own/x.mkv", "twin_nzb_path": "t.nzb", "twin_remote_path": "/own/x.mkv"}
    assert st.twins(r) == [(None, "t.nzb")] and st.twins_raw(r) == [("/own/x.mkv", "t.nzb")]
    assert sub.twin_on_own_path(r) and not sub.twin_on_own_path({**r, "twin_remote_path": "/t/x.mkv"})


class Importer:
    def __init__(self, path="/t/x.mkv.twin1/x.mkv"):
        self.names, self.path, self.removed = [], path, []

    def import_nzb(self, raw, name, want_size=None):
        self.names.append(name)
        return self.path

    def job_of(self, remote):
        return "j"

    def remove(self, job):
        self.removed.append(job)


class Reader:
    def __init__(self, data, size):
        self.data, self.n = data, size

    def size(self, p):
        return self.n

    def read_range(self, p, off, n):
        full = bytes(self.n)
        full = bytearray(full)
        full[:len(self.data)] = self.data
        full[self.n - 512:] = self.data[-512:]
        return bytes(full[off:off + n])


def world(tmp_path, data=BODY, n=None):
    import sqlite3
    db = st.open_db(str(tmp_path / "t.db"))
    r = row(tmp_path)
    imp = Importer()
    d = NS(importer=imp, reader=Reader(data, n or r["size"]), read_nzb=lambda p: b"nzb", clock=lambda: 1.0)
    return db, r, d, imp, sqlite3


def test_the_twin_is_imported_again_under_a_name_of_its_own_and_only_then_the_path_moves(tmp_path, monkeypatch):
    db, r, d, imp, _ = world(tmp_path)
    moved = []
    monkeypatch.setattr(st, "update_if", lambda db, id, state, **f: moved.append(f) or True)
    assert sub.twin_reimport(db, r, d) == "twin imported again"
    assert imp.names == [f"T.2000.twin-{qualify.content_key(b'nzb')[:8]}"] and moved[0]["twin_remote_path"] == "/t/x.mkv.twin1/x.mkv" and moved[0]["twin_nzb_path"] == "twin.nzb"


def test_a_twin_that_came_back_on_the_own_path_is_never_removed(tmp_path, monkeypatch):
    db, r, d, imp, _ = world(tmp_path)
    imp.path = r["remote_path"]  # AltMount answered with the row's own path
    monkeypatch.setattr(qualify, "_drop_import", lambda *a: (_ for _ in ()).throw(AssertionError("the row's own import stays")))
    assert "not imported again" in sub.twin_reimport(db, r, d)


def test_a_row_with_a_readable_twin_is_left_alone(tmp_path):
    db, r, d, imp, _ = world(tmp_path)
    assert sub.twin_reimport(db, {**r, "twin_remote_path": "/t/ok.mkv"}, d) == "" and imp.names == []


def test_the_twins_found_for_a_file_are_imported_under_names_of_their_own():
    src = open(os.path.join(os.path.dirname(__file__), "..", "qualify.py")).read()
    assert 'f"{name}.twin-{content_key(raw)[:8]}"' in src and "if uses_path and uses_path(path)" not in src  # one name per upload; the row's own paths are no reason to skip


def test_the_nightly_twin_imports_are_limited_movies_first_and_spare_a_watched_row_and_a_failed_one_goes_back(monkeypatch):
    calls, kv = [], {}
    monkeypatch.setattr(runner, "TWIN_FIX_NIGHT", 2)
    monkeypatch.setattr(sub, "twin_reimport", lambda db, r, d: calls.append(r["id"]) or (
        "twin imported again" if r["id"] == "m2" else "twin not imported again (ValueError)"))
    monkeypatch.setattr("tiering.offload.wiring.substitute_deps", lambda cfg, live=False: NS(importer=NS()))
    rows = [{"id": f"e{i}", "kind": "episode", "remote_path": "/p", "twin_remote_path": "/p", "twin_nzb_path": "n"} for i in range(3)] + [
        {"id": f"m{i}", "kind": "movie", "remote_path": "/q", "twin_remote_path": "/q", "twin_nzb_path": "n"} for i in range(4)]
    state = NS(kv_get=lambda db, k: kv.get(k), kv_set=lambda db, k, v: kv.update({k: v}))
    me = NS(deps=NS(page_start=1), cfg=NS(apply=True), clock=lambda: 1e8, stop=threading.Event(), state=state,
            _someone_watching=lambda r, now: r["id"] == "m0")
    runner.Runner._twin_night(me, None, rows, 1e9)
    assert calls == ["m1"] and "twin_tried:m1" in kv  # the two first are m0 (watched) and m1, which failed
    calls.clear()
    runner.Runner._twin_night(me, None, rows, 1e9)
    assert calls == ["m2"] and "twin_tried:m2" not in kv  # the one that failed waits 30 days; the rows behind it get their turn
    calls.clear()
    monkeypatch.setattr(sub, "twin_reimport", lambda db, r, d: calls.append(r["id"]) or "twin not imported again (ImportTimeout)")
    runner.Runner._twin_night(me, None, rows, 1e9)  # an outage is no judgment: nobody is marked
    assert calls and not [k for k in kv if k not in ("twin_tried:m1",)]
    monkeypatch.setattr(sub, "twin_reimport", lambda db, r, d: calls.append(r["id"]) or "twin not imported again (ImportFailed)")
    runner.Runner._twin_night(me, None, rows, 1e9)  # a failed try sets the row aside for 7 days, not 30
    assert kv[f"twin_tried:{calls[-1]}"] == 1e8 - 23 * 86400
    calls.clear()
    runner.Runner._twin_night(me, None, rows, 1e8 + 1700)
    assert calls == []  # half an hour before the end nothing is started


@pytest.mark.parametrize("case", ["size", "bytes"])
def test_a_twin_that_is_not_this_file_is_refused_for_good_and_counts_nowhere(tmp_path, monkeypatch, case):
    """Measured: the twin's file was 8,063 bytes shorter than the film; the shared path had hidden it."""
    db, r, d, imp, _ = world(tmp_path, data=BODY if case == "size" else b"\1" * len(BODY))
    if case == "size":
        d.reader = Reader(BODY, r["size"] - 8063)
    written, saved = [], []
    monkeypatch.setattr(st, "update_if", lambda db, id, state, **f: written.append(f) or True)
    monkeypatch.setattr(st, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(st, "kv_get", lambda db, k: None)
    kv = {}
    monkeypatch.setattr(st, "kv_set", lambda db, k, v: kv.update({k: v}))
    monkeypatch.setattr(sub.bk, "load", lambda db, row: [])
    monkeypatch.setattr(sub.bk, "save", lambda db, row, es, dead_add=(): saved.append(list(dead_add)))
    monkeypatch.setattr(qualify, "_drop_import", lambda importer, p, uses: importer.remove("j"))
    kv2 = {}
    monkeypatch.setattr(st, "kv_get", lambda db, k: kv2.get(k))
    monkeypatch.setattr(st, "kv_set", lambda db, k, v: (kv2.update({k: v}), kv.update({k: v})))
    monkeypatch.setattr(st, "kv_del", lambda db, k: kv2.pop(k, None))
    assert "asked again" in sub.twin_reimport(db, r, d) and written == [] and imp.removed == ["j"]  # one bad read is no verdict
    kv2["twin_doubt:r1"]["ts"] = -86400.0
    out = sub.twin_reimport(db, r, d)
    assert out.startswith("twin refused") and imp.removed == ["j", "j"]
    assert written[0]["twin_nzb_path"] is None and written[0]["twin_remote_path"] is None  # it leaves the row's twins
    assert saved == [["twin.nzb"]] and kv["twin_refused:r1"][0]["why"]  # and the backup list, with its reason
    assert not sub.twin_on_own_path({**r, "twin_nzb_path": None, "twin_remote_path": None})  # so it is not tried again


def test_a_twin_on_the_own_path_is_no_wanted_twin_copy_and_no_pair():
    r = {"remote_path": "/own/x.mkv", "twin_nzb_path": "t.nzb", "twin_remote_path": "/own/x.mkv"}
    assert st.twin_pairs(r) == [] and st.twin_pairs({**r, "twin_remote_path": "/t"}) == [("/t", "t.nzb")]


def test_the_second_look_of_the_same_night_does_not_refuse(tmp_path, monkeypatch):
    db, r, d, imp, _ = world(tmp_path, data=b"\1" * len(BODY))
    kv = {}
    monkeypatch.setattr(st, "kv_get", lambda db, k: kv.get(k))
    monkeypatch.setattr(st, "kv_set", lambda db, k, v: kv.update({k: v}))
    monkeypatch.setattr(qualify, "_drop_import", lambda *a: None)
    monkeypatch.setattr(st, "update_if", lambda *a, **k: (_ for _ in ()).throw(AssertionError("refused too early")))
    assert "asked again" in sub.twin_reimport(db, r, d) and "asked again" in sub.twin_reimport(db, r, d)


def test_a_row_with_an_own_path_twin_is_not_searched_for_another_twin(tmp_path):
    """Its way is the re-import of the archived twin; a search would store a second one that the next start wipes."""
    from tiering.offload import backups
    db = st.open_db(str(tmp_path / "w.db"))
    r = {"id": "r1", "remote_path": "/own/x.mkv", "twin_nzb_path": "t.nzb", "twin_remote_path": "/own/x.mkv", "nzb_path": "n"}
    assert not backups.wants_twin(db, r) and backups.wants_twin(db, {**r, "twin_nzb_path": None, "twin_remote_path": None})


def test_a_doubt_older_than_14_days_counts_as_none(tmp_path, monkeypatch):
    db, r, d, imp, _ = world(tmp_path, data=b"\1" * len(BODY))
    kv = {"twin_doubt:r1": {"nzb": "twin.nzb", "why": "x", "ts": 0.0}}
    monkeypatch.setattr(st, "kv_get", lambda db, k: kv.get(k))
    monkeypatch.setattr(st, "kv_set", lambda db, k, v: kv.update({k: v}))
    monkeypatch.setattr(qualify, "_drop_import", lambda *a: None)
    monkeypatch.setattr(st, "update_if", lambda *a, **k: (_ for _ in ()).throw(AssertionError("refused on a stale doubt")))
    d.clock = lambda: 15 * 86400.0
    assert "asked again" in sub.twin_reimport(db, r, d)
