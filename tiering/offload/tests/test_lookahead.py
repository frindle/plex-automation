"""The look-ahead: qualify's nzb step for the files in line, before their turn and in the daily break.

It reads nothing of a file, imports nothing, changes no row. A refusal is recorded as the demote
records it (once); a good or unsure answer only warms the saved search answers and the NZB store."""
import logging
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", ".."))

from fakes_intake import APIKEY  # noqa: E402
from fakes_intake import make_nzb  # noqa: E402
from test_qualify import IDS, World as QWorld  # noqa: E402
from test_runner import NIGHT, NOON, Q, World  # noqa: E402

from tiering.offload import altmount as am  # noqa: E402
from tiering.offload import newznab as nz  # noqa: E402
from tiering.offload import nntp_stat as ns  # noqa: E402
from tiering.offload import qualify as q  # noqa: E402
from tiering.offload import runner  # noqa: E402


# ---------------------------------------------------------------- qualify: step 1 only

class Spy:
    """A STAT checker that counts its calls (on which thread, and when they end) and can be slow or fail."""

    def __init__(self, inner, delay=0.0, raises=None):
        self.inner, self.cfgs, self.cfg, self.delay, self.raises = inner, inner.cfgs, inner.cfg, delay, raises
        self.home, self.calls, self.ended = threading.get_ident(), [], 0

    def __call__(self, path):
        self.calls.append((threading.get_ident() == self.home, path))  # True: on the caller's own thread
        if self.raises:
            raise self.raises
        res = self.inner(path)
        time.sleep(self.delay)
        self.ended += 1
        return res

    def close(self):
        self.inner.close()


def _qualify(w, ix, kw=None, wrap=None, **row):
    reader = am.WebDavReader(w.dav.url, "u", "p")
    importer = am.ImportClient(w.am.url, APIKEY, reader=reader, mount_path="/mnt/am",
                               poll_interval=0, sleep=lambda s: None)
    p, s = ns.Checker(w.prim.cfg()), ns.Checker(w.sec.cfg())
    p = wrap(p) if wrap else p
    try:
        return q.qualify({**w.row, **row}, reader=reader, importer=importer, indexers=ix,
                         stat_primary=p, stat_secondary=s, archive_dir=w.archive, **(kw or {}))
    finally:
        p.close()
        s.close()


def _client(w, tmp_path, **kw):
    return nz.NewznabClient([nz.Indexer("one", w.nz.url, "nzkey")], state_path=str(tmp_path / "nz.json"),
                            min_interval=0, grab_interval=0, **kw)


def test_ahead_does_the_nzb_step_only_and_the_demote_then_searches_nothing(tmp_path):
    w = QWorld(tmp_path)
    try:
        ahead = _client(w, tmp_path)
        r = _qualify(w, ahead, ahead=True)
        assert r.ok and set(r.steps) == {"nzb"} and os.path.exists(r.fields["nzb_path"])
        assert w.am.uploads == [] and w.dav.range_requests == 0, "nothing imported, nothing read"
        assert (ahead.searches, ahead.grabs) == (1, 1)
        later = _client(w, tmp_path)  # the demote's own step, a fresh client on the same kept state
        assert _qualify(w, later).ok
        # no search; the one grab is the restore step's alternative, the exact NZB comes from the store
        assert (later.searches, later.grabs) == (0, 1), "the search answer and the NZB were kept"
    finally:
        w.close()


def test_budget_rule_leaves_15_percent(tmp_path):
    w = QWorld(tmp_path)
    try:
        ix = _client(w, tmp_path, search_budget=20)
        for _ in range(16):
            ix._take("search", "one", 20, nz.SearchBudgetSpent)
        assert ix.has_room()  # 4 of 20 left
        ix._take("search", "one", 20, nz.SearchBudgetSpent)
        assert not ix.has_room()  # 3 of 20 is 15 %, not more
        r = _qualify(w, ix, ahead=True)
        assert r.reasons == ["nzb_unsure"] and r.steps["nzb"]["why"] == "reserve" and ix.searches == 0
    finally:
        w.close()


# ---------------------------------------------------------------- runner

