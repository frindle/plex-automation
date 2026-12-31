"""One indexer error is 'try later', and later means later tonight, not a whole night later.

12-01: the try row's qualify hit one indexer error ("all indexers failed" with one indexer).
It was logged as a failed qualify (nzb_error) and, being on the night's tried list, waited for
the next night. Now a search that every indexer errors on is nzb_unsure, and an nzb_unsure
row is tried again UNSURE_RETRY later, up to UNSURE_TRIES qualifies a night."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", ".."))

from test_qualify import World  # noqa: E402
from test_review_fixes5 import _qualify  # noqa: E402
from test_runner_contract import Rig  # noqa: E402
from tiering.offload import newznab as nz  # noqa: E402
from tiering.offload import qualify as q  # noqa: E402
from tiering.offload import runner  # noqa: E402
from tiering.offload import state as st  # noqa: E402


def test_search_error_on_every_indexer_is_nzb_unsure(tmp_path):
    w = World(tmp_path)
    try:
        # nothing listens on port 9: the only indexer is unreachable, so the search raises
        # "all indexers failed" (a NewznabError that is not IndexersUnavailable)
        ix = nz.NewznabClient([nz.Indexer("one", "http://127.0.0.1:9/api", "nzkey")],
                              min_interval=0, grab_interval=0, timeout=2)
        r = _qualify(w, ix)
    finally:
        w.close()
    assert r.reasons == ["nzb_unsure"], r.reasons
    assert r.steps["nzb"] == {"ok": False, "why": "indexers failed"}


def _rig(tmp_path, monkeypatch, result):
    tmp_path.mkdir(exist_ok=True)
    rig = Rig(tmp_path, monkeypatch)
    lib = tmp_path / "movie.mkv"
    lib.write_bytes(b"x" * 64)
    row = {"id": "c" * 16, "state": "whole", "lib_path": str(lib), "size": 64,
           "release_name": "Movie.2020.1080p.BluRay.x264-GRP", "title": "Movie", "year": 2020,
           "sha256": "x", "play_ms": 2 * 3600 * 1000}
    st.upsert(rig.db, row)
    calls = []

    def qual(r):
        calls.append(r["id"])
        return result

    rig.deps.qualify = qual
    rig.deps.demote = lambda *a: (_ for _ in ()).throw(AssertionError("no demote"))
    rig.runner.disk[row["id"]] = str(lib)
    return rig, row["id"], calls


def _unsure(why):
    return q.QualifyResult(False, ["nzb_unsure"], {}, {"nzb": {"ok": False, "why": why}})


def test_nzb_unsure_is_tried_again_later_tonight_up_to_the_cap(tmp_path, monkeypatch):
    rig, id, calls = _rig(tmp_path, monkeypatch, _unsure("indexers failed"))
    try:
        r = rig.runner
        now = rig.clock()
        for i in range(1, runner.UNSURE_TRIES):
            r._demote_one(rig.db, id, now)
            n = r._tonight(now)
            assert len(calls) == i, "qualify ran"
            assert id not in n["tried"], "an indexer blip does not use up the row's night"
            start, tries, not_before = r.unsure_retry[id]
            assert (start, tries) == (n["start"], i)
            assert not_before == now + runner.UNSURE_RETRY, "it waits before the next try"
            now = not_before
            rig.clock.t = now
        r._demote_one(rig.db, id, now)  # the last try tonight
        n = r._tonight(now)
        assert len(calls) == runner.UNSURE_TRIES
        assert id in n["tried"], "after UNSURE_TRIES the row waits for the next night"
        assert n["indexers_hold"] == now + runner.UNSURE_RETRY, "one row's last try does not end the night for the others"
        assert r.unsure_retry[id][2] == 0.0
        assert not [e for e in st.events(rig.db) if e["kind"] == "qualify_failed"]
    finally:
        rig.close()


def test_the_hold_ends_when_the_rate_limited_indexer_is_back(tmp_path, monkeypatch):
    """12-30: a 429 with 'come back in an hour' held every demote in 45 min steps, past the return."""
    for back, wait in ((600.0, 600.0), (5.0, 300.0), (90000.0, runner.UNSURE_RETRY), (None, runner.UNSURE_RETRY)):
        res = _unsure("partial search")
        res.back_in = back
        rig, id, _ = _rig(tmp_path / str(back), monkeypatch, res)
        try:
            now = rig.clock()
            rig.runner._demote_one(rig.db, id, now)
            assert rig.runner._tonight(now)["indexers_hold"] == now + wait
            assert rig.runner.unsure_retry[id][2] == now + wait
        finally:
            rig.close()


def test_back_in_is_the_last_dropped_indexer(tmp_path):
    t = [1000.0]
    c = nz.NewznabClient([nz.Indexer(n, "http://127.0.0.1:9/api", "k") for n in ("a", "b")],
                         clock=lambda: t[0], wall=lambda: t[0])
    assert c.back_in() is None
    c._note("a", nz.RateLimited(retry_after=60))
    c._note("b", nz.RateLimited(retry_after=600))
    assert c.back_in() == 600
    t[0] += 700
    assert c.back_in() is None


def test_grab_failed_is_not_retried_the_same_night(tmp_path, monkeypatch):
    """grab_failed counts the row's own failed nights: a second try tonight would count twice."""
    res = q.QualifyResult(False, ["nzb_unsure"], {},
                          {"nzb": {"ok": False, "why": "grab_failed", "nights": 1}})
    rig, id, calls = _rig(tmp_path, monkeypatch, res)
    try:
        now = rig.clock()
        rig.runner._demote_one(rig.db, id, now)
        assert calls == [id]
        assert id in rig.runner._tonight(now)["tried"]
        assert id not in rig.runner.unsure_retry
    finally:
        rig.close()


