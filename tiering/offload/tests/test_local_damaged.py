"""L itself is the damaged copy: its download zero-filled an article the upload still holds.

Seen live: a 20 GB try row failed the hash compare at 99.2%. Its CRC-checked upload parts held
data where the file on disk had a 114 KB run of zeros. Striking the listing would have thrown
away a good upload, and reading 20 GB every night would never change the answer."""
import json
import os

import pytest

from offload import runner as rn  # the copy Rig runs
from test_qualify import IDS, World
from test_runner_contract import Rig
from test_usenet_read import post
from tiering.offload import newznab as nz
from tiering.offload import qualify as q
from tiering.offload import state as st
from tiering.offload import usenet_read as ur


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.close()


def _no_strikes(monkeypatch):
    seen = []
    monkeypatch.setattr(nz.NewznabClient, "strike", lambda self, rel: seen.append(rel.guid))
    return seen


def _hole(world, at, n):
    """L loses n bytes at ``at`` to zeros; the upload and AltMount's copy keep them."""
    b = bytearray(world.content)
    b[at:at + n] = b"\0" * n
    world.lib.write_bytes(bytes(b))


def test_a_zeroed_hole_in_l_is_local_damaged_and_strikes_nothing(world, monkeypatch):
    post(world.prim, world.content, IDS)
    _hole(world, 20_000, 8192)
    seen = _no_strikes(monkeypatch)
    r = world.run()
    assert r.reasons == ["local_damaged"]
    h = r.steps["hash"]
    assert h["kind"] == "local_damaged" and h["usenet"] == "differ" and h["first_bad"] == 0
    assert seen == [] and "struck" not in h


def test_without_the_upload_the_same_bytes_every_read_still_put_the_hole_in_l(world, monkeypatch):
    _hole(world, 20_000, 8192)

    def no(self, off, n):
        raise ur.CannotTell("article not on the provider")
    monkeypatch.setattr(ur.UsenetFile, "read", no)
    seen = _no_strikes(monkeypatch)
    r = world.run()
    assert r.reasons == ["local_damaged"]
    assert r.steps["hash"]["usenet_why"] == "article not on the provider" and seen == []


def test_a_short_zero_run_is_not_enough_to_blame_l(world, monkeypatch):
    post(world.prim, world.content, IDS)
    _hole(world, 20_000, q.HOLE_MIN - 1)
    r = world.run()
    assert r.reasons == ["hash_mismatch"] and r.steps["hash"]["kind"] == "mismatch"


def test_an_upload_with_its_own_zeros_is_still_a_mismatch(world, monkeypatch):
    bad = bytearray(world.content)
    bad[20_000:20_000 + 8192] = b"\0" * 8192  # the upload, not L, has the hole
    post(world.prim, bytes(bad), IDS)
    world.dav.files[next(iter(world.dav.files))] = bytes(bad)
    r = world.run()
    assert r.reasons == ["hash_mismatch"] and r.steps["hash"]["kind"] == "mismatch"


def test_hole_in_l():
    a = bytes(range(1, 256)) * 64
    holed = a[:100] + b"\0" * 5000 + a[5100:]
    assert q.hole_in_l(holed, a)
    assert not q.hole_in_l(a, holed)  # the zeros are on the other side
    assert not q.hole_in_l(holed[:-1] + b"\1", a)  # one byte L holds that the upload does not
    assert not q.hole_in_l(holed, a[:-1])  # another length
    assert not q.hole_in_l(a, a)