def _rig(tmp_path, monkeypatch, n=2, clock_t=NOON, **kw):
    w = World(tmp_path, monkeypatch, clock_t=clock_t, **kw)
    ids = []
    for i in range(n):
        w.row(f"m{i}", i, w.movie(i))
        ids.append(f"m{i}")
    calls = []
    answer = {"default": Q(True)}

    def qual(row):
        calls.append((row["id"], bool(row.get("ahead"))))
        a = answer.get(row["id"], answer["default"])
        if callable(a):
            a = a(row)
        if isinstance(a, Exception):
            raise a
        return a
    w.runner.deps.qualify = qual
    return w, ids, calls, answer


def test_looks_up_outside_the_window_and_never_touches_the_rows(tmp_path, monkeypatch):
    w, ids, calls, _ = _rig(tmp_path, monkeypatch)
    rows = {i: dict(w.state.rows[i]) for i in ids}
    w.run()  # noon: no demotes, but the plan has its list
    assert w.runner.demote_todo == [] or not list(w.runner.demote_todo)
    assert sorted(w.runner.ahead_ids) == ids and calls == []
    w.runner._ahead_batch()
    assert sorted(calls) == [("m0", True), ("m1", True)]
    assert w.ops("demote") == [] and {i: w.state.rows[i] for i in ids} == rows
    assert set(w.state.kv_get(None, "nzb_ahead")) == set(ids)
    w.runner._ahead_batch()
    assert len(calls) == 2, "a fresh verdict is not asked again"


def test_the_batch_logs_one_line(tmp_path, monkeypatch, caplog):
    w, ids, calls, answer = _rig(tmp_path, monkeypatch, n=3)
    answer["m2"] = Q(False, ["no_exact_nzb"])
    w.run()
    with caplog.at_level(logging.INFO):
        w.runner._ahead_batch()
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("look-ahead")]
    assert lines == ["look-ahead: ready 2, refused 1"]


def test_a_file_refused_ahead_takes_no_slot_and_is_recorded_once(tmp_path, monkeypatch):
    w, ids, calls, answer = _rig(tmp_path, monkeypatch)
    answer["m1"] = Q(False, ["no_exact_nzb"])
    w.run()
    w.runner._ahead_batch()
    assert w.state.kv["nzb_miss"].keys() == {"m1"}
    w.clock.t = NIGHT
    w.run()
    assert ("m1", False) not in calls and ("m0", False) in calls, "m1 never reached a worker"
    assert w.ops("demote") == ["m0"]
    assert [e[1] for e in w.state.evlog if e[0] == "m1"] == ["qualify_failed"]


def test_a_changed_file_or_an_old_verdict_is_looked_up_again(tmp_path, monkeypatch):
    w, ids, calls, _ = _rig(tmp_path, monkeypatch, n=1)
    w.run()
    r = w.runner
    r._ahead_batch()
    assert len(calls) == 1
    os.utime(w.state.rows["m0"]["lib_path"], ns=(7, 7))  # L was replaced
    r._ahead_batch()
    assert len(calls) == 2
    r._ahead_batch()
    assert len(calls) == 2
    w.clock.t += runner.AHEAD_TTL + 1
    r._ahead_batch()
    assert len(calls) == 3


def test_unsure_records_nothing_and_holds_the_look_ahead(tmp_path, monkeypatch):
    w, ids, calls, answer = _rig(tmp_path, monkeypatch)
    answer["default"] = Q(False, ["nzb_unsure"])
    answer["default"].steps = {"nzb": {"ok": False, "why": "partial search"}}
    w.run()
    w.runner._ahead_batch()
    assert len(calls) == 1, "the indexers could not answer: the next file waits too"
    assert w.runner.ahead_hold > w.clock()
    assert "nzb_miss" not in w.state.kv and "nzb_ahead" not in w.state.kv
    w.runner._ahead_batch()
    assert len(calls) == 1


def test_stops_while_indexers_hold_is_set(tmp_path, monkeypatch):
    w, ids, calls, _ = _rig(tmp_path, monkeypatch)
    w.run()
    w.runner.night["indexers_hold"] = w.clock() + 600
    w.runner._ahead_batch()
    assert calls == []


