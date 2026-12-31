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
from test_qualify import World as QWorld  # noqa: E402
from test_runner import NIGHT, NOON, Q, World  # noqa: E402

from tiering.offload import altmount as am  # noqa: E402
from tiering.offload import newznab as nz  # noqa: E402
from tiering.offload import nntp_stat as ns  # noqa: E402
from tiering.offload import qualify as q  # noqa: E402
from tiering.offload import runner  # noqa: E402


# ---------------------------------------------------------------- qualify: step 1 only

def _qualify(w, ix, kw=None, **row):
    reader = am.WebDavReader(w.dav.url, "u", "p")
    importer = am.ImportClient(w.am.url, APIKEY, reader=reader, mount_path="/mnt/am",
                               poll_interval=0, sleep=lambda s: None)
    p, s = ns.Checker(w.prim.cfg()), ns.Checker(w.sec.cfg())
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
    w.state.rows["m0"]["mtime_ns"] = 7  # L was replaced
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
    assert [x.getMessage() for x in caplog.records if "look-ahead" in x.getMessage()] == ["look-ahead failed: RuntimeError"]
    r.stop.clear()
    answer["default"] = Q(True, [], {"nzb_path": "/n.nzb", "remote_path": "r", "sha256": "ff" * 32})
    w.clock.t = NIGHT
    w.run()
    assert w.ops("demote") == ids


# ---------------------------------------------------------------- the kept STAT and PAR2 plan

import hashlib  # noqa: E402
import json  # noqa: E402

from test_qualify_par2 import SIZE, build_par2, make  # noqa: E402
from tiering.offload import nntp_stat  # noqa: E402
from tiering.offload import par2  # noqa: E402
from tiering.offload import usenet_read as ur  # noqa: E402

KW = {"full_read": False}  # the PAR2 vets the NZB, as the live setting does


def _par2_world(tmp_path, monkeypatch, fetches):
    monkeypatch.setattr(nntp_stat, "SAMPLE_SPREAD", 5)
    real = ur.UsenetFile.par2_index

    def counted(self, *a, **k):
        fetches.append(1)
        return real(self, *a, **k)
    monkeypatch.setattr(ur.UsenetFile, "par2_index", counted)
    return make(tmp_path, monkeypatch)


def test_the_demote_after_a_look_ahead_makes_no_full_stat_and_no_par2_fetch(tmp_path, monkeypatch):
    fetches = []
    w = _par2_world(tmp_path, monkeypatch, fetches)
    try:
        assert _qualify(w, _client(w, tmp_path), KW, ahead=True).ok
        base = (w.prim.stats, w.sec.stats, len(fetches))
        assert base[2] >= 1 and base[0] >= 43 and base[1] >= 43, "the look-ahead did both, in full"
        assert _qualify(w, _client(w, tmp_path), KW).ok
        assert len(fetches) == base[2], "the plan came from the kept file"
        assert w.prim.stats - base[0] <= 15 and w.sec.stats - base[1] <= 15, "a sample, not all 43 articles"
    finally:
        w.close()


def test_a_missing_article_in_the_sample_leads_to_the_full_stat_and_the_same_refusal(tmp_path, monkeypatch):
    fetches = []
    w = _par2_world(tmp_path, monkeypatch, fetches)
    try:
        assert _qualify(w, _client(w, tmp_path), KW, ahead=True).ok
        w.prim.ids.discard("s0@t")  # the first article of the media file: always in the sample
        w.sec.ids.discard("s0@t")
        before = w.prim.stats
        r = _qualify(w, _client(w, tmp_path), KW)
        assert w.prim.stats - before >= 43, "the sample found it, then the full STAT ran"
    finally:
        w.close()
    (tmp_path / "c").mkdir()
    w2 = _par2_world(tmp_path / "c", monkeypatch, [])  # the same, with nothing kept
    try:
        w2.prim.ids.discard("s0@t")
        w2.sec.ids.discard("s0@t")
        control = _qualify(w2, _client(w2, tmp_path / "c"), KW)
    finally:
        w2.close()
    assert not r.ok and r.reasons == control.reasons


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
        bad.write_bytes(b"\1" + data[1:])
        for path in (good, bad):
            assert q.hash_local_par2(str(path), SIZE, back) == q.hash_local_par2(str(path), SIZE, plan)
        assert q.hash_local_par2(str(good), SIZE, back)[1] == "ok"
        assert q.hash_local_par2(str(bad), SIZE, back)[1] != "ok"
    assert q._plan_load({"kind": "par2"}) is None and q._plan_load(None) is None


def test_the_sample_has_both_ends_of_every_file_and_stays_small(tmp_path):
    ids = [f"a{i}@t" for i in range(1000)]
    p = tmp_path / "x.nzb"
    segs = "".join(f"<segment bytes='1' number='{i}'>{m}</segment>" for i, m in enumerate(ids))
    p.write_bytes((f"<nzb><file subject='a'><segments>{segs}</segments></file><file subject='b'><segments>"
                   "<segment bytes='1' number='1'>b0@t</segment><segment bytes='1' number='2'>b1@t</segment>"
                   "</segments></file></nzb>").encode())
    s = nntp_stat.sample_nzb_ids(str(p), 100)
    assert {"a0@t", "a999@t", "b0@t", "b1@t"} <= set(s) and len(s) <= 110 and len(s) == len(set(s))


# ---------------------------------------------------------------- runner: par2 refusal, replacement, players

def test_a_par2_refusal_found_ahead_is_recorded_as_the_demote_does(tmp_path, monkeypatch):
    w, ids, calls, answer = _rig(tmp_path, monkeypatch)
    res = Q(False, ["par2_unproven"])
    res.steps = {"hash": {"ok": False, "why": "no match: first 16 KiB differ"}}
    answer["m1"] = res
    w.state.rows["m1"]["mtime_ns"] = 9
    w.run()
    w.runner._ahead_batch()
    assert w.state.kv["par2_miss"]["m1"] == [NOON, 1000000000, 9, runner.PAR2_PROOF]
    w.run()
    assert "m1" not in w.runner.ahead_ids, "the plan leaves it out: no slot"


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
