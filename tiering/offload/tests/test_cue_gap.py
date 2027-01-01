"""cue_gap: the helper, the two manifests that carry it, and the runner's backfill of old manifests."""
import json
import os
import threading
from types import SimpleNamespace

import pytest

from tiering.offload import ops
from tiering.offload import runner as rn
from tiering.offload import stitch as sx
from tiering.offload.tests.test_ops import Env, _punch_supported
from tiering.offload.tests.test_stitch import make_mkv


def test_helper_on_a_whole_mkv_and_a_sparse_one(tmp_path):
    p = str(tmp_path / "a.mkv")
    seg0, rel = make_mkv(p, n_clusters=4)
    pos = [seg0 + r for r in rel]
    want = max([b - a for a, b in zip(pos, pos[1:])] + [pos[0] - 10])
    assert sx.cue_gap(p, 10) == want > 0
    # only head and tail written: the middle is zeros
    with open(p, "r+b") as f:
        f.seek(pos[1])
        f.write(b"\0" * (pos[-1] - pos[1]))
    assert sx.cue_gap(p, 10) == want


def test_helper_counts_the_gap_before_the_first_cue(tmp_path):
    p = str(tmp_path / "a.mkv")
    seg0, rel = make_mkv(p, n_clusters=2)
    assert sx.cue_gap(p, 0) == seg0 + rel[0]  # the head gap is the longest here


def test_no_cues_is_0_and_unreadable_is_none(tmp_path):
    p = str(tmp_path / "a.mkv")
    make_mkv(p, cues=False)
    assert sx.cue_gap(p, 0) == 0
    q = str(tmp_path / "b.mkv")
    with open(q, "wb") as f:
        f.write(os.urandom(4096))
    assert sx.cue_gap(q, 0) is None
    assert sx.cue_gap(str(tmp_path / "missing.mkv"), 0) is None


def test_keys_without_cues_or_without_an_index(tmp_path):
    p = str(tmp_path / "a.mkv")
    make_mkv(p, cues=False)
    assert sx.cue_keys(p, 0, 4096, os.path.getsize(p)) == {"cue_gap": 0, "cue_next": ""}
    assert sx.cue_keys(str(tmp_path / "missing.mkv"), 0, 4096, 9999) == {}


def test_offload_manifest_carries_the_key_when_known(tmp_path, monkeypatch):
    if not _punch_supported():
        pytest.skip("no PUNCH_HOLE")
    monkeypatch.setattr(ops, "_sleep", lambda s: None)
    monkeypatch.setattr(sx, "cue_keys", lambda stub, head, chunk, end: {"cue_gap": 1234, "cue_next": "AQI="})
    e = Env(tmp_path)
    assert e.offload().ok
    man = json.load(open(e.manifest))
    assert (man["cue_gap"], man["cue_next"]) == (1234, "AQI=")
    e.db.close()


def test_offload_manifest_omits_the_key_when_unknown(tmp_path, monkeypatch):
    if not _punch_supported():
        pytest.skip("no PUNCH_HOLE")
    monkeypatch.setattr(ops, "_sleep", lambda s: None)
    e = Env(tmp_path)  # random bytes: no layout
    assert e.offload().ok
    assert "cue_gap" not in json.load(open(e.manifest))
    e.db.close()


class Backfill:
    def __init__(self, tmp_path, monkeypatch, **cfg):
        self.dir = tmp_path
        self.gaps = {}
        monkeypatch.setattr(sx, "cue_keys", lambda stub, head, chunk, end: {"cue_gap": self.gaps.get(stub, 5), "cue_next": "AQI="})
        self.me = SimpleNamespace(cfg=SimpleNamespace(cue_gap_backfill=True, apply=True,
                                                      manifests=str(tmp_path), **cfg),
                                  cue_gap_unknown=set(), mu=threading.Lock(),
                                  promote_running=set(), demote_running=set())
        self.rows = []

    def add(self, id, state="offloaded", **man):
        ops.write_manifest(str(self.dir), {"v": 1, "id": id, "stub_path": f"/s/{id}", "head_len": 1, "tail_len": 1, "size": 99,
                                             "chunk_size": 8, **man})
        self.rows.append({"id": id, "state": state})

    def run(self):
        rn.Runner._cue_gap_backfill(self.me, self.rows)

    def man(self, id):
        return json.load(open(ops.manifest_path(str(self.dir), id)))