def test_gives_way_to_a_promote_and_stops_at_once_on_stop(tmp_path, monkeypatch):
    w, ids, calls, _ = _rig(tmp_path, monkeypatch)
    w.run()
    w.runner.promote_running.add("x")
    t = threading.Thread(target=w.runner._ahead_batch)
    t.start()
    time.sleep(0.3)
    assert calls == [] and t.is_alive()
    w.runner.stop.set()
    t.join(3)
    assert not t.is_alive() and calls == []


def test_an_error_in_the_look_ahead_leaves_the_demotes_running(tmp_path, monkeypatch, caplog):
    w, ids, calls, answer = _rig(tmp_path, monkeypatch)
    w.run()
    answer["default"] = RuntimeError("boom")
    r = w.runner
    t = threading.Thread(target=r._ahead_forever)
    with caplog.at_level(logging.WARNING):
        t.start()
        end = time.time() + 5
        while not r.ahead_hold and time.time() < end:
            time.sleep(0.01)
        r.stop.set()
        t.join(5)
    assert [x.getMessage() for x in caplog.records if "qualify failed" in x.getMessage()] == ["look-ahead: qualify failed: RuntimeError"]
    r.stop.clear()
    answer["default"] = Q(True, [], {"nzb_path": "/n.nzb", "remote_path": "r", "sha256": "ff" * 32})
    w.clock.t = NIGHT
    w.run()
    assert w.ops("demote") == ids


# ---------------------------------------------------------------- the kept STAT and PAR2 plan

import hashlib  # noqa: E402
import json  # noqa: E402

from test_qualify_par2 import SIZE, build_par2, make  # noqa: E402
from tiering.offload import par2  # noqa: E402
from tiering.offload import usenet_read as ur  # noqa: E402

KW = {"full_read": False}  # the PAR2 vets the NZB, as the live setting does


def _par2_world(tmp_path, monkeypatch, fetches):
    real = ur.UsenetFile.par2_index

    def counted(self, *a, **k):
        fetches.append(1)
        return real(self, *a, **k)
    monkeypatch.setattr(ur.UsenetFile, "par2_index", counted)
    return make(tmp_path, monkeypatch)


def _marked(w, tmp_path, **kw):
    """The look-ahead has run: the NZB, its plan and the 'all articles there' mark are kept."""
    ix = _client(w, tmp_path)
    assert _qualify(w, ix, KW, ahead=True, **kw).ok
    return ix


def test_the_full_stat_runs_once_beside_the_read_and_is_in_before_the_offload(tmp_path, monkeypatch):
    fetches = []
    w = _par2_world(tmp_path, monkeypatch, fetches)
    try:
        _marked(w, tmp_path)
        n, sec = len(fetches), w.sec.stats
        spy, t0 = None, time.time()

        def wrap(c):
            nonlocal spy
            spy = Spy(c, delay=1.5)  # longer than the read
            return spy
        r = _qualify(w, _client(w, tmp_path), KW, wrap)
        assert r.ok and len(fetches) == n, "the plan came from the kept file"
        mine = [c[0] for c in spy.calls if c[1] == r.fields["nzb_path"]]  # (the restore step STATs its own NZBs too)
        assert mine == [False], "one full STAT of this NZB, beside the read and not on the nzb step's thread"
        assert spy.ended == len(spy.calls) and time.time() - t0 >= 1.5, "finished before the verdict"
        assert w.sec.stats - sec >= 43, "the secondary keeps its full STAT"
    finally:
        w.close()


def test_an_article_that_vanished_after_the_look_ahead_refuses_the_offload(tmp_path, monkeypatch):
    w = _par2_world(tmp_path, monkeypatch, [])
    try:
        _marked(w, tmp_path)
        w.prim.ids.discard("s10@t")  # in the middle: only a full STAT sees it
        r = _qualify(w, _client(w, tmp_path), KW)
        assert not r.ok and r.reasons == ["missing_segments_primary"]
    finally:
        w.close()


