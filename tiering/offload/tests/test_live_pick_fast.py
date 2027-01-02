"""The live stitch's release pick is fast enough for a viewer who waits: a sampled article check,
more tries, and logs that say why it gave up."""
from __future__ import annotations

import pytest
from fakes_intake import FakeNewznab, make_nzb

from tiering.offload import newznab as nz
from tiering.offload import nntp_stat as ns
from tiering.offload import qualify as q


@pytest.fixture(autouse=True)
def no_prepared_release(monkeypatch):
    """these picks run on a fake database: no prepared alternative is waiting, and none is prepared for the next"""
    from tiering.offload import substitute as sub
    monkeypatch.setattr(sub, "take_warm", lambda *a, **k: None)
    monkeypatch.setattr(sub, "warm", lambda *a, **k: False)


class Chk:
    def __init__(self, lack=(), exc=None):
        self.lack, self.exc, self.asked = set(lack), exc, []

    def check_ids(self, ids):
        if self.exc:
            raise self.exc
        ids = list(ids)
        self.asked.append(ids)
        miss = [i for i in ids if i in self.lack]
        return {"total": len(ids), "missing": len(miss), "missing_ids": miss}

    def __call__(self, path):  # the full check: a live pick must never use it
        raise AssertionError("full STAT on a live pick")


IDS = [f"a{i}@x" for i in range(500)]


def test_a_sample_is_checked_not_every_article(tmp_path):
    c = Chk()
    assert q.stat_sample(make_nzb(IDS), [("p", c)], str(tmp_path), n=50) == "ok"
    assert len(c.asked) == 1 and len(c.asked[0]) == 50 and set(c.asked[0]) <= set(IDS)
    assert len(set(c.asked[0])) == 50


def test_a_short_run_of_lost_articles_is_always_in_the_sample(tmp_path):
    # 500 articles, 50 asked: every 10th from a random start, so any 10 lost in a row are hit
    for _ in range(40):
        assert q.stat_sample(make_nzb(IDS), [("p", Chk(lack=IDS[237:247]))], str(tmp_path), n=50) == "missing"


def test_a_small_nzb_is_checked_whole(tmp_path):
    c = Chk()
    assert q.stat_sample(make_nzb(IDS[:10]), [("p", c)], str(tmp_path), n=50) == "ok"
    assert sorted(c.asked[0]) == sorted(IDS[:10])


def test_a_missing_article_in_the_sample_is_missing(tmp_path):
    assert q.stat_sample(make_nzb(IDS), [("p", Chk(lack=IDS))], str(tmp_path), n=50) == "missing"


def test_each_provider_is_asked_and_the_first_lacking_one_decides(tmp_path):
    a, b = Chk(), Chk(lack=IDS)
    assert q.stat_sample(make_nzb(IDS), [("a", a), ("b", b)], str(tmp_path), n=20) == "missing"
    assert a.asked and b.asked


def test_a_provider_that_refuses_the_login_is_unchecked_and_not_remembered(tmp_path):
    # the caller keeps one ``dead`` for a whole promote: remembered, one refusal left every later pick unchecked
    dead = {}
    c = Chk(exc=ns.NntpUnavailable("auth"))
    assert q.stat_sample(make_nzb(IDS), [("p", c)], str(tmp_path), dead, n=20) == "unchecked"
    assert dead == {}
    assert q.stat_sample(make_nzb(IDS), [("p", Chk())], str(tmp_path), dead, n=20) == "ok"


def test_a_network_fault_is_unchecked_and_not_remembered(tmp_path):
    dead = {}
    c = Chk(exc=ns.NntpUnavailable("network"))
    assert q.stat_sample(make_nzb(IDS), [("p", c)], str(tmp_path), dead, n=20) == "unchecked"
    assert dead == {}


def test_not_an_nzb_or_an_empty_one_is_missing_and_leaves_no_temp_file(tmp_path):
    assert q.stat_sample(b"not xml <", [("p", Chk())], str(tmp_path)) == "missing"
    assert q.stat_sample(make_nzb([]), [("p", Chk())], str(tmp_path)) == "missing"
    assert list(tmp_path.iterdir()) == []


