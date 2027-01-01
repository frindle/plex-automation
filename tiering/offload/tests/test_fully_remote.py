"""Fully remote files (TIERING_FULLY_REMOTE): which uploads count as one of the three copies, and who goes remote."""
import dataclasses
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_shorten as SH  # noqa: E402
import test_shortstart as SS  # noqa: E402
import test_usenet_read as TU  # noqa: E402
from test_ops import ID  # noqa: E402
from tiering.offload import backups, nntp_stat, ops, runner, shortstart, usenet_read  # noqa: E402
from tiering.offload import state as st  # noqa: E402

srv, rig = TU.srv, SS.rig
DATA = bytes(range(256)) * 40
GOOD = {"ok": True, "crc": True, "ts": 1.0}


@pytest.mark.parametrize("name, ids, why", [
    ("a.mkv yEnc (1/3)", ["a", "b", "c"], ""),
    ("[01/40] a.mkv", ["a", "b", "c"], ""),  # no count of parts: the numbers alone tell
    ("a.mkv yEnc (1/4)", ["a", "b", "c"], "names 3 of a file's 4 parts"),
])
def test_an_nzb_must_name_every_part_its_subject_counts(name, ids, why):
    got = usenet_read.nzb_gap(TU.nzb_of((name, ids, 10), ("a.vol0+1.par2 (1/9)", ["p"], 10)))
    assert got == "" if not why else why in got


def test_a_hole_in_the_numbers_is_a_gap():
    raw = TU.nzb_of(("a.r00", ["a", "b", "c"], 10), ("a.r01", ["d", "e"], 10)).replace(b'number="2">e', b'number="3">e')
    assert "leaves out" in usenet_read.nzb_gap(raw) and "cannot be read" in usenet_read.nzb_gap(b"junk")