def test_an_old_mark_or_another_provider_set_does_not_spare_the_nzb_steps_own_stat(tmp_path, monkeypatch):
    w = _par2_world(tmp_path, monkeypatch, [])
    try:
        _marked(w, tmp_path)
        spies = []

        def wrap(c):
            spies.append(Spy(c))
            return spies[-1]
        q_ = lambda **kw: _qualify(w, _client(w, tmp_path), KW, wrap, **kw)  # noqa: E731
        assert q_().ok and spies[-1].calls[0][0] is False  # the control: a fresh mark, beside the read
        real = q.qualify
        monkeypatch.setattr(q, "qualify", lambda row, **kw: real(row, clock=lambda: time.time() + 3 * 86400, **kw))
        assert q_().ok and spies[-1].calls[0][0] is True, "expired: the STAT is the nzb step's, as before"
        monkeypatch.setattr(q, "qualify", real)

        def other(c):  # the secondary's provider set as the primary: no mark under that key
            spies.append(Spy(ns.Checker(w.sec.cfg())))
            return spies[-1]
        assert _qualify(w, _client(w, tmp_path), KW, other).ok and spies[-1].calls[0][0] is True
    finally:
        w.close()


def test_a_failed_or_partial_stat_leaves_no_mark(tmp_path, monkeypatch):
    (tmp_path / "ok").mkdir()
    w = _par2_world(tmp_path, monkeypatch, [])
    try:
        ix = _client(w, tmp_path)
        key = q._stat_mark(w.nzb, ns.Checker(w.prim.cfg()))
        assert ix.kept_json(key) is None
        _qualify(w, ix, KW, lambda c: Spy(c, raises=ns.NntpUnavailable("busy", "x")), ahead=True)
        assert ix.kept_json(key) is None, "no answer"
        w.prim.ids.discard("s10@t")
        _qualify(w, ix, KW, ahead=True)
        assert ix.kept_json(key) is None, "an article missing"
        w.prim.ids.add("s10@t")
        ok = _client(w, tmp_path / "ok")  # a client of its own: the missing run struck the upload in the first
        assert _qualify(w, ok, KW, ahead=True).ok
        assert ok.kept_json(key)["total"] >= 43, "every article there"
    finally:
        w.close()


def test_a_changed_head_or_size_ignores_the_kept_plan(tmp_path, monkeypatch):
    fetches = []
    w = _par2_world(tmp_path, monkeypatch, fetches)
    try:
        assert _qualify(w, _client(w, tmp_path), KW, ahead=True).ok
        n = len(fetches)
        assert _qualify(w, _client(w, tmp_path), KW).ok and len(fetches) == n
        data = bytearray(w.content)
        data[0] ^= 1  # the first 16 KiB differ
        w.lib.write_bytes(bytes(data))
        r = _qualify(w, _client(w, tmp_path), KW)
        assert len(fetches) > n and r.reasons == ["par2_unproven"], r.reasons
        n = len(fetches)
        w.lib.write_bytes(w.content + b"x")  # another size
        _qualify(w, _client(w, tmp_path), KW)
        assert len(fetches) > n
    finally:
        w.close()


def test_a_damaged_plan_file_is_made_again(tmp_path, monkeypatch):
    fetches = []
    w = _par2_world(tmp_path, monkeypatch, fetches)
    try:
        assert _qualify(w, _client(w, tmp_path), KW, ahead=True).ok
        files = [f for f in (tmp_path / "nzb-cache").iterdir() if f.name.endswith(".json.gz")]
        assert files
        for i, f in enumerate(files):  # cut off, and a good gzip that is no plan
            f.write_bytes(f.read_bytes()[:10] if i % 2 else __import__("gzip").compress(b'{"kind": 1}'))
        n = len(fetches)
        assert _qualify(w, _client(w, tmp_path), KW).ok and len(fetches) > n
    finally:
        w.close()