GB = 1_000_000_000
ROW = {"release_name": "Movie.2020.1080p.WEB-DL.H264-GRP", "title": "Movie", "year": 2020, "size": 4 * GB}


def test_the_note_names_both_dead_and_refused_alternatives():
    """The live pick of 12-12 said only "articles gone (1)": three refused imports were hidden."""
    s = FakeNewznab({"g0": {"title": "Movie.2020.1080p.WEB-DL.H264-AAA", "nzb": make_nzb(["m0@t"]), "size": 4 * GB},
                     "g1": {"title": "Movie.2020.1080p.WEB-DL.H264-BBB", "nzb": make_nzb(["m1@t"]), "size": 4 * GB}})
    ix = nz.NewznabClient([nz.Indexer("one", s.url, "nzkey")])
    try:
        sc = q.score_restore(ROW, ix, frozenset({"own@t"}), stop_at=1,
                             verify=lambda raw: b"m0@t" not in raw,
                             fit=q.Fit(accept=lambda rel, raw: "it cannot be imported or read (ImportFailed)"))
    finally:
        s.close()
    assert sc["count"] == 0
    assert "articles gone (1)" in sc["note"] and "same sound (1)" in sc["note"]


def test_a_live_pick_that_finds_nothing_says_why(monkeypatch, caplog, tmp_path):
    """12-12: the stitch gave up with "articles gone (1)" and nothing else; the refusals are now
    in its message and each release turned down is logged."""
    import logging
    from types import SimpleNamespace

    import pytest

    from tiering.offload import livestitch as ls
    from tiering.offload import runner as R
    from tiering.offload import state as st
    from tiering.offload import substitute as sub

    class DB:
        def close(self):
            pass

    rid = "abcdef0123456789"
    monkeypatch.setattr(st, "open_existing_db", lambda p: DB())
    monkeypatch.setattr(st, "get", lambda db, i: {"id": i})
    monkeypatch.setattr(sub, "choose", lambda db, row, d, apply, avoid=frozenset(): {
        "ok": False, "reason": "no usable release found: x",
        "why": {"articles gone": 1, "it cannot be imported or read (ImportFailed)": 3},
        "rejected": [{"title": "Rel-A", "why": "articles gone"}]})
    alerts = tmp_path / "alerts.jsonl"
    live = R.LiveStitch(SimpleNamespace(db="unused", alerts=str(alerts), alert_channel=None))
    live.d = SimpleNamespace()  # no clients built
    live.id, live.row = rid, {"id": rid}
    caplog.set_level(logging.INFO, logger="tiering.runner")
    with pytest.raises(ls.RescueError) as e:
        live.pick()
    assert "articles gone (1)" in str(e.value)
    assert "it cannot be imported or read (ImportFailed) (3)" in str(e.value)
    assert "not taken: Rel-A: articles gone" in caplog.text
    # 12-13: a pick alerts no more (it may start early, for a chunk that then reads right); the
    # rescue tells started() when it takes its first stretch (12-12, Penn: be told sooner)
    import json
    assert not alerts.exists() or alerts.read_text() == ""
    resc = live.make({"id": rid, "head_len": 0, "size": 10, "tail_len": 0}, str(tmp_path / "s.mkv"),
                     str(tmp_path / "s.fill"), 4, 1, None)
    assert resc._on_take == live.started
    resc._on_take()
    recs = [json.loads(x) for x in alerts.read_text().splitlines()]
    assert [(r["kind"], r["id"]) for r in recs] == [("live_rebuild_started", rid)]
    # the rebuild giving up is the second alert, with why
    resc._on_error(ls.RescueError("no release to rebuild from"))
    recs = [json.loads(x) for x in alerts.read_text().splitlines()]
    assert recs[-1]["kind"] == "live_rebuild_failed" and "no release" in recs[-1]["reason"]
    assert recs[-1]["releases"] == 1 and recs[-1]["tries"] == []