def test_hash_unsure_is_not_retried_the_same_night(tmp_path, monkeypatch):
    """A later step's unsure has read the whole file already: not worth a second read tonight."""
    res = q.QualifyResult(False, ["hash_unsure"], {}, {"hash": {"ok": False}})
    rig, id, calls = _rig(tmp_path, monkeypatch, res)
    try:
        now = rig.clock()
        rig.runner._demote_one(rig.db, id, now)
        assert calls == [id]
        assert id in rig.runner._tonight(now)["tried"]
        assert id not in rig.runner.unsure_retry
    finally:
        rig.close()


def test_a_new_night_starts_the_count_again(tmp_path, monkeypatch):
    rig, id, calls = _rig(tmp_path, monkeypatch, _unsure("indexers unavailable"))
    try:
        r = rig.runner
        now = rig.clock()
        r.unsure_retry[id] = (now - 86400.0, runner.UNSURE_TRIES, 0.0)  # last night's, spent
        r._demote_one(rig.db, id, now)
        n = r._tonight(now)
        assert r.unsure_retry[id][:2] == (n["start"], 1)
        assert id not in n["tried"]
    finally:
        rig.close()


def _budget_unsure(only=True):
    res = _unsure("partial search")
    res.budget_only = only
    return res


def test_an_unsure_by_budget_only_holds_nobody_while_a_site_has_room(tmp_path, monkeypatch):
    for only, room, held in ((True, True, False), (False, True, True), (True, False, True)):
        rig, id, _ = _rig(tmp_path / f"{only}{room}", monkeypatch, _budget_unsure(only))
        try:
            rig.deps.room = lambda room=room: room
            now = rig.clock()
            rig.runner._demote_one(rig.db, id, now)
            n = rig.runner._tonight(now)
            assert ("indexers_hold" in n and n["indexers_hold"] > now) is held, (only, room)
            assert rig.runner.unsure_retry[id][2] == now + runner.UNSURE_RETRY  # the row itself waits as before
        finally:
            rig.close()