def test_a_plan_read_back_gives_the_same_verdict(tmp_path):
    data = os.urandom(SIZE)
    ss, descs = par2.parse(build_par2([("x.mkv", data)]))
    plain = {"kind": "par2", "slice": ss, "vols": [(0, SIZE, b"", b"")], "descs": descs}
    a, b = data[:50_000], data[50_000:]
    ds = [par2.FileDesc(hashlib.md5(h + x + t).digest(), hashlib.md5((h + x + t)[:16384]).digest(),
                        len(h + x + t), b"v", []) for h, x, t in ((b"HD", a, b"TL"), (b"H2", b, b"T2"))]
    rar = {"kind": "par2-rar", "slice": None, "vols": [(0, len(a), b"HD", b"TL"), (len(a), len(b), b"H2", b"T2")],
           "descs": ds}
    for plan in (plain, rar):
        back = q._plan_load(json.loads(json.dumps(q._plan_dump(plan))))
        assert back == plan
        good = tmp_path / "good"
        good.write_bytes(data)
        bad = tmp_path / "bad"
        bad.write_bytes(bytes([data[0] ^ 1]) + data[1:])  # always another first byte
        for path in (good, bad):
            assert q.hash_local_par2(str(path), SIZE, back) == q.hash_local_par2(str(path), SIZE, plan)
        assert q.hash_local_par2(str(good), SIZE, back)[1] == "ok"
        assert q.hash_local_par2(str(bad), SIZE, back)[1] != "ok"
    assert q._plan_load({"kind": "par2"}) is None and q._plan_load(None) is None


# ---------------------------------------------------------------- runner: par2 refusal, replacement, players

def test_a_par2_refusal_found_ahead_is_recorded_as_the_demote_does(tmp_path, monkeypatch):
    w, ids, calls, answer = _rig(tmp_path, monkeypatch)
    res = Q(False, ["par2_unproven"])
    res.steps = {"hash": {"ok": False, "why": "no match: first 16 KiB differ"}}
    answer["m1"] = res
    ls = os.stat(w.state.rows["m1"]["lib_path"])
    w.run()
    w.runner._ahead_batch()
    assert w.state.kv["par2_miss"]["m1"] == [NOON, ls.st_size, ls.st_mtime_ns, runner.PAR2_PROOF]
    w.runner.nzb_ahead.clear()
    calls.clear()
    w.runner._ahead_batch()
    assert [c for c in calls if c[0] == "m1"] == [], "known for this file: not looked up again"


def _episode_rig(tmp_path, monkeypatch):
    tmp_path.mkdir(parents=True, exist_ok=True)
    w, ids, calls, answer = _rig(tmp_path, monkeypatch)
    answer["m1"] = Q(False, ["no_exact_nzb"])
    started = []
    monkeypatch.setattr(w.runner, "_replace_on", lambda: True)
    monkeypatch.setattr(w.runner, "_replace_one", lambda id, why: started.append(id))
    ls = os.stat(w.state.rows["m1"]["lib_path"])  # the row says what the file is, as the scan keeps it
    w.state.rows["m1"].update(kind="episode", size=ls.st_size, mtime_ns=ls.st_mtime_ns)
    w.run()
    w.runner._ahead_batch()
    w.runner.join()
    return w, calls, started


def test_a_no_exact_nzb_episode_is_kept_ahead_and_recorded_with_its_replacement_at_the_demote(tmp_path, monkeypatch):
    w, calls, started = _episode_rig(tmp_path, monkeypatch)
    assert started == [] and "nzb_miss" not in w.state.kv and calls == [("m0", True), ("m1", True)]
    w.clock.t = NIGHT
    w.run()
    w.runner.join()
    assert ("m1", False) not in calls, "no second search"
    assert started == ["m1"] and w.state.kv["nzb_miss"].keys() == {"m1"}
    assert w.state.kv["nzb_miss"]["m1"] == NOON, "the 7 days count from the look-up, not from the demote's turn"
    assert [e[1] for e in w.state.evlog if e[0] == "m1"] == ["qualify_failed"]


def test_a_changed_or_old_kept_refusal_is_searched_again(tmp_path, monkeypatch):
    for how in ("mtime", "old"):
        w, calls, started = _episode_rig(tmp_path / how, monkeypatch)
        if how == "mtime":
            os.utime(w.state.rows["m1"]["lib_path"], ns=(5, 5))  # the file was replaced
            w.clock.t = NIGHT
        else:
            w.clock.t = NIGHT + 3 * 86400  # past AHEAD_TTL from the noon look-up, in the window again
        w.run()
        w.runner.join()
        assert ("m1", False) in calls, how