def test_backfill_writes_only_offloaded_settled_manifests_missing_the_key(tmp_path, monkeypatch):
    b = Backfill(tmp_path, monkeypatch)
    b.add("a")
    b.add("w", state="whole")
    b.add("p", pending=True)
    b.add("k", cue_gap=9, cue_next="")
    b.add("o", cue_gap=9)  # from before cue_next
    b.run()
    assert b.man("o")["cue_next"] == b.man("a")["cue_next"] == "AQI="
    assert b.man("a")["cue_gap"] == 5 and b.man("a")["head_len"] == 1
    assert "cue_gap" not in b.man("w") and "cue_gap" not in b.man("p") and b.man("k")["cue_gap"] == 9


def test_backfill_remembers_unknown_and_skips_a_manifest_changed_meanwhile(tmp_path, monkeypatch):
    b = Backfill(tmp_path, monkeypatch)
    calls = []
    real = sx.cue_keys

    def gap(stub, *a):
        calls.append(stub)
        if stub == "/s/u":
            return {}
        if stub == "/s/c" and "sha256" not in b.man("c"):  # the manifest is rewritten while the stub is read
            ops.write_manifest(str(tmp_path), {**b.man("c"), "sha256": "new"})
        return real(stub, *a)

    b.add("u")
    b.add("c")
    monkeypatch.setattr(sx, "cue_keys", gap)
    b.run()
    assert "cue_gap" not in b.man("u") and "cue_gap" not in b.man("c") and b.me.cue_gap_unknown == {"u"}
    b.run()
    assert calls.count("/s/u") == 1  # not retried
    assert b.man("c")["cue_gap"] == 5  # the next pass gets it


def test_backfill_cap_and_switch(tmp_path, monkeypatch):
    b = Backfill(tmp_path, monkeypatch)
    monkeypatch.setattr(rn, "CUE_GAP_BATCH", 2)
    for i in "abc":
        b.add(i)
    b.run()
    assert sum("cue_gap" in b.man(i) for i in "abc") == 2
    b.run()
    assert all("cue_gap" in b.man(i) for i in "abc")
    b.add("z")
    b.me.cfg.cue_gap_backfill = False
    b.run()
    assert "cue_gap" not in b.man("z")


def test_env_switch_defaults_on(tmp_path):
    base = {"TIERING_DB": str(tmp_path / "t.db")}
    assert rn.Config.from_env(base).cue_gap_backfill is True
    assert rn.Config.from_env({**base, "TIERING_CUE_GAP_BACKFILL": "0"}).cue_gap_backfill is False


def test_backfill_opens_a_manifest_with_nothing_to_add_once(tmp_path, monkeypatch):
    # the backfill runs at every pass over every offloaded row: one that has its gap, or is pending,
    # is not opened and parsed again until the file changes
    b = Backfill(tmp_path, monkeypatch)
    b.add("k", cue_gap=9, cue_next="")
    b.add("p", pending=True)
    b.run()
    opened = []
    real = json.load
    monkeypatch.setattr(json, "load", lambda f: (opened.append(f.name), real(f))[1])
    b.run()
    assert opened == []
    ops.write_manifest(str(tmp_path), {k: v for k, v in b.man("p").items() if k != "pending"})  # settled since
    b.run()
    assert b.man("p")["cue_gap"] == 5 and b.man("k")["cue_gap"] == 9


def test_backfill_leaves_a_row_being_promoted_and_lets_no_promote_start_in_its_write(tmp_path, monkeypatch):
    # a promote that ends between the check and the write removed the manifest: the write put it back
    b = Backfill(tmp_path, monkeypatch)
    b.add("a")
    b.me.promote_running.add("a")
    b.run()
    assert "cue_gap" not in b.man("a") and b.me.demote_running == set()
    b.me.promote_running.clear()
    marked = []
    real = ops.write_manifest
    monkeypatch.setattr(ops, "write_manifest", lambda d, m: (marked.append(set(b.me.demote_running)), real(d, m))[1])
    b.run()
    assert marked == [{"a"}] and b.me.demote_running == set() and b.man("a")["cue_gap"] == 5