def test_a_release_the_rebuild_gave_up_on_is_not_picked_again(monkeypatch, tmp_path):
    """12-12 (Penn: we don't just give up): a stretch the first release cannot rebuild goes to the
    next one; the pick is told the message-ids of those tried, so the search skips them"""
    from types import SimpleNamespace

    from tiering.offload import runner as R
    from tiering.offload import state as st
    from tiering.offload import substitute as sub

    class DB:
        def close(self):
            pass

    asked = []

    def choose(db, row, d, apply, avoid=frozenset()):
        asked.append(avoid)
        n = len(asked)
        return {"ok": True, "source": "unplanned", "nzb": b"rel%d" % n, "title": "t", "remote": f"/r/{n}.mkv"}
    monkeypatch.setattr(st, "open_existing_db", lambda p: DB())
    monkeypatch.setattr(st, "get", lambda db, i: {"id": i})
    monkeypatch.setattr(sub, "choose", choose)
    live = R.LiveStitch(SimpleNamespace(db="unused", alerts=str(tmp_path / "a.jsonl"), alert_channel=None))
    live.d = SimpleNamespace(reader="R", ids_of=lambda raw: {raw.decode() + "-a@x", raw.decode() + "-b@x"})
    live.id, live.row = "abcdef0123456789", {"id": "abcdef0123456789"}
    assert live.pick() == ("R", "/r/1.mkv")
    assert live.pick(skip=["/r/1.mkv"]) == ("R", "/r/2.mkv")
    assert live.pick(skip=["/r/1.mkv", "/r/2.mkv", None]) == ("R", "/r/3.mkv")
    assert asked == [frozenset(), {"rel1-a@x", "rel1-b@x"}, {"rel1-a@x", "rel1-b@x", "rel2-a@x", "rel2-b@x"}]
    assert live.used == ["/r/1.mkv", "/r/2.mkv", "/r/3.mkv"]  # all dropped from AltMount after the promote


def test_the_live_deps_sample_the_articles_and_try_more_releases(monkeypatch):
    from types import SimpleNamespace

    from tiering.offload import wiring

    seen = {}
    monkeypatch.setattr(q, "stat_sample", lambda raw, p, t, dead: seen.setdefault("sample", raw) and "ok")
    monkeypatch.setattr(q, "stat_nzb_bytes", lambda raw, p, t, dead: seen.setdefault("full", raw) and "ok")
    c = SimpleNamespace(stat_secondary=None, stat_primary=object(), archive="/a", indexers=None,
                        importer=None, reader=None)
    monkeypatch.setattr(wiring, "clients", lambda e: c)
    cfg = SimpleNamespace(manifests="/m", tierfs_mount="/t", path_map=None)
    live = wiring.substitute_deps(cfg, env={}, live=True)
    assert live.stat_raw(b"x") == "ok" and "sample" in seen and "full" not in seen
    assert live.fit().max_refused == wiring.LIVE_MAX_REFUSED > q.Fit().max_refused
    assert live.donor and live.fit().donor  # a live rebuild takes any resolution class
    bg = wiring.substitute_deps(cfg, env={})
    assert bg.stat_raw(b"y") == "ok" and "full" in seen
    assert bg.fit().max_refused == q.Fit().max_refused
    assert not bg.donor and not bg.fit().donor  # a whole-file swap keeps the same class


def test_the_live_deps_ask_a_provider_again_that_refused_once(monkeypatch, tmp_path):
    """one promote keeps its deps for every pick of its rebuild: a login refused once must not answer them all"""
    from types import SimpleNamespace

    from tiering.offload import wiring

    p = Chk(exc=ns.NntpUnavailable("auth"))
    c = SimpleNamespace(stat_secondary=None, stat_primary=p, archive=str(tmp_path), indexers=None,
                        importer=None, reader=None)
    monkeypatch.setattr(wiring, "clients", lambda e: c)
    live = wiring.substitute_deps(SimpleNamespace(manifests="/m", tierfs_mount="/t", path_map=None), env={}, live=True)
    assert live.stat_raw(make_nzb(IDS)) == "unchecked"
    p.exc = None  # the provider has a link free again
    assert live.stat_raw(make_nzb(IDS)) == "ok"