@pytest.mark.parametrize("case", ["whole", "damaged", "gone", "away"])
def test_each_provider_is_made_to_send_articles_with_the_right_checksum(srv, case):
    ids = [f"m{k}" for k in range(6)]
    TU.post(srv, DATA, ids)
    other = TU.FakeNntp([])
    try:
        TU.post(other, DATA, ids)
        if case == "damaged":
            for m in ids:
                other.bodies[m] = [b[:-1] + b"!" if not b.startswith(b"=y") else b for b in other.bodies[m]]
        if case == "gone":
            other.bodies.clear()
        cfgs = [srv.cfg(), other.cfg()]
        raw = TU.nzb_of(("a.mkv (1/6)", ids, len(DATA) // 6))
        if case == "away":
            other.close()
            with pytest.raises(usenet_read.CannotTell):  # no verdict on the copy
                usenet_read.spot_check(raw, cfgs)
            return
        got = usenet_read.spot_check(raw, cfgs)
        assert (got == "") is (case == "whole") and {"damaged": "damaged", "gone": "lacks"}.get(case, "") in got
    finally:
        other.close()


def test_a_copy_lacks_an_article_when_only_one_provider_has_it(srv, tmp_path):
    other = TU.FakeNntp([])
    try:
        for s, ids in ((srv, ["a", "b"]), (other, ["a"])):
            s.ids.update(ids)
        p = tmp_path / "x.nzb"
        p.write_bytes(TU.nzb_of(("a.mkv", ["a", "b"], 10)))
        c = nntp_stat.Checker(srv.cfg(), other.cfg())
        assert not c(str(p))["missing"] and not c.whole_on_each(str(p))
        other.ids.add("b")
        assert c.whole_on_each(str(p))
        c.close()
    finally:
        other.close()


# ---- the gate

def _nzb(*ids, name="a.mkv"):
    return TU.nzb_of((name, list(ids), 10))


@pytest.fixture
def three(rig, monkeypatch):
    """a row with its own upload and two proven backups, all whole"""
    rig.nzb = {"/n/own.nzb": _nzb("o1", "o2"), "/n/b.nzb": _nzb("b1", "b2"), "/n/c.nzb": _nzb("c1", "c2"),
               "/n/twin.nzb": _nzb("t1", "t2")}
    rig.bad = set()
    monkeypatch.setattr(ops, "_read_restore_nzb", lambda p: rig.nzb[p])
    rig.r.deps = dataclasses.replace(rig.r.deps, stat_both=lambda p: rig.stats.append(p) or p not in rig.bad)
    rig.r.cfg = dataclasses.replace(rig.r.cfg, fully_remote=True, short_start_s=0.0)
    _list(rig, GOOD, GOOD)
    return rig


def _list(rig, *proofs):
    backups.save(rig.db, st.get(rig.db, ID), [{**backups.new_entry(p), "proven": pr}
                                              for p, pr in zip(("/n/b.nzb", "/n/c.nzb"), proofs)])


@pytest.mark.parametrize("kind", ["movie", "episode"])
def test_a_file_with_three_whole_copies_keeps_a_few_mb_watched_or_not(three, kind):
    st.upsert(three.db, {"id": ID, "kind": kind})
    st.merge_last_plays(three.db, {"1": three.r.clock()})  # who keeps what is the keep rule's to say
    head = st.get(three.db, ID)["head_len"]
    r = three.r._shorten(three.db, ID, True, 0.0)
    assert r.ok, r
    SH.assert_short(three, head)
    assert three.stats == ["/n/own.nzb", "/n/b.nzb", "/n/c.nzb"]  # each once, though asked again before the punch


@pytest.mark.parametrize("change, why", [
    (lambda e: _list(e, GOOD), "2 of 3 copies"),
    (lambda e: _list(e, GOOD, None), "2 of 3 copies"),
    (lambda e: _list(e, GOOD, {"ok": False}), "2 of 3 copies"),
    (lambda e: _list(e, GOOD, {"ok": True}), "2 of 3 copies"),  # proven before its checksums were asked for
    (lambda e: e.bad.add("/n/c.nzb"), "2 of 3 copies"),
    (lambda e: e.bad.add("/n/own.nzb"), "its own upload: not every article"),
    (lambda e: e.nzb.update({"/n/own.nzb": _nzb("o1", name="a (1/2)")}), "its own upload: the NZB names"),
    (lambda e: e.nzb.update({"/n/c.nzb": _nzb("c1", "b2")}), "2 of 3 copies"),  # an article of the other backup: one upload
    (lambda e: e.nzb.pop("/n/c.nzb"), "2 of 3 copies"),
    (lambda e: setattr(e.r.deps, "stat_both", None), "no provider"),
    (lambda e: e.r.promote_running.add(ID), "under way"),
])
def test_with_less_than_three_the_file_keeps_its_head(three, change, why):
    change(three)
    before = SH.facts(three)
    r = three.r._shorten(three.db, ID, True, 0.0)
    assert not r.ok and why in r.reason, r
    assert SH.facts(three) == before


def test_a_provider_that_does_not_answer_is_no_whole_copy(three):
    def away(p):
        raise nntp_stat.NntpUnavailable("network", "x")
    three.r.deps = dataclasses.replace(three.r.deps, stat_both=away)
    assert "its own upload" in three.r._shorten(three.db, ID, True, 0.0).reason


def test_an_identical_twin_counts_first(three):
    st.upsert(three.db, {"id": ID, "twin_nzb_path": "/n/twin.nzb"})
    _list(three, GOOD, None)
    assert shortstart.others(three.db, st.get(three.db, ID)) == ["/n/twin.nzb", "/n/b.nzb"]
    assert three.r._shorten(three.db, ID, True, 0.0).ok


def test_the_night_takes_movies_first_then_episodes_and_only_files_with_three_copies(tmp_path, monkeypatch):
    w = SS._nights(tmp_path, monkeypatch, n=5, fully_remote=True, short_per_night=1)
    w.cfg = w.runner.cfg = dataclasses.replace(w.runner.cfg, short_start_s=0.0)
    w.runner.deps = dataclasses.replace(w.runner.deps, stat_both=lambda p: True)
    w.state.rows["m5"]["kind"] = "episode"
    from offload import shortstart as own
    monkeypatch.setattr(own, "others", lambda db, r: ["x"] * (1 if r["id"] == "m4" else 2))
    seen = []
    monkeypatch.setattr(SS.oops, "shorten", lambda db, id, man, **kw: seen.append((id, kw["head_min_s"])) or
                        SS.Res(True, "offloaded"))
    w.run()
    assert seen == [("m3", 0.0), ("m2", 0.0), ("m1", 0.0), ("m5", 0.0)]  # no count limit: the window ends it


def test_long_checks_end_before_the_movers_start():
    from datetime import datetime
    at = lambda h, m=0: datetime(2027, 1, 10, h, m).timestamp()  # noqa: E731
    assert runner.until_movers(at(23)) == 4 * 3600 and runner.until_movers(at(2, 30)) == 1800
    assert runner.until_movers(at(3)) == 24 * 3600


def test_the_setting_takes_the_place_of_the_short_start():
    c = runner.Config.from_env({"TIERING_DB": "/x", "TIERING_SHORT_START_S": "300", "TIERING_FULLY_REMOTE": "1"})
    assert c.fully_remote and c.short_start_s == 0.0
    c = runner.Config.from_env({"TIERING_DB": "/x", "TIERING_SHORT_START_S": "300"})
    assert not c.fully_remote and c.short_start_s == 300.0