def test_waits_while_a_player_is_on_an_offloaded_file(tmp_path, monkeypatch):
    w, ids, calls, _ = _rig(tmp_path, monkeypatch)
    w.run()
    w.runner.watched["x"] = w.clock()
    t = threading.Thread(target=w.runner._ahead_batch)
    t.start()
    time.sleep(0.3)
    assert calls == []
    w.runner.stop.set()
    t.join(3)
    assert not t.is_alive()


# ---------------------------------------------------------------- the gates, the race, the holds, the kv lock

def test_no_look_up_while_the_gate_is_not_free_or_the_arr_has_a_grab(tmp_path, monkeypatch):
    w, ids, calls, _ = _rig(tmp_path, monkeypatch)
    w.run()
    w.gate_answer = "busy"
    w.runner._ahead_batch()
    assert calls == []
    w.gate_answer = "free"
    w.runner.ahead_retry.clear()
    monkeypatch.setattr(w.runner, "_grab_pending", lambda row, fresh=False: True)
    w.runner._ahead_batch()
    assert calls == []


def test_a_file_a_demote_took_meanwhile_records_nothing(tmp_path, monkeypatch):
    w, ids, calls, answer = _rig(tmp_path, monkeypatch, n=1)

    def taken(row):
        w.runner.demote_taken.add(row["id"])
        return Q(False, ["no_exact_nzb"])
    answer["m0"] = taken
    w.run()
    w.runner._ahead_batch()
    assert len(calls) == 1 and not w.state.evlog
    assert not {"nzb_miss", "nzb_ahead", "par2_miss"} & set(w.state.kv)


def test_one_error_or_unsure_holds_the_look_ahead_and_does_not_try_all_the_rest(tmp_path, monkeypatch):
    for res in (RuntimeError("boom"), Q(False, ["stat_unsure"])):
        (tmp_path / type(res).__name__).mkdir()
        w, ids, calls, answer = _rig(tmp_path / type(res).__name__, monkeypatch, n=5)
        answer["default"] = res
        w.run()
        w.runner._ahead_batch()
        assert len(calls) == 1 and w.runner.ahead_hold > w.clock()


def test_the_kv_write_of_an_older_snapshot_never_lands_after_a_newer_one(tmp_path, monkeypatch):
    w, ids, calls, _ = _rig(tmp_path, monkeypatch, n=1)
    r = w.runner
    first_in, go = threading.Event(), threading.Event()
    real = r._kv_set

    def slow(db, key, value):
        if "a" in value and "b" not in value:
            first_in.set()
            go.wait(3)  # the older snapshot is slow to write
        real(db, key, value)
    monkeypatch.setattr(r, "_kv_set", slow)
    r.nzb_miss["a"] = 1.0
    t1 = threading.Thread(target=r._kv_set_copy, args=(None, "nzb_miss", r.nzb_miss))
    t1.start()
    first_in.wait(3)
    r.nzb_miss["b"] = 2.0
    t2 = threading.Thread(target=r._kv_set_copy, args=(None, "nzb_miss", r.nzb_miss))
    t2.start()
    time.sleep(0.3)
    go.set()
    t1.join(5)
    t2.join(5)
    assert w.state.kv["nzb_miss"] == {"a": 1.0, "b": 2.0}