def _live_with(monkeypatch, tmp_path, choose):
    from types import SimpleNamespace

    from tiering.offload import runner as R
    from tiering.offload import state as st
    from tiering.offload import substitute as sub

    class DB:
        def close(self):
            pass

    monkeypatch.setattr(st, "open_existing_db", lambda p: DB())
    monkeypatch.setattr(st, "get", lambda db, i: {"id": i})
    monkeypatch.setattr(sub, "choose", choose)
    live = R.LiveStitch(SimpleNamespace(db="unused", alerts=str(tmp_path / "a.jsonl"), alert_channel=None))
    live.d = SimpleNamespace(reader="R", ids_of=lambda raw: {raw.decode() + "-a@x", raw.decode() + "-b@x"})
    live.id, live.row = "abcdef0123456789", {"id": "abcdef0123456789"}
    return live


def test_a_release_that_failed_before_a_restart_is_not_picked_again(monkeypatch, tmp_path):
    """resumed after a restart, the message-ids of a release that failed are not known, so the search
    may offer it again: it is known by its path, its ids are noted and the next pick skips it"""
    asked = []

    def choose(db, row, d, apply, avoid=frozenset()):
        asked.append(set(avoid))
        n = 2 if avoid else 1
        return {"ok": True, "source": "unplanned", "nzb": b"rel%d" % n, "title": "t", "remote": f"/r/{n}.mkv"}
    live = _live_with(monkeypatch, tmp_path, choose)
    assert live.pick(skip=["/r/1.mkv"]) == ("R", "/r/2.mkv")
    assert asked == [set(), {"rel1-a@x", "rel1-b@x"}]
    assert live.used == ["/r/2.mkv"]


def test_the_pick_stands_when_only_a_release_that_failed_is_left(monkeypatch, tmp_path):
    import pytest

    from tiering.offload import livestitch as ls

    def choose(db, row, d, apply, avoid=frozenset()):
        return {"ok": True, "source": "unplanned", "nzb": b"rel1", "title": "t", "remote": "/r/1.mkv"}
    live = _live_with(monkeypatch, tmp_path, choose)
    with pytest.raises(ls.RescueError, match="already failed"):
        live.pick(skip=["/r/1.mkv"])


def test_a_prepared_release_is_taken_before_any_pick_and_the_next_is_prepared(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from tiering.offload import runner as R
    from tiering.offload import state as st
    from tiering.offload import substitute as sub

    class DB:
        def close(self):
            pass

    warmed = []
    monkeypatch.setattr(st, "open_existing_db", lambda p: DB())
    monkeypatch.setattr(st, "get", lambda db, i: {"id": i})
    monkeypatch.setattr(sub, "take_warm", lambda db, id, d, skip=(), wait=0: {"remote": "/r/warm.mkv", "path": "p.nzb", "title": "t"})
    monkeypatch.setattr(sub, "warm", lambda db, row, d, avoid=frozenset(): warmed.append(avoid))
    monkeypatch.setattr(sub, "choose", lambda *a, **k: (_ for _ in ()).throw(AssertionError("a pick with a prepared release")))
    live = R.LiveStitch(SimpleNamespace(db="unused", alerts=str(tmp_path / "a.jsonl"), alert_channel=None))
    live.d = SimpleNamespace(reader="R", ids_of=lambda raw: {"x@y"}, read_nzb=lambda p: b"nzb")
    live.id, live.row = "abcdef0123456789", {"id": "abcdef0123456789"}
    assert live.pick() == ("R", "/r/warm.mkv") and live.used == ["/r/warm.mkv"]
    import time
    for _ in range(50):
        if warmed:
            break
        time.sleep(0.1)
    assert warmed == [frozenset({"x@y"})]  # the next one is prepared, without the one in use
