"""The ranked list of backups per offloaded file (offload.backups): kept in the state db, read by the
substitute before any search, STATed by the nightly check, topped up a few rows a night inside the
indexer budgets, and swapped in the same night when a piece is on no copy and a backup is proven."""
import contextlib
import dataclasses
import gzip
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_substitute as TS  # noqa: E402
import test_substitute_real_path as RP  # noqa: E402
import test_substitute_runner as TR  # noqa: E402
from fakes_intake import make_nzb  # noqa: E402
from test_substitute_swap import OLD  # noqa: E402
from test_weekly import DAY15, Env  # noqa: E402
from tiering.offload import backups as wbk  # noqa: E402  (the weekly tests' copy of the package)
from tiering.offload import newznab as nz, weekly  # noqa: E402


# ---- the list in the state database, and the substitute reading it

def test_the_list_survives_a_restart_and_a_row_with_only_nzb_path2_has_a_list_of_one(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    from offload import backups as bk
    assert [e["nzb"] for e in bk.load(w.db, w.row)] == ["plan.nzb"]  # no manual step for an old row
    assert w.st.kv_get(w.db, "backups:" + w.row["id"]) is None
    es = [bk.new_entry("plan.nzb", b"p1,p2"), bk.new_entry("plan2.nzb", b"q1,q2", {"resolution": 1080})]
    es[1]["proven"] = {"ok": True, "ts": 5.0}
    first = bk.save(w.db, w.row, es)
    assert first == "plan2.nzb"  # proven first
    w.db.close()
    db = w.st.open_db(str(tmp_path / "t.db"))
    got = bk.load(db, {**w.row, "nzb_path2": first})
    assert [e["nzb"] for e in got] == ["plan2.nzb", "plan.nzb"]
    assert got[0]["hash"] == es[1]["hash"] and got[0]["hash"] and got[0]["diff"] == {"resolution": 1080}


def test_a_replaced_file_starts_a_new_list_and_the_old_archives_stay_named(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    from offload import backups as bk
    old = {**w.row, "size": 100, "nzb_path2": "plan.nzb"}
    e = bk.new_entry("plan.nzb")
    e["proven"] = {"ok": True, "ts": 5.0}
    bk.save(w.db, old, [e], ["bad.nzb"])
    assert bk.best_proven(w.db, old)["nzb"] == "plan.nzb"
    new = {**old, "size": 200, "nzb_path2": "new.nzb"}  # an arr upgrade keeps the row's id
    assert [x["nzb"] for x in bk.load(w.db, new)] == ["new.nzb"]
    assert bk.best_proven(w.db, new) is None and bk.dead(w.db, new) == []  # proven against the old file
    bk.add(w.db, new, [bk.new_entry("more.nzb")])
    assert {x["nzb"] for x in bk.load(w.db, new)} == {"new.nzb", "more.nzb"}
    assert set(bk.all_paths(w.db, new)) == {"new.nzb", "more.nzb", "plan.nzb", "bad.nzb"}  # for the orphan cleanup


def test_a_dead_first_entry_falls_to_the_second_without_a_search(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch, planned_stat="missing")
    from offload import backups as bk
    w.nzbs["plan2.nzb"] = b"q1,q2"
    w.stat[b"q1,q2"] = "ok"
    bk.save(w.db, w.row, [bk.new_entry("plan.nzb"), bk.new_entry("plan2.nzb")])
    res = w.sub.choose(w.db, w.row, w.deps, True)
    assert res["ok"] and res["path"] == "plan2.nzb" and res["source"] == "planned"
    assert w.scored == []  # no indexer was asked
    assert {"title": "the planned alternative", "why": "articles gone"} in res["rejected"]


def test_every_entry_dead_then_the_search_runs_past_all_of_them(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch, planned_stat="missing")
    from offload import backups as bk
    w.nzbs["plan2.nzb"] = b"q1,q2"
    w.stat[b"q1,q2"] = "missing"
    bk.save(w.db, w.row, [bk.new_entry("plan.nzb"), bk.new_entry("plan2.nzb")])
    res = w.sub.choose(w.db, w.row, w.deps, True)
    assert res["source"] == "unplanned" and res["dead_planned"]
    assert {"p1", "p2", "q1", "q2"} <= set(w.scored[0])  # neither dead upload is taken again


def _prove_world(tmp_path, monkeypatch, same_cut=None):
    w = TS.world(tmp_path, monkeypatch, found=None)
    monkeypatch.setattr(w.sub, "own_facts", lambda row, d: {"duration_s": 100.0})
    monkeypatch.setattr(w.sub, "same_cut", lambda own, new, d, **k: same_cut)
    d = dataclasses.replace(w.deps, probe=lambda head: {"duration_s": 100.0})
    return w, d


def test_a_proof_reads_the_start_middle_and_end_and_changes_nothing_else(tmp_path, monkeypatch):
    w, d = _prove_world(tmp_path, monkeypatch)
    from offload import backups as bk
    res = w.sub.prove_backup(w.db, w.row, d, "plan.nzb")
    assert res["ok"] and res["spots"] == [0, TS.SIZE // 2, TS.SIZE - bk.SPOT_LEN]
    assert res["facts"]["run_s"] == [100.0, 100.0]
    bk.set_proof(w.db, w.row, "plan.nzb", res)
    assert bk.best_proven(w.db, w.row)["nzb"] == "plan.nzb"
    assert w.st.get(w.db, w.row["id"])["state"] == "offloaded"  # no file, no row moved


@pytest.mark.parametrize("numbers, why, durable", [([1, 2, 3], "", None), ([1, 2], "smaller than the film", False), ([1, 3], "leaves out", True)])
def test_a_count_that_does_not_match_waits_for_the_size_that_the_first_import_shows(tmp_path, monkeypatch, numbers, why, durable):
    """Some posters write random counts: that alone throws no release out. A number left out is a hole with any size."""
    w, d = _prove_world(tmp_path, monkeypatch)
    from offload import backups as bk
    part = TS.SIZE // 2 - 100
    raw = ('<nzb><file subject="&quot;f.mkv&quot; yEnc (1/9)"><segments>' + "".join(
        f'<segment number="{n}" bytes="{part if n < 3 else 200}">a{n}</segment>' for n in numbers) + "</segments></file></nzb>").encode()
    w.nzbs["plan.nzb"], w.stat[raw], sizes = raw, "ok", []
    bk.save(w.db, w.row, [bk.new_entry("plan.nzb")])
    res = w.sub.prove_backup(w.db, w.row, dataclasses.replace(d, spot_check=lambda raw, size: sizes.append(size) or ""), "plan.nzb")
    assert res["ok"] is (not why) and why in res.get("why", "") and res.get("durable") is durable
    assert sizes == ([] if why else [TS.SIZE])


def test_film_data_smaller_than_altmounts_size_is_asked_again_a_week_later_from_the_stored_nzb(tmp_path, monkeypatch):
    """that size is AltMount's reading, which can be wrong: no fact of the two files"""
    w, d = _prove_world(tmp_path, monkeypatch)
    from offload import backups as bk
    w.nzbs["plan.nzb"] = raw = (b'<nzb><file subject="&quot;f.mkv&quot; yEnc (1/2)"><segments><segment number="1" bytes="9">a1</segment>'
                                b'<segment number="2" bytes="9">a2</segment></segments></file></nzb>')
    w.stat[raw] = "ok"
    bk.save(w.db, w.row, [{**bk.new_entry("plan.nzb"), "proven": {"ok": True, "facts": {"size": [1, TS.SIZE]}, "ts": 1.0}}])
    res = w.sub.prove_backup(w.db, w.row, dataclasses.replace(d, spot_check=lambda raw, size: ""), "plan.nzb")
    assert "smaller than the film" in res["why"] and not res["durable"]
    bk.set_proof(w.db, w.row, "plan.nzb", res, now=1000.0)
    row, asked = w.st.get(w.db, w.row["id"]), []
    w.st.update_if(w.db, row["id"], row["state"], state="offloaded")
    for now in (1000.0 + bk.PROVE_RETRY_S - 1, 1000.0 + bk.PROVE_RETRY_S + 1):
        bk.prove_some(w.db, [w.st.get(w.db, row["id"])], lambda row, path: asked.append((now, path)) or res, now=now)
    assert asked == [(1000.0 + bk.PROVE_RETRY_S + 1, "plan.nzb")]


@pytest.mark.parametrize("why,durable", [("another cut: its run time differs by 9 s", True),
                                          ("fewer subtitle tracks, or lacks a language ours has", False)])
def test_a_failed_proof_moves_the_entry_down_or_out_and_never_blocks_a_rebuild(tmp_path, monkeypatch, why, durable):
    w, d = _prove_world(tmp_path, monkeypatch, same_cut=why)
    from offload import backups as bk
    w.nzbs["plan2.nzb"] = b"q1,q2"
    w.stat[b"q1,q2"] = "ok"
    bk.save(w.db, w.row, [bk.new_entry("plan.nzb"), bk.new_entry("plan2.nzb")])
    res = w.sub.prove_backup(w.db, w.row, d, "plan.nzb")
    assert not res["ok"] and res["durable"] is durable
    bk.set_proof(w.db, w.row, "plan.nzb", res)
    row = w.st.get(w.db, w.row["id"])
    assert row["nzb_path2"] == "plan2.nzb"  # nzb_path2 follows the first entry
    left = [e["nzb"] for e in bk.load(w.db, row)]
    assert left == (["plan2.nzb"] if durable else ["plan2.nzb", "plan.nzb"])
    assert (w.sub.bad_releases(w.db, row["id"]) == ["plan.nzb"]) is durable
    # once on the dead list, though the proof inside choose and the nightly's own set_proof both put it there
    assert bk.dead(w.db, row) == (["plan.nzb"] if durable else [])
    # a rebuild still tries what is on the list: a failed proof is not a verdict on the bytes
    if not durable:
        monkeypatch.setattr(w.sub, "same_cut", lambda own, new, d, **k: None)
        w.stat[b"q1,q2"] = "missing"
        assert w.sub.choose(w.db, row, d, True)["path"] == "plan.nzb"


def test_a_row_whose_proof_cannot_be_answered_does_not_hold_the_front_every_night(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    from offload import backups as bk
    monkeypatch.setattr(bk, "PROVE_FILES", 3)
    ids = [w.row["id"]] + [f"bbbbbbbbbbbbbbb{n}" for n in range(bk.PROVE_FILES)]
    for id in ids[1:]:
        w.st.upsert(w.db, {"id": id, "lib_path": w.lib + id, "stub_path": w.row["stub_path"] + id,
                           "state": "offloaded", "size": 1000, "nzb_path": "own.nzb", "nzb_path2": "plan.nzb",
                           "release_name": "Movie", "title": "Movie", "year": 2000, "kind": "movie"})
    rows = [w.st.get(w.db, id) for id in ids]
    seen = []

    def prove(row, path):
        seen.append(row["id"])
        if row["id"] != ids[-1]:
            raise OSError("cannot be asked")  # tonight and every night
        return {"ok": True}
    assert bk.prove_some(w.db, rows, prove, now=1000.0) == 0
    assert seen == ids[:3]
    assert bk.prove_some(w.db, rows, prove, now=1000.0 + 86400) == 1
    assert seen[3:] == [ids[3], *ids[:2]]  # the row not tried yet first; the others are still tried, in turn
    assert bk.prove_some(w.db, rows, prove, now=1000.0 + 2 * 86400) == 0
    assert seen[6:] == [ids[2], *ids[:2]]  # the oldest try first
    assert [e.get("proven") for e in bk.load(w.db, rows[0])] == [None]  # a fault is no verdict
    assert w.st.kv_get(w.db, bk.TRIED + ids[3]) is None  # the row that was answered keeps no mark
    bk.add(w.db, rows[3], [bk.new_entry("plan2.nzb", b"q1,q2")])  # a second backup for the row that has a proven one
    seen.clear()
    assert bk.prove_some(w.db, rows, prove, now=1000.0 + 2 * 86400 + bk.PROVE_RETRY_S) == 0
    assert seen == ids[:3]  # after the pause the rows with no proven backup go first again
    seen.clear()
    assert bk.prove_some(w.db, rows, prove, now=1000.0 + 3 * 86400 + bk.PROVE_RETRY_S) == 1
    assert seen[0] == ids[3]  # a second backup before those tried in vain the night before


def test_prove_some_takes_a_few_rows_unproven_first_and_stops_with_the_runner(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    from offload import backups as bk
    seen = []
    assert bk.prove_some(w.db, [w.row], lambda row, p: seen.append(p) or {"ok": True}, stop=lambda: True) == 0
    assert seen == []
    assert bk.prove_some(w.db, [w.row], lambda row, p: seen.append(p) or {"ok": True}) == 1
    assert bk.prove_some(w.db, [w.row], lambda row, p: seen.append(p) or {"ok": True}) == 0  # proven: left alone
    assert seen == ["plan.nzb"]


def test_a_backup_never_tried_is_proven_before_a_failed_one_is_tried_again(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    from offload import backups as bk
    monkeypatch.setattr(bk, "PROVE_FILES", 1)
    now = 100 * 86400.0
    failed = bk.new_entry("plan.nzb")
    failed["proven"] = {"ok": False, "why": "fewer subtitle tracks", "ts": now - bk.PROVE_RETRY_S}
    bk.save(w.db, w.row, [failed])  # the row with the lower id: its retry is due
    w.st.upsert(w.db, {"id": "bbbbbbbbbbbbbbbb", "lib_path": w.lib + ".b", "stub_path": w.row["stub_path"] + ".b",
                       "state": "offloaded", "size": 1000, "nzb_path": "own.nzb", "nzb_path2": "plan2.nzb",
                       "release_name": "Movie", "title": "Movie", "year": 2000, "kind": "movie"})
    seen = []
    rows = [w.row, w.st.get(w.db, "bbbbbbbbbbbbbbbb")]
    assert bk.prove_some(w.db, rows, lambda row, p: seen.append(p) or {"ok": False, "why": "x"}, now=now) == 1
    # else the retries of the first few rows take every night's proofs and no later row is ever proven
    assert seen == ["plan2.nzb"]


# ---- the nightly check

def _set(e, rid, backups, tmp_path):
    """Store the list `backups` [(nzb ids)] on the row, first one as nzb_path2."""
    es = []
    for k, ids in enumerate(backups):
        p = nz.archive_nzb(make_nzb(ids), str(tmp_path / "arch"), f"Alpha.2020.1080p.WEB-DL-B{k}")
        es.append(wbk.new_entry(p, make_nzb(ids)))
    e.state.rows[rid]["nzb_path2"] = es[0]["nzb"]
    e.state.kv[f"backups:{rid}"] = {"list": es, "dead": []}
    return es


def test_nightly_replaces_a_dead_first_entry_by_the_second_and_asks_no_indexer(tmp_path, monkeypatch):
    e = Env(tmp_path, ["Alpha"])
    try:
        rid = f"{0:016x}"
        es = _set(e, rid, [["gone-Alpha@t"], ["alt-Alpha@t"]], tmp_path)
        e.state.kv[wbk.NEXT + rid] = DAY15 + 10 ** 6  # searched lately
        filled = []
        monkeypatch.setattr(wbk, "fill", lambda db, rows, **k: filled.append([r["id"] for r in rows]))  # only the check itself
        assert e.run() == []
        assert filled == [[rid]] and wbk.NEXT + rid not in e.state.kv  # the dead one's replacement is due tonight
        assert e.state.rows[rid]["nzb_path2"] == es[1]["nzb"]
        rec = e.state.kv[f"backups:{rid}"]
        assert [x["nzb"] for x in rec["list"]] == [es[1]["nzb"]] and rec["dead"] == [es[0]["nzb"]]
        assert rec["list"][0]["seen"] == DAY15  # all its articles were last seen on the providers tonight
        assert e.indexers.grabs == 0 and e.indexers.searches == 0
    finally:
        e.close()


def test_nightly_tops_up_a_short_list_from_the_old_nzb_path2_alone(tmp_path):
    e = Env(tmp_path, ["Alpha"])
    try:
        rid = f"{0:016x}"
        n2 = nz.archive_nzb(make_nzb(["alt-Alpha@t"]), str(tmp_path / "arch"), "Alpha.2020.1080p.WEB-DL-ALT")
        e.state.rows[rid]["nzb_path2"] = n2  # an old row: no list yet
        e.nz.releases["alt2-Alpha"] = {"title": "Alpha.2020.1080p.WEB-DL-ALT2", "nzb": make_nzb(["alt2-Alpha@t"])}
        e.prim.ids.add("alt2-Alpha@t")
        e.sec.ids.add("alt2-Alpha@t")
        assert e.run() == []
        row = e.state.rows[rid]
        rec = e.state.kv[f"backups:{rid}"]
        assert row["nzb_path2"] == n2 and rec["list"][0]["nzb"] == n2  # nzb_path2 stays the first entry
        assert len(rec["list"]) == 2 and all(x["hash"] for x in rec["list"])
        assert e.indexers.grabs <= wbk.fill_caps(wbk.DEFAULT_DAY)[1]
        assert (rid, "backup_added", {"count": 1, "list": 2}) in e.state.events
    finally:
        e.close()


@pytest.mark.parametrize("kw", [{"grab_budget": 0}, {"search_budget": 0}])
def test_a_spent_budget_leaves_the_list_alone_and_the_check_finishes(tmp_path, kw):
    e = Env(tmp_path, ["Alpha", "Bravo"])
    try:
        e.indexers = nz.NewznabClient([nz.Indexer("one", e.nz.url, "nzkey")], **kw)
        rid = f"{0:016x}"
        n2 = nz.archive_nzb(make_nzb(["alt-Alpha@t"]), str(tmp_path / "arch"), "Alpha.2020.1080p.WEB-DL-ALT")
        e.state.rows[rid]["nzb_path2"] = n2
        e.state.rows[f"{1:016x}"]["nzb_path2"] = n2
        e.run()
        assert [x["nzb"] for x in (e.state.kv.get(f"backups:{rid}") or {"list": []})["list"]] in ([], [n2])
        assert e.state.rows[rid]["nzb_path2"] == n2 and e.state.rows[rid]["last_check_ts"] == DAY15
        assert e.state.rows[f"{1:016x}"]["last_check_ts"] == DAY15
        assert "Files OK: 2." in e.text()
    finally:
        e.close()


@pytest.mark.parametrize("case", ["seen lately", "long ago", "page open", "own upload hurt"])
def test_a_backup_is_asked_for_every_second_turn_unless_its_file_needs_it_now(tmp_path, monkeypatch, case):
    e = Env(tmp_path, ["Alpha"])
    try:
        rid = f"{0:016x}"
        monkeypatch.setattr(wbk, "fill", lambda db, rows, **k: None)
        es = _set(e, rid, [["gone-Alpha@t"], ["alt-Alpha@t"]], tmp_path)
        for x in es:
            x.update(seen=DAY15 - (31 if case != "long ago" else 60) * 86400, hash="h" + x["nzb"])
        if case == "own upload hurt":
            own = set(nz.nzb_segment_ids(nz.read_archived(e.state.rows[rid]["nzb_path"])))
            e.prim.ids -= own
            e.sec.ids -= own
        e.run(**({"only": {rid}} if case == "page open" else {}))
        left = [x["nzb"] for x in e.state.kv[f"backups:{rid}"]["list"]]
        assert left == [x["nzb"] for x in es][0 if case == "seen lately" else 1:]
    finally:
        e.close()


def _offloaded(w, bk, *specs):
    rows = []
    for id, kind, n, kw in specs:
        w.st.upsert(w.db, {"id": id, "lib_path": w.lib + id, "stub_path": w.row["stub_path"] + id, "state": "offloaded",
                           "size": 1000, "nzb_path": "own.nzb", "title": "Movie", "kind": kind, **kw})
        rows.append(w.st.get(w.db, id))
        bk.save(w.db, rows[-1], [bk.new_entry(f"{id}{k}.nzb", b"%d" % k) for k in range(n)])
    return rows


def test_the_top_up_takes_movies_first_of_them_those_below_three_copies_and_a_season_together(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    from offload import backups as bk
    rows = _offloaded(w, bk, ("a", "episode", 1, {"lib_path": "/tv/S2/a"}), ("b", "episode", 1, {"lib_path": "/tv/S1/b"}),
                      ("c", "episode", 1, {"lib_path": "/tv/S2/c"}), ("full", "movie", 2, {}), ("m1", "movie", 1, {}),
                      ("twin", "movie", 1, {"twin_nzb_path": "t"}), ("tried", "movie", 1, {}))
    w.st.kv_set(w.db, bk.NEXT + "tried", 5.0)
    seen = []
    kw = dict(archive=None, now=1000.0, day=(100, 1000))
    bk.fill(w.db, rows, search=lambda row, *a: seen.append(row["id"]) or {}, **kw)
    assert seen == ["m1", "tried", "twin", "full", "b", "a", "c"] and w.st.kv_get(w.db, bk.WAITING) == 0
    for r in rows:
        w.st.kv_del(w.db, bk.NEXT + r["id"])
    bk.fill(w.db, rows, search=lambda row, *a: seen.append(row["id"]) or {}, stop=lambda: len(seen) >= 12, **kw)
    assert seen[7:] == ["m1", "tried", "twin", "full", "b"] and w.st.kv_get(w.db, bk.WAITING) == 2
    seen.clear()  # no answer for some rows in a row: the night ends; for one, the next gets its turn
    kw["now"] += bk.FILL_RETRY_S
    bk.fill(w.db, rows, search=lambda row, *a: seen.append(row["id"]) or {"unsure": len(seen) != 2}, **kw)
    assert len(seen) == 2 + bk.UNSURE_MAX
    seen.clear()  # one site's budget is spent, the other still finds something for every row: nothing stops
    kw["now"] += bk.FILL_RETRY_S
    bk.fill(w.db, rows, search=lambda row, *a: seen.append(row["id"]) or {"unsure": True, "candidates": [
        {"nzb": make_nzb([row["id"] + "@t"]), "title": "x", "resolution": 1080}]}, **{**kw, "archive": lambda r, n, t: r["id"]})
    assert len(seen) == 7
    seen.clear()  # an NZB that has to wait a day says nothing about the next file
    kw["now"] += bk.FILL_RETRY_S
    from offload.qualify import NZB_WAITS
    bk.fill(w.db, rows, search=lambda row, *a: seen.append(row["id"]) or {"unsure": True, "why": {NZB_WAITS: 1}}, **kw)
    assert len(seen) == 7


SMALLER, NO_DV = "a noticeably smaller picture than ours by its size", "it lacks the Dolby Vision ours has"


def _refusals(w, bk, ts=900.0):
    """a movie whose three backups all failed their proof: two on facts that stay, one on an import"""
    row, = _offloaded(w, bk, ("m", "movie", 0, {}))
    es = [bk.new_entry(f"r{k}.nzb", b"%d" % k) for k in range(3)]
    for e, why in zip(es, (SMALLER, NO_DV, "it cannot be imported or read (ImportFailed: missing_articles)")):
        e["proven"] = {"ok": False, "why": why, "durable": False, "ts": ts}
    w.st.kv_set(w.db, bk.KEY + "m", {"list": es, "dead": [], "size": 1000})  # as the versions before wrote it
    return row


def test_a_refused_release_holds_none_of_the_three_places_and_is_not_taken_or_proved_again(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    from offload import backups as bk
    row, asked = _refusals(w, bk), []
    w.st.kv_set(w.db, bk.NEXT + "m", 800.0 + bk.FILL_RETRY_S)  # searched, then refused: its next releases are not a month away
    monkeypatch.setattr(bk, "_ids", lambda paths: frozenset(paths))

    def search(row, exclude, need, over):
        asked.append((need, {"r0.nzb", "r1.nzb", "r2.nzb"} <= exclude))
        return {"why": {"articles gone": 2, "another cut by its name": 1},
                "candidates": [{"nzb": make_nzb([f"n{k}@t"]), "title": f"n{k}", "resolution": 1080} for k in range(need)]}
    kw = dict(search=search, archive=lambda r, n, t: t + ".nzb", day=(100, 1000))
    bk.fill(w.db, [row], now=1000.0, **kw)
    assert asked == [(3, True)]
    assert [e["nzb"] for e in bk.load(w.db, row)][:3] == ["n0.nzb", "n1.nzb", "n2.nzb"]
    assert {e["nzb"] for e in bk.load(w.db, row)[3:]} == {"r0.nzb", "r1.nzb", "r2.nzb"}  # remembered, and a rebuild's last resort
    assert w.st.kv_get(w.db, bk.WHY + "m") == {"articles gone": 2, "another cut by its name": 1}
    bk.fill(w.db, [row], now=2000.0, **kw)
    assert len(asked) == 1  # three to prove: nothing to search for, and no refusal since
    proved, later = [], 900.0 + bk.PROVE_RETRY_S
    said = {"n0.nzb": {"ok": False, "why": SMALLER}, "n1.nzb": {"ok": True, "crc": True}}
    for _ in range(6):
        bk.prove_some(w.db, [row], lambda row, p: proved.append(p) or said.get(p, {"ok": False, "why": "a stretch cannot be read (OSError)"}),
                      now=later)
    assert sorted(proved) == ["n0.nzb", "n1.nzb", "n2.nzb", "r2.nzb"]  # what can change is asked again, the refused never
    bk.fill(w.db, [row], now=later + 1, **kw)
    assert asked[1:] == [(2, True)]


def test_releases_of_another_cut_are_all_remembered(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    from offload import backups as bk
    row, = _offloaded(w, bk, ("m", "movie", 1, {}))
    for k in range(12):
        bk.add(w.db, row, [bk.new_entry(f"cut{k}.nzb", b"c%d" % k)])
        bk.set_proof(w.db, row, f"cut{k}.nzb", {"ok": False, "why": "another cut: its run time differs by 600 s", "durable": True})
    asked = []
    monkeypatch.setattr(bk, "_ids", lambda paths: frozenset(paths))
    bk.fill(w.db, [row], search=lambda row, exclude, need, over: asked.append((need, exclude)) or {}, archive=None, now=1000.0, day=(100, 1000))
    assert asked[0][0] == 2 and {f"cut{k}.nzb" for k in range(12)} <= asked[0][1]


def test_a_refused_release_is_not_imported_again_by_a_swap_but_still_helps_a_viewer(tmp_path, monkeypatch):
    w, d = _prove_world(tmp_path, monkeypatch, same_cut="a noticeably smaller picture: 1.00 GB hevc against our 9.00 GB hevc")
    from offload import backups as bk
    bk.save(w.db, w.row, [bk.new_entry("plan.nzb")])
    swap = dataclasses.replace(d, plex_idle=lambda: True)
    bk.set_proof(w.db, w.row, "plan.nzb", w.sub.prove_backup(w.db, w.row, swap, "plan.nzb"))
    row, n = w.st.get(w.db, w.row["id"]), len(w.importer.calls)
    assert row["nzb_path2"] == "plan.nzb"  # still the way back for a file whose own upload dies
    assert not w.sub.choose(w.db, row, swap, True)["ok"] and len(w.importer.calls) == n
    monkeypatch.setattr(w.sub, "same_cut", lambda own, new, d, **k: None)
    assert w.sub.choose(w.db, row, d, True)["path"] == "plan.nzb"


def test_the_nightly_check_leaves_a_refused_release_alone_while_another_stands_ready(tmp_path, monkeypatch):
    e = Env(tmp_path, ["Alpha"])
    try:
        rid = f"{0:016x}"
        monkeypatch.setattr(wbk, "fill", lambda db, rows, **k: None)
        es = _set(e, rid, [["alt-Alpha@t"], ["gone-Alpha@t"]], tmp_path)
        es[1]["proven"] = {"ok": False, "why": NO_DV, "ts": 1.0}
        e.run()
        assert [x["nzb"] for x in e.state.kv[f"backups:{rid}"]["list"]] == [x["nzb"] for x in es]
        es[0]["proven"] = es[1]["proven"]  # alone it is still the way back: looked at, and no alarm
        e.state.kv[f"backups:{rid}"] = {"list": es[:1], "dead": []}
        e.state.rows[rid]["last_check_ts"] = None
        assert e.run() == []
    finally:
        e.close()


def test_an_nzb_that_has_to_wait_a_day_is_named_so_and_the_other_listings_are_still_tried(tmp_path, monkeypatch):
    from tiering.offload import qualify as q
    e = Env(tmp_path, ["Alpha"], alts=[])
    try:
        row, real = e.state.rows[f"{0:016x}"], e.indexers.fetch_nzb_ids
        e.nz.releases.update({k: {"title": f"Alpha.2020.1080p.WEB-DL-{k}", "nzb": make_nzb([f"{k}@t"])} for k in ("A1", "B2")})

        def fetch(rel):
            if rel.title.endswith("A1"):
                raise nz.NzbWait("x")
            return real(rel)
        monkeypatch.setattr(e.indexers, "fetch_nzb_ids", fetch)
        sc = q.score_restore(row, e.indexers, frozenset({"own"}), verify=lambda raw: True)
        assert sc["why"] == {q.NZB_WAITS: 1} and sc["count"] == 1 and sc["unsure"]
    finally:
        e.close()


def hook():
    """(NewznabClient.counted of a client without requests, a function that downloads one NZB through it)"""
    now = []

    @contextlib.contextmanager
    def counted(count):
        now.append(count)
        yield
        now.pop()

    def book():
        now[-1](False)
        now[-1](True)
    return counted, book


def _grabs(book, n, err):
    """How many of `n` NZBs come before the top-up refuses one."""
    for k in range(n):
        try:
            book()
        except err:
            return k
    return n


def test_a_file_takes_25_nzbs_of_a_night_or_10_minutes_and_comes_again_after_the_others(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    from offload import backups as bk, newznab
    rows = _offloaded(w, bk, *((k, "movie", 1, {}) for k in "abc"))
    (counted, book), got, t = hook(), [], [0.0]

    def search(row, ids, need, over):
        n = _grabs(book, {"a": 200, "b": 3, "c": 25}[row["id"]], newznab.GrabBudgetSpent)
        got.append((row["id"], n, over()))  # kept NZBs are still looked at
        t[0] += 700.0 if row["id"] == "b" else 1.0
        if row["id"] == "b":
            assert over() and _grabs(book, 5, newznab.GrabBudgetSpent) == 0
        return {"unsure": row["id"] != "c", "why": {}}
    kw = dict(search=search, archive=None, day=(6000, 7300), counted=counted, clock=lambda: t[0])
    assert bk.fill(w.db, rows, now=1e6, **kw) == 3
    assert got == [("a", 25, False), ("b", 3, False), ("c", 25, False)]
    assert w.st.kv_get(w.db, bk.GRABBED) == [1e6, 53]
    assert [w.st.kv_get(w.db, bk.NEXT + k) for k in "abc"] == [1e6, 1e6, 1e6 + bk.FILL_RETRY_S]
    _offloaded(w, bk, ("d", "movie", 1, {}))
    got.clear()
    bk.fill(w.db, [*rows, w.st.get(w.db, "d")], now=1e6 + 86400, **{**kw, "search": lambda row, *a: got.append(row["id"]) or {}})
    assert got == ["d", "a", "b"]  # the one never searched first


def test_files_that_take_their_whole_share_do_not_end_the_night(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    from offload import backups as bk, newznab
    rows = _offloaded(w, bk, *((f"m{k}", "movie", 1, {}) for k in range(bk.UNSURE_MAX + 2)))
    counted, book = hook()
    assert bk.fill(w.db, rows, now=1e6, archive=None, day=(6000, 7300), counted=counted, search=lambda *a: {
        "unsure": _grabs(book, 99, newznab.GrabBudgetSpent) == 25}) == len(rows)


def test_a_kill_or_a_stop_inside_a_search_loses_no_download(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    from offload import backups as bk, newznab
    rows = _offloaded(w, bk, ("a", "movie", 1, {}), ("b", "movie", 1, {}))
    (counted, book), stop = hook(), [False]

    def killed(*a):
        _grabs(book, 7, newznab.GrabBudgetSpent)
        raise KeyboardInterrupt
    kw = dict(archive=None, day=(6000, 7300), counted=counted)
    with pytest.raises(KeyboardInterrupt):
        bk.fill(w.db, rows, search=killed, now=1e6, **kw)
    assert w.st.kv_get(w.db, bk.GRABBED) == [1e6, 7]

    def stopped(row, ids, need, over):
        _grabs(book, 2, newznab.GrabBudgetSpent)
        stop[0] = True
        assert over() and _grabs(book, 5, newznab.GrabBudgetSpent) == 0  # asked before every release
        return {"unsure": True}
    assert bk.fill(w.db, rows, search=stopped, now=1e6 + 9, stop=lambda: stop[0], **kw) == 1
    assert w.st.kv_get(w.db, bk.GRABBED) == [1e6, 9]


def test_a_release_found_gone_is_not_asked_for_again_the_next_night_and_kept_nzbs_come_first(tmp_path, monkeypatch):
    e = Env(tmp_path, ["Alpha"], alts=[])
    try:
        rid = f"{0:016x}"
        _set(e, rid, [["b0-Alpha@t"]], tmp_path)
        for srv in (e.prim, e.sec):
            srv.ids |= {"b0-Alpha@t", "new@t"}
        for k in range(4):
            e.nz.releases[f"gone{k}"] = {"title": f"Alpha.2020.1080p.WEB-DL-A{k}", "nzb": make_nzb([f"gone{k}@t"])}
        order, real = [], nz.NewznabClient.fetch_nzb_ids
        monkeypatch.setattr(nz.NewznabClient, "fetch_nzb_ids", lambda self, rel: order.append(rel.title[-2:]) or real(self, rel))
        monkeypatch.setattr(nz.NewznabClient, "kept", lambda self, rel: rel.title.endswith("A3"))
        monkeypatch.setattr(wbk, "fill_caps", lambda day: (20, 500, 900))
        e.run()
        assert order == ["A3", "A0", "A1", "A2"] and len(e.state.kv[wbk.GONE + rid][1]) == 4 and wbk.load(None, e.state.rows[rid], e.state)
        asked = []
        monkeypatch.setattr(weekly, "stat_nzb_bytes", lambda raw, *a: asked.append(raw) or "ok")
        e.nz.releases["new"] = {"title": "Alpha.2020.1080p.WEB-DL-B9", "nzb": make_nzb(["new@t"])}
        e.state.kv[wbk.NEXT + rid] = 0
        e.indexers = nz.NewznabClient([nz.Indexer("one", e.nz.url, "nzkey")])
        e.run(now=DAY15 + 86400)
        assert asked == [make_nzb(["new@t"])] and len(wbk.load(None, e.state.rows[rid], e.state)) == 2
        e.state.kv[wbk.NEXT + rid] = 0
        e.run(now=DAY15 + 31 * 86400)
        assert asked[1:] == [make_nzb(["gone3@t"])]  # after a month they are asked for again
    finally:
        e.close()


@pytest.mark.parametrize("then", ["goes on", "is not listed any more"])
def test_an_import_that_takes_too_long_is_the_only_one_of_the_night_and_ends_well(tmp_path, monkeypatch, then):
    from fakes_intake import APIKEY, FakeAltMount
    from tiering.offload import altmount
    e, am = Env(tmp_path, ["Alpha", "Bravo"], alts=[]), FakeAltMount("/mnt/am/x.mkv", pending_polls=10 ** 9)
    try:
        ids, t, order = [f"{k:016x}" for k in range(2)], [0.0], []
        (tmp_path / "stub").write_bytes(bytes(1000))
        for rid, n in zip(ids, e.names):
            _set(e, rid, [[f"b-{n}@t"]], tmp_path)
            e.state.rows[rid]["stub_path"] = str(tmp_path / "stub")
            e.nz.releases[f"same-{n}"] = {"title": f"{n}.2020.1080p.BluRay-GRP", "nzb": make_nzb([f"same-{n}@t"], seg_bytes=1000)}
            for srv in (e.prim, e.sec):
                srv.ids |= {f"b-{n}@t", f"same-{n}@t"}
        e.nz.releases["more-Alpha"] = {"title": "Alpha.2020.1080p.BluRay-GRP", "nzb": make_nzb(["more-Alpha@t"], seg_bytes=1000)}
        for srv in (e.prim, e.sec):
            srv.ids.add("more-Alpha@t")
        monkeypatch.setattr(wbk, "fill_caps", lambda day: (20, 500, 900))
        monkeypatch.setattr(weekly, "spot_ok", lambda *a, **k: True)
        monkeypatch.setattr(weekly.ops, "same_chunks", lambda *a: True)
        real = weekly._search
        monkeypatch.setattr(weekly, "_search", lambda ix, ident, n: order.append(ident["title"]) or real(ix, ident, n))
        c = altmount.ImportClient(am.url, APIKEY, mount_path="/mnt/am", poll_interval=5, clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s))

        def night(k):
            e.indexers = nz.NewznabClient([nz.Indexer("one", e.nz.url, "nzkey")])
            order.clear()
            e.run(importer=c, manifest_dir="/man", reader=type("R", (), {"size": lambda self, p: 1000})(), now=DAY15 + k * 86400,
                  uses_path=lambda p: any(p == r.get("twin_remote_path") for r in e.state.rows.values()))
        late = wbk.Late(None, 0, e.state)
        for srv in (e.prim, e.sec):
            srv.ids |= {"f1@t", "f2@t", "f3@t"}
        _set(e, ids[1], [["f1@t"], ["f2@t"], ["f3@t"]], tmp_path)  # wants nothing but a twin
        night(0)
        (job, rid, _, _), = late.all().values()
        assert order == ["Alpha"] and len(am.jobs) == 1 and rid == ids[0] and t[0] == weekly.TOPUP_IMPORT_S
        assert weekly.content_key(am.uploads[0][1]) not in [b["hash"] for b in wbk.load(None, e.state.rows[rid], e.state)]  # it is no backup
        assert e.state.kv[wbk.NEXT + ids[1]] == DAY15  # due again the next night
        _set(e, ids[1], [["b-Bravo@t"]], tmp_path)
        e.state.kv[wbk.NEXT + ids[1]] = 0  # never searched: still behind the one whose import goes on
        if then == "goes on":
            am.pending_polls = 0
            night(1)
            assert order == ["Alpha", "Bravo"] and len(am.uploads) == 2 and am.deleted == []
            assert e.state.rows[rid]["twin_remote_path"] == "/x.mkv" and late.all() == {}
            return
        e.nz.releases.clear()
        night(1)
        assert am.deleted == [] and [v[0] for v in late.all().values()] == [job]  # not finished: it could not be removed
        am.pending_polls = 0
        night(2)
        assert am.deleted == [job] and late.all() == {} and len(am.jobs) == 1
        late.now, late.rid = DAY15, rid
        late.begin(b"one that altmount forgot", "0" * 32)
        night(2)
        assert late.all()
        night(3)
        assert late.all() == {} and am.deleted == [job]
    finally:
        am.close()
        e.close()


def test_an_upload_that_lacks_only_par2_is_a_backup_and_not_gone_for_a_month(tmp_path, monkeypatch):
    import test_usenet_read as TU
    e = Env(tmp_path, ["Alpha"], alts=[])
    try:
        rid = f"{0:016x}"
        _set(e, rid, [["b0-Alpha@t"]], tmp_path)
        for srv in (e.prim, e.sec):
            srv.ids |= {"b0-Alpha@t", "a@t", "p1@t"}
        up = {"PAR2": TU.nzb_of(("&quot;f.mkv&quot;", ["a@t"], 100), ("&quot;f.vol0+1.par2&quot;", ["p0@t"], 9)),
              "FILM": TU.nzb_of(("&quot;f.mkv&quot;", ["b@t"], 100), ("&quot;f.vol0+1.par2&quot;", ["p1@t"], 9))}
        e.nz.releases.update({k: {"title": f"Alpha.2020.1080p.WEB-DL-{k}", "nzb": raw} for k, raw in up.items()})
        e.run()
        assert e.state.kv[wbk.GONE + rid][1] == [weekly.content_key(up["FILM"])]
        kept = [gzip.open(b["nzb"]).read() for b in e.state.kv[f"backups:{rid}"]["list"]]
        assert len(kept) == 2 and sum(b">a@t<" in raw for raw in kept) == 1  # the one it had, and PAR2
    finally:
        e.close()


def test_the_top_ups_of_a_day_download_500_nzbs_at_most(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    from offload import backups as bk, newznab
    monkeypatch.setattr(bk, "ROW_GRABS", 200)
    rows = _offloaded(w, bk, *((k, "movie", 1, {}) for k in "abcd"))
    (counted, book), got, seen = hook(), [0], []

    def search(row, ids, need, over):
        seen.append(row["id"])
        got[0] += _grabs(book, 200, newznab.GrabBudgetSpent)
        return {}
    kw = dict(search=search, archive=None, day=(6000, 7300), counted=counted)
    bk.fill(w.db, rows, now=1e6, **kw)
    assert seen == ["a", "b", "c"] and got[0] == bk.NIGHT_GRABS
    bk.fill(w.db, rows, now=1e6 + 3600, **kw)  # a second run the same night
    assert len(seen) == 3
    bk.fill(w.db, rows, now=1e6 + 86400, **kw)
    assert seen[3:] == ["d"]


def test_the_very_same_file_is_looked_for_first_and_becomes_the_twin(tmp_path, monkeypatch):
    e = Env(tmp_path, ["Alpha"])
    try:
        rid = f"{0:016x}"
        _set(e, rid, [[f"b{k}-Alpha@t"] for k in range(3)], tmp_path)  # a full list
        for srv in (e.prim, e.sec):
            srv.ids |= {f"b{k}-Alpha@t" for k in range(3)}
        e.state.rows[rid]["stub_path"] = "/stub"
        asked = []

        def find_twin(found, name, own, stub, **kw):
            asked.append((name, stub, kw["verify"](make_nzb(["alt-Alpha@t"])), kw["same"]("/twin")))
            return {"title": name, "nzb": make_nzb(["alt-Alpha@t"]), "remote_path": "/twin"}
        monkeypatch.setattr(weekly, "find_twin", find_twin)
        monkeypatch.setattr(weekly, "spot_ok", lambda raw, cfgs, pool=False, size=None: pool)  # the fake providers answer STAT alone
        monkeypatch.setattr(weekly.ops, "same_chunks", lambda reader, path, man, id: (path, man, id))
        monkeypatch.setattr(weekly, "score_with_packs", lambda *a, **k: pytest.fail("three backups are enough"))
        e.run(importer=object(), manifest_dir="/man")
        assert asked == [("Alpha.2020.1080p.BluRay-GRP", "/stub", True, ("/twin", "/man", rid))]
        row = e.state.rows[rid]
        assert row["twin_remote_path"] == "/twin" and os.path.exists(row["twin_nzb_path"])
        e.run(importer=object(), manifest_dir="/man", now=DAY15 + 31 * 86400)
        assert len(asked) == 1  # it has one
    finally:
        e.close()


def test_a_row_that_went_by_its_twins_gets_a_lost_one_back(tmp_path, monkeypatch):
    e = Env(tmp_path, ["Alpha"])
    try:
        rid = f"{0:016x}"
        _set(e, rid, [[f"b{k}-Alpha@t"] for k in range(3)], tmp_path)
        for srv in (e.prim, e.sec):
            srv.ids |= {f"b{k}-Alpha@t" for k in range(3)} | {"one-Alpha@t"}
        n1 = nz.archive_nzb(make_nzb(["one-Alpha@t"]), str(tmp_path / "arch"), "one")
        e.state.rows[rid].update(stub_path="/stub", twin_nzb_path=n1, twin_remote_path="/one")
        seen, sizes = [], []
        monkeypatch.setattr(weekly, "whole_copy", lambda raw, stats, where, size: sizes.append(size) or True)
        monkeypatch.setattr(weekly, "find_twin", lambda found, name, own, stub, **kw: seen.append("one-Alpha@t" in own) or kw["verify"](b"") and {
            "title": name, "nzb": make_nzb(["two-Alpha@t"]), "remote_path": "/two"})
        e.run(importer=object(), manifest_dir="/man")
        assert seen == []  # one is enough for any other row
        e.state.rows[rid]["sha256"] = "s"
        e.state.kv_set(None, wbk.BY_TWINS + rid, "s")
        monkeypatch.setattr(wbk, "load", lambda *a: [])  # no other backup at all: looked for all the same
        e.run(importer=object(), manifest_dir="/man", now=DAY15 + 31 * 86400)
        assert sizes == [e.state.rows[rid]["size"]] and seen == [True] and [r for r, _ in wbk.st.twins(e.state.rows[rid])] == ["/one", "/two"]
    finally:
        e.close()


def test_the_top_up_takes_nothing_worse_than_the_file(tmp_path, monkeypatch):
    e, fits = Env(tmp_path, ["Alpha"]), []
    try:
        _set(e, f"{0:016x}", [["b-Alpha@t"]], tmp_path)
        for srv in (e.prim, e.sec):
            srv.ids |= {"b-Alpha@t"}
        monkeypatch.setattr(weekly, "score_with_packs", lambda *a, fit=None, **k: fits.append(fit) or {})
        e.run()
        assert len(fits) == 1 and not fits[0].donor and fits[0].same_res
    finally:
        e.close()


def test_the_top_up_leaves_the_last_of_each_sites_budget_to_plays(tmp_path, monkeypatch):
    e, on = Env(tmp_path, ["Alpha"]), []
    try:
        @contextlib.contextmanager
        def background():
            on.append("in")
            yield set()
            on.append("out")
        monkeypatch.setattr(e.indexers, "background", background, raising=False)
        monkeypatch.setattr(wbk, "fill", lambda db, rows, **k: on.append("fill"))
        e.run()
        assert on == ["in", "fill", "out"]
    finally:
        e.close()


def test_proofs_for_fully_remote_files(tmp_path, monkeypatch):
    """both backups of a file in one night, those that can reach three copies first, movies before TV, for three hours"""
    w = TS.world(tmp_path, monkeypatch)
    from offload import backups as bk
    rows = _offloaded(w, bk, ("e2", "episode", 2, {}), ("m1", "movie", 1, {}), ("m2", "movie", 2, {}))
    seen, t = [], [0.0]

    def prove(row, path):
        seen.append(path)
        t[0] += 3600.0
        return {"ok": True}  # without checksums: asked again later
    assert bk.prove_some(w.db, rows, prove, now=1000.0, remote=True, clock=lambda: t[0]) == 3
    assert seen == ["m20.nzb", "m21.nzb", "e20.nzb"]
    later = 1000.0 + bk.PROVE_RETRY_S
    for n in (4, 1, 0):  # of a file with a backup never tried, that one first
        assert bk.prove_some(w.db, rows, lambda row, p: {"ok": True, "crc": True}, now=later, remote=True) == n


def test_a_stop_ends_the_check_before_any_top_up(tmp_path):
    e = Env(tmp_path, ["Alpha"])
    try:
        rid = f"{0:016x}"
        e.state.rows[rid]["nzb_path2"] = nz.archive_nzb(make_nzb(["alt-Alpha@t"]), str(tmp_path / "arch"), "X.WEB")
        done = []
        e.run(lost_hook=lambda lost, info: done.append(1), stop=lambda: bool(done))
        assert e.indexers.searches == 0 and e.indexers.grabs == 0
        assert wbk.NEXT + rid not in e.state.kv  # nothing was tried, so nothing waits for three days
    finally:
        e.close()


def test_a_night_tops_up_only_a_few_rows_those_with_the_fewest_backups_first(tmp_path):
    names = ["Alpha", "Bravo", "Charlie", "Delta"]
    e = Env(tmp_path, names)
    try:
        for k, n in enumerate(names):
            rid = f"{k:016x}"
            ids = [[f"alt-{n}@t"]] + ([[f"alt-{n}@t2"]] if n == "Alpha" else [])
            for i in ids:
                for x in i:
                    e.prim.ids.add(x)
                    e.sec.ids.add(x)
            es = []
            for j, i in enumerate(ids):
                p = nz.archive_nzb(make_nzb(i), str(tmp_path / "arch"), f"{n}.2020.1080p.WEB-DL-B{j}")
                es.append(wbk.new_entry(p, make_nzb(i)))
            e.state.rows[rid]["nzb_path2"] = es[0]["nzb"]
            e.state.kv[f"backups:{rid}"] = {"list": es, "dead": []}
        e.run()
        tried = sorted(int(k.split(":")[1], 16) for k in e.state.kv if k.startswith(wbk.NEXT))
        assert tried == [1, 2]  # two rows: the one-backup rows, in id order; Alpha (two) waits
    finally:
        e.close()


def test_a_row_searched_before_waits_behind_one_never_searched_and_the_oldest_search_goes_first(tmp_path):
    names = ["Alpha", "Bravo", "Charlie"]
    e = Env(tmp_path, names)
    try:
        for k, n in enumerate(names):
            rid = f"{k:016x}"
            p = nz.archive_nzb(make_nzb([f"alt-{n}@t"]), str(tmp_path / "arch"), f"{n}.2020.1080p.WEB-DL-B0")
            es = [wbk.new_entry(p, make_nzb([f"alt-{n}@t"]))]
            e.state.rows[rid]["nzb_path2"] = es[0]["nzb"]
            e.state.kv[f"backups:{rid}"] = {"list": es, "dead": []}
        # Alpha and Bravo were searched and stayed short (Bravo longer ago); both may be searched again
        e.state.kv[wbk.NEXT + f"{0:016x}"] = DAY15 - 100
        e.state.kv[wbk.NEXT + f"{1:016x}"] = DAY15 - 200
        e.run()
        tried = sorted(int(k.split(":")[1], 16) for k, v in e.state.kv.items()
                       if k.startswith(wbk.NEXT) and v > DAY15)
        assert tried == [1, 2]  # Charlie (never searched) and Bravo; Alpha, first by id, waits its turn
    finally:
        e.close()


@pytest.mark.parametrize("how", ["unsure", "raises"])
def test_a_row_whose_search_never_gets_an_answer_does_not_stop_the_rows_behind_it_every_night(tmp_path, how):
    names = ["Alpha", "Bravo"]
    e = Env(tmp_path, names)
    try:
        for k, n in enumerate(names):
            p = nz.archive_nzb(make_nzb([f"alt-{n}@t"]), str(tmp_path / "arch"), f"{n}.2020.1080p.WEB-DL-B0")
            e.state.rows[f"{k:016x}"]["nzb_path2"] = p
            e.state.kv[f"backups:{k:016x}"] = {"list": [wbk.new_entry(p, make_nzb([f"alt-{n}@t"]))], "dead": []}
        asked = []

        def search(row, exclude, need, over):
            asked.append(row["id"])
            if row["id"] == f"{0:016x}":  # Alpha: the same listing fails every night, and ends the night's top-up
                if how == "raises":
                    raise nz.NewznabError("no answer")
                return {"candidates": [], "unsure": True}
            return {"candidates": []}
        for night in range(3):
            wbk.fill(None, list(e.state.rows.values()), search=search, archive=None, now=DAY15 + night * 86400, s=e.state)
        assert asked == [f"{0:016x}", f"{1:016x}", f"{0:016x}", f"{0:016x}"]  # Bravo's turn came; Alpha still asked nightly
    finally:
        e.close()


# ---- a loss found at night

def _night(tmp_path, monkeypatch, proven=True, ruled_out=True, **kw):
    w = TS.world(tmp_path, monkeypatch, **kw)
    h = TR.runner_for(tmp_path, monkeypatch, w)
    from offload import backups as bk
    if proven:
        bk.set_proof(w.db, w.row, "plan.nzb", {"ok": True, "facts": {}, "spots": [0]})
    monkeypatch.setattr(bk, "par2_ruled_out", lambda *a, **k: ruled_out)
    h.rd, h.pending = [], {}
    h.run.redownloader = lambda: type("Rd", (), {"pending": lambda self, db: h.pending, "process": lambda self, db, lost, info, now=None: h.rd.append(lost)})()
    return w, h, [{"id": OLD, "title": "Movie", "articles": 3}]


def test_a_loss_with_a_proven_backup_swaps_the_same_night_and_keeps_the_old_stub(tmp_path, monkeypatch):
    w, h, lost = _night(tmp_path, monkeypatch)
    h.run.flagged.add(OLD)
    assert h.run._night_swaps(w.db, lost, {}) == []
    h.run.join()
    assert TR.owner_id(w) != OLD and h.calls == [OLD] and h.rd == []
    assert os.path.exists(w.row["stub_path"])  # the old release's stub: an undo and an open player still work
    assert OLD not in h.run.flagged and OLD not in h.run.night_swaps


def test_a_fully_remote_file_does_not_wait_for_a_repair_and_its_new_copy_has_a_normal_head_and_keeps_the_others(tmp_path, monkeypatch):
    import json
    w, h, lost = _night(tmp_path, monkeypatch, ruled_out=False)
    from offload import backups as bk, ops as oops
    man = oops.manifest_path(w.deps.manifest_dir, OLD)
    was = json.load(open(man)) if os.path.exists(man) else {}
    with open(man, "w") as f:
        json.dump({**was, "small": True}, f)
    bk.add(w.db, w.row, [{**bk.new_entry("good.nzb", b"g"), "proven": {"ok": True, "crc": True}},
                         {**bk.new_entry("bad.nzb", b"b"), "proven": {"ok": False}}])
    monkeypatch.setattr(oops, "small_start", lambda size, ms: oops.MIB)
    assert h.run._night_swaps(w.db, lost, {}) == []
    h.run.join()
    new = w.st.get(w.db, TR.owner_id(w))
    assert new["id"] != OLD and new["head_len"] > oops.MIB  # the night cuts it down later, after its own three-copy gate
    assert not oops.is_small(w.deps.manifest_dir, new["id"])
    assert [(e["nzb"], e["proven"]) for e in bk.load(w.db, new)] == [("good.nzb", None)]


def test_a_loss_without_a_proven_backup_goes_the_old_way(tmp_path, monkeypatch):
    w, h, lost = _night(tmp_path, monkeypatch, proven=False)
    assert h.run._night_swaps(w.db, lost, {}) == lost
    assert h.calls == [] and TR.owner_id(w) == OLD


@pytest.mark.parametrize("what", ["reader", "par2", "torrent", "trouble"])
def test_no_night_swap_while_anyone_reads_or_a_cheaper_copy_may_exist(tmp_path, monkeypatch, what):
    w, h, lost = _night(tmp_path, monkeypatch, ruled_out=what != "par2")
    info = {}
    if what == "reader":
        h.deps.open_holders = lambda p: [4242]  # a player or a download has the stub open
    elif what == "torrent":
        h.run.torrent_twin = None
        monkeypatch.setattr("offload.runner.torrent.twin_of", lambda db, id: {"hash": "x"})
    else:
        info = {"provider_trouble": what == "trouble"}
    assert h.run._night_swaps(w.db, lost, info) == lost
    h.run.join()
    assert h.calls == [] and TR.owner_id(w) == OLD


def test_a_night_swap_that_does_not_happen_hands_the_row_to_the_redownload_flow(tmp_path, monkeypatch):
    w, h, lost = _night(tmp_path, monkeypatch, found=None)  # nothing else on the indexers
    w.stat[b"p1,p2"] = "missing"  # the backup died after its proof
    assert h.run._night_swaps(w.db, lost, {}) == []
    h.run.join()
    assert TR.owner_id(w) == OLD and h.rd == [lost] and OLD not in h.run.night_swaps


def test_par2_is_ruled_out_only_without_recovery_data(tmp_path):
    from tiering.offload import state as st
    db = st.open_db(str(tmp_path / "s.db"))
    row = {"id": "x", "nzb_path": "n"}
    assert wbk.par2_ruled_out(db, row, lambda p: make_nzb(["a@t"]))  # no .par2 volume in it
    assert not wbk.par2_ruled_out(db, row, lambda p: (_ for _ in ()).throw(OSError()))  # unreadable: not ruled out


def test_a_failed_night_swap_with_no_redownloader_still_tells_the_owner(tmp_path, monkeypatch):
    w, h, lost = _night(tmp_path, monkeypatch, found=None)
    w.stat[b"p1,p2"] = "missing"
    h.run.redownloader = lambda: None
    assert h.run._night_swaps(w.db, lost, {}) == []
    h.run.join()
    assert [a["id"] for a in RP.alerts(h) if a["kind"] == "lost_file"] == [OLD]


def test_a_mass_loss_is_not_a_night_of_swaps(tmp_path, monkeypatch):
    w, h, lost = _night(tmp_path, monkeypatch)
    many = lost + [{"id": f"{k:016x}", "title": "x", "articles": 1} for k in range(h.run.cfg.redownload_max)]
    assert h.run._night_swaps(w.db, many, {}) == many  # the re-download flow's mass guard judges them
    h.pending = {m["id"]: {} for m in many[1:]}  # earlier nights found those, nothing mended them yet
    assert h.run._night_swaps(w.db, lost, {}) == lost
    h.run.join()
    assert h.calls == [] and TR.owner_id(w) == OLD


def test_the_proofs_run_after_the_check_is_done_on_a_thread_of_their_own(tmp_path, monkeypatch):
    import threading
    w = TS.world(tmp_path, monkeypatch)
    h = TR.runner_for(tmp_path, monkeypatch, w)
    who = []
    from offload import nntp_stat as ns  # the copy the runner itself uses
    lanes = []
    h.deps.prove_backup = lambda db, row, path: (who.append(threading.current_thread()),
                                                 lanes.append(("proof", ns._LIM.__dict__.get("lane", "now")))) and {"ok": True}
    h.deps.weekly = lambda db: lanes.append(("check", ns._LIM.__dict__.get("lane", "now")))
    h.run._weekly_worker()
    assert not h.run.weekly_running  # a proof that hangs cannot keep the check (and the demotes behind it) waiting
    h.run.join()
    assert len(who) == 1 and who[0] is not threading.current_thread()
    assert lanes == [("check", "later"), ("proof", "later")]  # neither takes the links an offload waits for


def test_a_proof_that_could_not_be_checked_is_no_verdict(tmp_path, monkeypatch):
    w, d = _prove_world(tmp_path, monkeypatch)
    from offload import backups as bk
    w.stat[b"p1,p2"] = "unchecked"  # a provider did not answer
    assert bk.prove_some(w.db, [w.row], lambda row, p: w.sub.prove_backup(w.db, row, d, p)) == 0
    assert bk.best_proven(w.db, w.row) is None
    assert (w.st.kv_get(w.db, "backups:" + w.row["id"]) or {}).get("list") in (None, [])  # nothing was recorded


def test_a_torrent_only_rows_short_list_is_topped_up_beside_its_restore_nzb(tmp_path):
    e = Env(tmp_path, ["Alpha"])
    try:
        rid = f"{0:016x}"
        n2 = nz.archive_nzb(make_nzb(["alt-Alpha@t"]), str(tmp_path / "arch"), "Alpha.2020.1080p.WEB-DL-ALT")
        e.state.rows[rid].update(nzb_path=None, remote_path="/torrent/abc", nzb_path2=n2)
        e.nz.releases["alt2-Alpha"] = {"title": "Alpha.2020.1080p.WEB-DL-ALT2", "nzb": make_nzb(["alt2-Alpha@t"])}
        e.prim.ids.add("alt2-Alpha@t")
        e.sec.ids.add("alt2-Alpha@t")
        assert e.run() == []
        rec = e.state.kv[f"backups:{rid}"]
        assert len(rec["list"]) > 1 and all(x["nzb"].startswith(str(tmp_path / "arch")) for x in rec["list"])
        assert any(x[:2] == (rid, "backup_added") for x in e.state.events)
    finally:
        e.close()


def test_a_hindrance_while_looking_for_the_same_file_is_not_a_months_answer(tmp_path, monkeypatch):
    e = Env(tmp_path, ["Alpha"])
    try:
        rid = f"{0:016x}"
        _set(e, rid, [[f"b{k}-Alpha@t"] for k in range(3)], tmp_path)
        for srv in (e.prim, e.sec):
            srv.ids |= {f"b{k}-Alpha@t" for k in range(3)}
            srv.ids |= {"2-Alpha@t", "3-Alpha@t"}
        e.state.rows[rid].update(stub_path="/stub", sha256="s")
        e.state.kv_set(None, wbk.BY_TWINS + rid, "s")
        asked, summary = [], {}

        def find_twin(*a, unsure, **kw):
            asked.append(1)
            if len(asked) == 1:
                unsure["altmount_suspect"] = "key"
                return None
            return {"title": "x", "nzb": make_nzb([f"{len(asked)}-Alpha@t"]), "remote_path": f"/{len(asked)}"} if len(asked) < 4 else None
        monkeypatch.setattr(weekly, "find_twin", find_twin)
        for night in range(6):
            e.run(importer=object(), manifest_dir="/man", now=DAY15 + night * 86400, summary=summary)
        assert summary["suspect"] == {rid: "key"}  # the runner doubts that upload when the night is over
        assert len(asked) == 3 and len(wbk.st.twins(e.state.rows[rid])) == 2  # asked every night until it had both
    finally:
        e.close()