def test_an_nzb_that_vanished_after_a_fresh_mark_is_struck_and_the_next_listing_is_taken(tmp_path):
    w = QWorld(tmp_path)
    try:
        ids2 = [f"two{i}@t" for i in range(len(IDS))]
        second = make_nzb(ids2, seg_bytes=len(w.content) * 21 // 20 // len(IDS) + 1)
        w.nz.releases["exact2"] = {"title": w.nz.releases["exact"]["title"], "nzb": second}
        w.prim.ids.update(ids2)
        w.sec.ids.update(ids2)
        ix = _client(w, tmp_path)
        assert _qualify(w, ix, ahead=True).ok
        key = q._stat_mark(w.nzb, ns.Checker(w.prim.cfg()))
        assert ix.kept_json(key)["t"] > 0
        w.prim.ids.discard(IDS[10])  # taken down after the look-ahead
        r = _qualify(w, _client(w, tmp_path))
        assert not r.ok and r.reasons == ["missing_segments_primary"]
        assert _client(w, tmp_path).kept_json(key)["t"] == 0, "the mark is ended"
        again = _qualify(w, _client(w, tmp_path))
        assert again.ok, again.reasons  # the first upload is struck: the next listing had its turn
        assert open(again.fields["nzb_path"], "rb").read() != w.nzb
    finally:
        w.close()


def test_the_look_ahead_hands_on_how_many_episodes_of_the_season_wait(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=NOON)
    for i, (rk, season) in enumerate([(0, 1), (1, 1), (2, 1), (3, 2)]):
        w.row(f"e{i}", rk, w.movie(i), kind="episode", tvdb_id="77", season=season, episode=i + 1)
    got = {}
    w.runner.deps.qualify = lambda row: (got.update({row["id"]: row.get("season_wait")}), Q(True))[1]
    w.run()
    w.runner._ahead_batch()
    assert got == {"e0": 3, "e1": 3, "e2": 3, "e3": 1}


def test_three_episodes_of_a_season_cost_one_season_question_through_qualify(tmp_path):
    w = QWorld(tmp_path)
    try:
        names = [f"Show.S01E0{n}.1080p.WEB-GRP" for n in (1, 2, 3)]
        w.nz.releases = {f"g{n}": {"title": t, "nzb": w.nzb} for n, t in enumerate(names)}
        w.nz.send_total = True
        ix = _client(w, tmp_path)
        for n, t in enumerate(names, 1):
            r = _qualify(w, ix, ahead=True, kind="episode", title="Show", year=None, tvdb_id=5, season=1,
                         episode=n, release_name=t, season_wait=6)
            assert r.ok and set(r.steps) == {"nzb"}
        assert len(w.nz.queries) == 1 and "ep" not in w.nz.queries[0] and w.nz.queries[0]["season"] == "1"
        assert ix.searches == 1  # without the wait one search per episode
    finally:
        w.close()


def _reserve_client(w, tmp_path):
    """Site one knows nothing of the file; site two (which may hold the exact copy) is at its reserve."""
    from fakes_intake import FakeNewznab
    other = FakeNewznab({"x": {"title": "Unrelated.2001.1080p-X", "nzb": make_nzb(["z@x"])}})
    w.nz.releases = {}
    return other, nz.NewznabClient([nz.Indexer("one", w.nz.url, "nzkey"), nz.Indexer("two", other.url, "nzkey", search_budget=1)],
                                   state_path=str(tmp_path / "nz.json"), min_interval=0, grab_interval=0)


def test_a_site_at_its_reserve_makes_the_look_ahead_unsure_never_no_exact_nzb(tmp_path):
    for extra in ({"kind": "episode", "title": "Show", "year": None, "tvdb_id": 5, "season": 1, "episode": 1,
                   "release_name": "Show.S01E01.1080p.WEB-GRP", "season_wait": 6},
                  {"alt_titles": ["Other Name", "Third Name"]}):
        w = QWorld(tmp_path)
        try:
            other, ix = _reserve_client(w, tmp_path)
            r = _qualify(w, ix, ahead=True, **extra)
            assert not r.ok and "no_exact_nzb" not in r.reasons and r.reasons == ["nzb_unsure"], r.reasons
            assert r.budget_only
            assert not other.queries, "the reserve was not touched"
        finally:
            other.close()
            w.close()


def test_a_look_ahead_unsure_by_budget_only_holds_nothing_else(tmp_path, monkeypatch):
    for only, room, held, why in ((True, True, False, "nzb_unsure"), (False, True, True, "nzb_unsure"),
                                  (True, False, True, "nzb_unsure"), (True, True, True, "stat_unsure")):
        (tmp_path / f"{only}{room}{why}").mkdir()
        w, ids, calls, answer = _rig(tmp_path / f"{only}{room}{why}", monkeypatch)
        answer["default"] = Q(False, [why])
        answer["default"].steps = {"nzb": {"ok": False, "why": "partial search"}}
        answer["default"].budget_only = only
        w.runner.deps.room = lambda room=room: room
        w.run()
        w.runner._ahead_batch()
        assert (w.runner.ahead_hold > w.clock()) is held, (only, room, why)
        assert len(calls) == (1 if held else 2), "without a hold the next file is looked up in the same batch"
        assert set(w.runner.ahead_retry) == set(ids[:len(calls)])
