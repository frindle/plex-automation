"""A twin on the row's own AltMount path is no second copy (two uploads of one release name share one path)."""
import os
import sys
import threading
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
    d = NS(importer=imp, reader=Reader(data, n or r["size"]), read_nzb=lambda p: b"nzb")
    return db, r, d, imp, sqlite3


def test_the_twin_is_imported_again_under_a_name_of_its_own_and_only_then_the_path_moves(tmp_path, monkeypatch):
    db, r, d, imp, _ = world(tmp_path)
    moved = []
    monkeypatch.setattr(st, "update_if", lambda db, id, state, **f: moved.append(f) or True)
    assert sub.twin_reimport(db, r, d) == "twin imported again"
    assert imp.names == ["T.2000.twin1"] and moved[0]["twin_remote_path"] == "/t/x.mkv.twin1/x.mkv" and moved[0]["twin_nzb_path"] == "twin.nzb"


def test_a_twin_of_other_bytes_is_dropped_and_the_path_stays(tmp_path, monkeypatch):
    db, r, d, imp, _ = world(tmp_path, data=b"\1" * len(BODY))
    monkeypatch.setattr(st, "update_if", lambda *a, **k: (_ for _ in ()).throw(AssertionError("the path must not move")))
    monkeypatch.setattr(qualify, "_drop_import", lambda importer, p, uses: importer.remove("j"))
    assert "not imported again" in sub.twin_reimport(db, r, d) and imp.removed == ["j"]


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
    assert 'f"{name}.twin{len(got) + 1}"' in src


def test_the_nightly_twin_imports_are_limited_movies_first_and_spare_a_watched_row(monkeypatch):
    calls = []
    monkeypatch.setattr(runner, "TWIN_FIX_NIGHT", 2)
    monkeypatch.setattr(sub, "twin_reimport", lambda db, r, d: calls.append(r["id"]) or "twin imported again")
    monkeypatch.setattr("tiering.offload.wiring.substitute_deps", lambda cfg, live=False: NS())
    rows = [{"id": f"e{i}", "kind": "episode", "remote_path": "/p", "twin_remote_path": "/p", "twin_nzb_path": "n"} for i in range(3)] + [
        {"id": f"m{i}", "kind": "movie", "remote_path": "/q", "twin_remote_path": "/q", "twin_nzb_path": "n"} for i in range(3)]
    me = NS(deps=NS(page_start=1), cfg=NS(apply=True), clock=lambda: 1.0, stop=threading.Event(),
            _someone_watching=lambda r, now: r["id"] == "m0")
    runner.Runner._twin_night(me, None, rows, 1e9)
    assert calls == ["m1"]  # the first two movies are the night's; one is watched