def test_runner_alerts_once_and_leaves_a_damaged_l_alone_until_it_changes(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    try:
        row = {"id": "e" * 16, "state": "whole", "lib_path": str(tmp_path / "f.mkv"),
               "release_name": "X", "size": 5, "sha256": "x"}
        with open(row["lib_path"], "wb") as fh:
            fh.write(b"12345")
        st.upsert(rig.db, row)
        calls = []

        class Q:
            ok, reasons, fields = False, ["local_damaged"], {}
            steps = {"hash": {"ok": False, "kind": "local_damaged", "first_bad": 16384,
                              "usenet": "differ"}}
        rig.deps.qualify = lambda r: (calls.append(r["id"]), Q)[1]
        rig.runner.disk[row["id"]] = row["lib_path"]
        rig.runner.durations[row["id"]] = 2 * 3600 * 1000

        rig.runner._demote_one(rig.db, row["id"], rig.clock())
        rig.runner._demote_one(rig.db, row["id"], rig.clock())  # the next night
        assert len(calls) == 1  # the same damaged file is not read again
        alerts = [json.loads(x) for x in open(rig.cfg.alerts)]
        assert [a["kind"] for a in alerts] == ["local_file_damaged"]
        assert alerts[0]["first_bad"] == 16384 and alerts[0]["id"] == row["id"]
        assert [e["kind"] for e in st.events(rig.db, row["id"])].count("qualify_failed") == 1
        assert rig.runner._kv_get(rig.db, "local_damaged", {})[row["id"]]

        with open(row["lib_path"], "wb") as fh:  # a re-download replaced L
            fh.write(b"123456")
        os.utime(row["lib_path"], ns=(1, 1))
        rig.runner._demote_one(rig.db, row["id"], rig.clock())
        assert len(calls) == 2
    finally:
        rig.close()


def test_runner_does_not_search_again_every_night_for_a_row_with_no_exact_nzb(tmp_path, monkeypatch):
    """Seen live: a row the indexers had no exact NZB for failed qualify with no_exact_nzb. It
    kept no record, so every night's demote searched for it again."""
    rig = Rig(tmp_path, monkeypatch)
    try:
        row = {"id": "f" * 16, "state": "whole", "lib_path": str(tmp_path / "g.mkv"),
               "release_name": "X", "size": 5, "sha256": "x", "kind": "episode"}
        with open(row["lib_path"], "wb") as fh:
            fh.write(b"12345")
        st.upsert(rig.db, row)
        calls, replaced = [], []
        rig.runner._replace_on, rig.runner._spawn = (lambda: True), (lambda fn: fn())
        rig.runner._replace_one = lambda id, why: replaced.append(why)

        class Q:
            ok, reasons, fields = False, ["no_exact_nzb"], {}
            steps = {"nzb": {"ok": False}}
        rig.deps.qualify = lambda r: (calls.append(r["id"]), Q)[1]
        rig.runner.disk[row["id"]] = row["lib_path"]
        rig.runner.durations[row["id"]] = 2 * 3600 * 1000
        day = 86400.0

        rig.runner._demote_one(rig.db, row["id"], rig.clock())
        rig.runner._demote_one(rig.db, row["id"], rig.clock() + day)  # the next night
        assert len(calls) == 1 and replaced == ["no_exact_nzb"]
        assert rig.runner._kv_get(rig.db, "nzb_miss", {})[row["id"]]
        assert [e["kind"] for e in st.events(rig.db, row["id"])].count("qualify_failed") == 1

        rig.runner._demote_one(rig.db, row["id"], rig.clock() + 8 * day)  # a week on: asked again
        assert len(calls) == 2
    finally:
        rig.close()


def _miss_rig(tmp_path, monkeypatch, reasons, steps=None):
    rig = Rig(tmp_path, monkeypatch)
    row = {"id": "e" * 16, "state": "whole", "lib_path": str(tmp_path / "h.mkv"),
           "release_name": "X", "size": 5, "sha256": "x"}
    with open(row["lib_path"], "wb") as fh:
        fh.write(b"12345")
    st.upsert(rig.db, row)
    calls = []

    class Q:
        ok, fields = False, {}
        steps = {"restore": {"ok": False}}
    Q.reasons = reasons
    Q.steps = steps or Q.steps
    rig.deps.qualify = lambda r: (calls.append(r["id"]), Q)[1]
    rig.runner.disk[row["id"]] = row["lib_path"]
    rig.runner.durations[row["id"]] = 2 * 3600 * 1000
    return rig, row["id"], calls


def test_runner_does_not_qualify_again_every_night_for_a_row_with_no_restore_path(tmp_path, monkeypatch):
    rig, id, calls = _miss_rig(tmp_path, monkeypatch, ["no_restore_path"])
    try:
        day = 86400.0
        rig.runner._demote_one(rig.db, id, rig.clock())
        rig.runner._demote_one(rig.db, id, rig.clock() + day)  # the next night
        assert len(calls) == 1
        assert rig.runner._kv_get(rig.db, "restore_miss", {})[id]
        rig.runner._demote_one(rig.db, id, rig.clock() + 8 * day)  # a week on: asked again
        assert len(calls) == 2
    finally:
        rig.close()


def test_other_refusals_record_no_restore_miss(tmp_path, monkeypatch):
    for reasons in (["restore_check_unsure"], ["no_exact_nzb"], ["no_restore_path", "x"]):
        rig, id, calls = _miss_rig(tmp_path, monkeypatch, reasons)
        try:
            rig.runner._demote_one(rig.db, id, rig.clock())
            assert calls == [id] and not rig.runner.restore_miss
            assert not rig.runner._kv_get(rig.db, "restore_miss", {})
        finally:
            rig.close()


PAR2_NO = {"hash": {"ok": False, "path": "full", "why": "no match: first 16 KiB differ"}}


@pytest.mark.parametrize("why", ["no match: first 16 KiB differ", "no match, not a stored rar set: rar not stored",
                                 "ambiguous: several descriptions of this length",
                                 "par2 mismatch",  # each try reads the whole of L, the largest rows first
                                 "par2 not fetched: no par2"])
def test_runner_does_not_qualify_again_every_night_for_a_row_its_par2_cannot_prove(tmp_path, monkeypatch, why):
    rig, id, calls = _miss_rig(tmp_path, monkeypatch, ["par2_unproven"], {"hash": {"ok": False, "why": why}})
    try:
        day = 86400.0
        rig.runner._demote_one(rig.db, id, rig.clock())
        rig.runner._demote_one(rig.db, id, rig.clock() + day)  # the next night
        assert len(calls) == 1
        rig.runner.par2_miss, rig.runner._loaded = {}, False  # a restart
        rig.runner._load_persisted(rig.db)
        rig.runner._demote_one(rig.db, id, rig.clock() + 2 * day)
        assert len(calls) == 1
        rig.runner._demote_one(rig.db, id, rig.clock() + 8 * day)  # a week on: asked again
        assert len(calls) == 2
        monkeypatch.setattr(rn, "PAR2_PROOF", rn.PAR2_PROOF + 1)  # a proof that reads more posts
        rig.runner._demote_one(rig.db, id, rig.clock() + 9 * day)
        assert len(calls) == 3
    finally:
        rig.close()


@pytest.mark.parametrize("what", ["new_file", "full_read"])
def test_a_par2_refusal_is_asked_again_as_soon_as_the_answer_may_differ(tmp_path, monkeypatch, what):
    rig, id, calls = _miss_rig(tmp_path, monkeypatch, ["par2_unproven"], PAR2_NO)
    try:
        rig.runner._demote_one(rig.db, id, rig.clock())
        if what == "new_file":  # L was replaced: another file, described by another PAR2
            with open(rig.runner.disk[id], "wb") as fh:
                fh.write(b"1234567")
        else:  # the whole upload may now be read back, which proves what the PAR2 cannot
            rig.runner.cfg.qualify_full_read = True
        rig.runner._demote_one(rig.db, id, rig.clock() + 86400.0)
        assert len(calls) == 2
    finally:
        rig.close()


@pytest.mark.parametrize("why", ["par2 not fetched: provider timeout", "par2 not fetched: unreachable",
                                 "no match, the post cannot be placed: no provider connection free", "switched off",
                                 "par2 unreadable: bad packet",
                                 # qualify's words when the rar set could not be read: a fault, not the set's layout
                                 "no match, not a stored rar set: provider network",
                                 "no match, not a stored rar set: no provider connection free",
                                 "no match, not a stored rar set: article not on any provider"])
def test_a_par2_refusal_that_says_nothing_of_the_file_is_not_remembered(tmp_path, monkeypatch, why):
    rig, id, calls = _miss_rig(tmp_path, monkeypatch, ["par2_unproven"], {"hash": {
        "ok": False, "path": "full", "why": why}})
    try:
        rig.runner._demote_one(rig.db, id, rig.clock())
        rig.runner._demote_one(rig.db, id, rig.clock() + 86400.0)
        assert len(calls) == 2 and not rig.runner._kv_get(rig.db, "par2_miss", {})
    finally:
        rig.close()
