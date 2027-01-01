"""The short start (TIERING_SHORT_START_S): who gets it, the runner's questions before a cut, the night's own step, the
by-hand command, a fresh offload, a born import and the swap queue."""
import contextlib
import dataclasses
import json
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_born as TB  # noqa: E402
import test_shorten as SH  # noqa: E402
import test_swapqueue as SQ  # noqa: E402
from test_ops import ID  # noqa: E402
from test_runner import GB, NIGHT, NOON, Res, World, _timed_movie  # noqa: E402
from offload import ops as oops, runner as orunner, shortstart as oshort  # noqa: E402  # test_runner's and test_born's own copy
from tiering.offload import ops, plex_watch, runner, shortstart  # noqa: E402
from tiering.offload import state as st  # noqa: E402
from tiering.offload import substitute as sub  # noqa: E402

DAY = 86400
OLD = 200 * DAY  # longer ago than the 182 days
OK = {"a": {"status": "ok", "missing_ids": [], "missing": 0}}
GONE = {"a": {"status": "missing", "missing_ids": ["x"], "missing": 1}}


# ---- the rule

def test_last_seen_is_the_newest_of_added_and_any_accounts_play(monkeypatch):
    meta, hist = {"addedAt": 100}, []
    asked = []
    monkeypatch.setattr(plex_watch, "_get", lambda path: asked.append(path) or {"Metadata": [meta]})
    monkeypatch.setattr(plex_watch, "_paged", lambda path, q, whole: asked.append((path, q)) or hist)
    assert plex_watch.last_seen("7") == 100
    assert asked == ["/library/metadata/7", ("/status/sessions/history/all", "metadataItemID=7")]  # no accountID: everyone
    meta["lastViewedAt"] = 200
    assert plex_watch.last_seen("7") == 200
    hist += [{"ratingKey": 7, "viewedAt": 300, "accountID": 5}, {"ratingKey": "8", "viewedAt": 900}]
    assert plex_watch.last_seen("7") == 300
    hist.append({"ratingKey": "7"})  # a play without its time
    with pytest.raises(KeyError):
        plex_watch.last_seen("7")
    hist.pop()
    del meta["addedAt"]
    with pytest.raises(KeyError):
        plex_watch.last_seen("7")


def test_a_history_that_ends_early_is_no_answer(tmp_path, monkeypatch):
    now, pages = 1e9, [{"Metadata": [{"ratingKey": "7", "viewedAt": 5}], "totalSize": 2}, {"totalSize": 2}]
    monkeypatch.setattr(plex_watch, "_get", lambda path, params=None, start=None, size=None, token=None:
                        {"Metadata": [{"addedAt": 100}]} if start is None else pages[start])
    db = st.open_db(tmp_path / "s.db")
    assert shortstart.unquiet(db, "7", now) != ""
    pages[1]["Metadata"] = [{"ratingKey": "7", "viewedAt": 6}]
    assert shortstart.unquiet(db, "7", now) == ""
    pages[1] = {"totalSize": 2}
    assert len(plex_watch._paged("/library/onDeck")) == 1  # the other lists are read as before


def test_quiet_is_182_days_without_a_play_and_a_silent_plex_is_not_quiet(tmp_path, monkeypatch):
    db, now = st.open_db(tmp_path / "s.db"), 1e9
    monkeypatch.setattr(plex_watch, "last_seen", lambda rk: now - 182 * DAY)
    assert shortstart.unquiet(db, "1", now) == ""
    st.merge_last_plays(db, {"1": now - 181 * DAY})  # our own record, when Plex's history was wiped
    assert "watched" in shortstart.unquiet(db, "1", now) and shortstart.unquiet(db, "2", now) == ""
    monkeypatch.setattr(plex_watch, "last_seen", lambda rk: now - 181 * DAY)
    assert "watched or added" in shortstart.unquiet(db, "2", now)
    assert "does not know" in shortstart.unquiet(db, None, now)

    def down(rk):
        raise plex_watch.PlexError("HTTP 500")
    monkeypatch.setattr(plex_watch, "last_seen", down)
    assert "did not say" in shortstart.unquiet(db, "2", now)


@pytest.mark.parametrize("detail, want", [
    (OK, True), (GONE, False), ({}, False), ({**GONE, "b": OK["a"]}, True),
    ({"a": {"status": "unchecked", "missing_ids": None}}, False),
    ({**GONE, "b": {"status": "unchecked", "missing_ids": None}}, False),
    ({**GONE, "b": {"status": "missing", "missing_ids": ["y"], "missing": 1}}, True),  # each has what the other lacks
    ({**GONE, "b": {"status": "missing", "missing_ids": ["x", "y"], "missing": 2}}, False),
    ({**GONE, "b": {"status": "missing", "missing_ids": ["y"], "missing": 300}}, False),  # the rest is not listed
    ({"a": {"status": "missing", "missing_ids": None, "nzb_bad": True}}, False),
])
def test_found_means_every_article_is_on_some_provider(detail, want):
    assert shortstart.found(detail) is want


# ---- the runner's questions, on a real offloaded row

@pytest.fixture
def rig(tmp_path, monkeypatch):
    e = SH.offloaded(tmp_path / "a")
    st.upsert(e.db, {"id": ID, "play_ms": SH.PLAY_MS, "nzb_path": "/n/own.nzb", "nzb_path2": "/n/other.nzb"})
    cfg = runner.Config(db=str(e.root / "state.db"), manifests=str(e.root / "manifests"), apply=True, short_start_s=300.0)
    e.stats, e.detail = [], {}
    deps = runner.Deps(st, None, None, None, None, open_holders=lambda p: [],
                       stat_each=lambda p: e.stats.append(p) or e.detail.get(p, OK))
    e.r = runner.Runner(cfg, deps)
    e.r._plex_idle = lambda row: True
    e.seen = [e.r.clock() - OLD]
    monkeypatch.setattr(plex_watch, "last_seen", lambda rk: e.seen[0] if len(e.seen) == 1 else e.seen.pop(0))
    monkeypatch.setattr(ops, "tierfs_head", SH.loaded_head(e))
    monkeypatch.setattr(ops, "scan_open_holders", lambda p, **kw: [])
    yield e
    e.db.close()


def test_a_quiet_movie_with_a_spare_is_cut(rig):
    head = st.get(rig.db, ID)["head_len"]
    r = rig.r._shorten(rig.db, ID, True, 300.0)
    assert r.ok, r
    SH.assert_short(rig, head)
    assert rig.stats == ["/n/own.nzb", "/n/other.nzb"]  # asked twice (before the read, before the punch), checked once


def _row(**kw):
    return lambda e, m: st.upsert(e.db, {"id": ID, **kw})


def _in(name):
    def fn(e, m):
        s = getattr(e.r, name)
        s.update({ID: 1}) if isinstance(s, dict) else s.add(ID)
    return fn


def _swap(key, rec):
    return lambda e, m: sub._put(e.db, key, rec["nid"], rec)


def _seen(*days):
    return lambda e, m: e.seen.__setitem__(slice(None), [e.r.clock() - d * DAY for d in days])


@pytest.mark.parametrize("change, why", [
    (_row(state="failed"), "not an offloaded row"),
    (_row(kind="episode"), "not an offloaded movie"),
    (lambda e, m: m.setattr(runner, "_test_row", lambda id: True), "a test owns"),
    *[(_in(s), "under way") for s in ("promote_running", "replacing", "switching", "night_swaps", "grabbing", "page_fix",
                                      "page_wait", "stitching", "flagged", "lost_hold")],
    (_swap(sub.JOURNAL_KEY, {"nid": ID, "old": "x"}), "a swap of it"),
    (_swap(sub.JOURNAL_KEY, {"nid": "x", "old": ID}), "a swap of it"),
    (_swap(sub.UNDO_KEY, {"nid": ID, "old": "x"}), "a swap of it"),
    (_row(nzb_path2=None), "no other release is known"),
    (_row(rating_key=None), "does not know"),
    (lambda e, m: st.merge_last_plays(e.db, {"1": e.r.clock()}), "watched in the last 182 days"),
    (_seen(100), "watched or added"),
    (_seen(200, 0), "watched or added"),  # somebody watched it while the file was read
    (lambda e, m: setattr(e.r.deps, "open_holders", lambda p: [1]), "the file is open"),
    (lambda e, m: e.r.watched.update({ID: e.r.clock()}), "the file is open"),
    (lambda e, m: setattr(e.r, "_plex_idle", lambda row: False), "Plex plays it"),
    (_row(nzb_path=None), "its own release"),
    (lambda e, m: e.detail.update({"/n/own.nzb": GONE}), "its own release"),
    (lambda e, m: e.detail.update({"/n/other.nzb": GONE}), "no other release has every article"),
    (lambda e, m: setattr(e.r.deps, "stat_each", None), "no provider"),
])
def test_each_refusal_leaves_the_row_as_it_was(rig, monkeypatch, change, why):
    change(rig, monkeypatch)
    before = SH.facts(rig)
    r = rig.r._shorten(rig.db, ID, True, 300.0)
    assert not r.ok and why in r.reason, r
    assert SH.facts(rig) == before and st.kv_get(rig.db, ops.SHORTEN_KEY + ID) is None


def test_a_restore_that_holds_the_row_refuses_it(rig):
    with ops.grab_lock(rig.db, ID):
        assert "restore or swap" in rig.r._shorten(rig.db, ID, True, 300.0).reason


def test_a_twin_or_a_listed_backup_counts_and_a_failed_proof_does_not(rig):
    from tiering.offload import backups
    _row(nzb_path2=None, twin_nzb_path="/n/twin.nzb")(rig, None)
    assert shortstart.spares(rig.db, st.get(rig.db, ID)) == ["/n/twin.nzb"]
    _row(twin_nzb_path=None)(rig, None)
    row = st.get(rig.db, ID)
    backups.save(rig.db, row, [{**backups.new_entry("/n/b.nzb"), "proven": {"ok": False}}, backups.new_entry("/n/c.nzb")])
    assert shortstart.spares(rig.db, row) == ["/n/c.nzb"]


def test_the_pass_takes_back_what_a_crash_left(rig, monkeypatch):
    before = SH.facts(rig)
    SH.crash(rig, monkeypatch, "shorten.manifest")
    assert SH.facts(rig) != before
    with ops._id_lock(rig.db, ID):  # a shorten by hand is at work on it: left alone
        rig.r._settle_short(rig.db)
    assert SH.facts(rig) != before
    rig.r._settle_short(rig.db)
    assert SH.facts(rig) == before and st.kv_get(rig.db, ops.SHORTEN_KEY + ID) is None


def test_the_command_checks_then_cuts(rig, monkeypatch, caplog):
    env = {"TIERING_DB": rig.r.cfg.db, "TIERFS_MANIFESTS": rig.r.cfg.manifests, "TIERING_APPLY": "1",
           "TIERING_GATE_PATH_MAP": "/a=/b", "TIERFS_STUB_ROOTS": str(rig.root / "stubs"),
           "TIERFS_MOUNT": str(rig.root / "mount"), "TIERFS_EVENTS": str(rig.root / "events")}
    monkeypatch.setattr(runner.Runner, "_plex_idle", lambda s, row: True)
    head, before = st.get(rig.db, ID)["head_len"], SH.facts(rig)

    def main(*a):
        caplog.clear()
        with caplog.at_level("INFO"):
            return runner.main(list(a), env=env, deps=rig.r.deps)
    assert main("--shorten") == 2 and main("--shorten", "--check") == 2
    assert main("--shorten", "nosuchrow") == 1
    assert main("--shorten", ID, "--check") == 0 and "check: would free" in caplog.text
    assert SH.facts(rig) == before
    rig.detail["/n/own.nzb"] = GONE
    assert main("--shorten", ID, "--check") == 1 and "its own release" in caplog.text
    rig.detail.clear()
    assert main("--shorten", ID) == 0 and "freed" in caplog.text  # 300 s without the setting
    SH.assert_short(rig, head)


# ---- the night's step

def _nights(tmp_path, monkeypatch, n=4, clock_t=NIGHT, **cfg):
    w = World(tmp_path, monkeypatch, clock_t=clock_t, short_start_s=300.0, **cfg)
    for k in range(1, n + 1):  # 2 h each: the cut saves head - size / 24
        w.row(f"m{k}", k, w.movie(k), "offloaded", size=10 * GB, kind="movie", play_ms=7200_000, punch_lo=k * GB // 2,
              head_len=k * GB // 2, stub_path=str(tmp_path / f"m{k}.stub"))
        open(tmp_path / f"m{k}.stub", "w").close()
    w.cut, w.fate = [], {}

    def shorten(db, id, manifests, *, play_ms, head_min_s, ok, apply, stop):
        assert apply and head_min_s == 300.0 and play_ms == 7200_000
        w.cut.append(id)
        got = w.fate.get(id, True)
        return Res(got() if callable(got) else got, "offloaded")
    monkeypatch.setattr(oops, "shorten", shorten)
    w.runner.deps = dataclasses.replace(w.runner.deps, stat_each=lambda p: OK)
    return w


def test_the_night_cuts_the_biggest_first_up_to_its_limit_and_remembers(tmp_path, monkeypatch):
    w = _nights(tmp_path, monkeypatch, n=5, short_per_night=2)
    w.state.rows["m5"]["kind"] = "episode"
    w.state.rows["m1"]["head_len"] = 10 * GB // 24  # short already
    w.fate["m4"] = False  # refused: does not use up the limit
    w.run()
    assert w.cut == ["m4", "m3", "m2"]
    with open(w.runner._night_file()) as f:
        assert json.load(f)["short"] == {"m4": False, "m3": True, "m2": True}
    w.row("m6", 6, w.movie(6), "offloaded", size=10 * GB, kind="movie", play_ms=7200_000, punch_lo=GB, head_len=GB,
          stub_path=w.state.rows["m3"]["stub_path"])
    w.runner = orunner.Runner(w.cfg, w.runner.deps, clock=w.clock, sleep=lambda s: None)  # a restart
    w.run()
    assert w.cut == ["m4", "m3", "m2"]


def test_the_night_step_is_off_by_default_and_outside_the_window(tmp_path, monkeypatch):
    c = orunner.Config.from_env({"TIERING_DB": "/x"})
    assert (c.short_start_s, c.short_per_night) == (0.0, 10)
    c = orunner.Config.from_env({"TIERING_DB": "/x", "TIERING_SHORT_START_S": "300", "TIERING_SHORT_PER_NIGHT": "3"})
    assert (c.short_start_s, c.short_per_night) == (300.0, 3)
    w = _nights(tmp_path, monkeypatch, clock_t=NOON)
    w.run()
    w.clock.t, w.runner.cfg = NIGHT, dataclasses.replace(w.cfg, short_start_s=0.0)
    w.run()
    assert w.cut == []
    w.runner.cfg = w.cfg
    w.fate["m4"] = False
    w.run()
    w.run()  # under the limit still: a refused movie waits for the next night
    assert w.cut == ["m4", "m3", "m2", "m1"]


@pytest.mark.parametrize("short", [300.0, 0.0])
def test_rows_without_cue_aligned_ends_get_them_first_and_once_a_night(tmp_path, monkeypatch, short):
    w = _nights(tmp_path, monkeypatch, n=3, short_per_night=1)
    w.runner.cfg = dataclasses.replace(w.cfg, short_start_s=short)
    for id, kind in (("m1", "episode"), ("m2", "movie"), ("m3", "movie")):
        w.state.rows[id].update(kind=kind, punch_lo=None if id != "m3" else GB)
    w.row("t1", 9, w.movie(9), "offloaded", size=GB, kind="movie", punch_lo=None, head_len=GB, stub_path=str(tmp_path / "m1.stub"))
    monkeypatch.setattr(orunner, "_test_row", lambda id: id == "t1")

    def seams(db, id, room):
        assert id in w.runner.demote_running
        w.cut.append(id + " ends")
        return Res(id == "m2", "offloaded")
    w.runner.deps = dataclasses.replace(w.runner.deps, seams=seams)
    w.run()
    w.run()
    night = ["m2 ends", "m1 ends"] + (["m3"] if short else [])
    assert w.cut == night and not w.runner.demote_running
    w.clock.t += 86400
    w.run()
    assert w.cut == night * 2  # the fake state still has no ends for them


def test_ends_that_were_not_fetched_give_their_room_back(tmp_path, monkeypatch):
    from offload import substitute
    w = _nights(tmp_path, monkeypatch, n=2)
    for id in ("m1", "m2"):
        w.state.rows[id]["punch_lo"] = None
    monkeypatch.setattr(orunner, "waiting", lambda db: 0)
    monkeypatch.setattr(substitute, "copy_room", lambda db, n, cap, now, take=False: True)
    back = []
    monkeypatch.setattr(substitute, "copy_unbook", lambda db, n, since: back.append((n, since <= w.clock.t)))
    w.runner.deps = dataclasses.replace(w.runner.deps, seams=lambda db, id, room: Res(room(4 * GB_) and id == "m1", "offloaded"))
    w.run()
    assert back == [(4 * GB_, True)]  # m2's fetch failed, m1's did not


@pytest.mark.parametrize("full", ["the night's limit", "the day's limit"])
def test_the_ends_have_a_limit_a_night_and_stand_between_lost_files_and_swaps(tmp_path, monkeypatch, full):
    """A file that finds no room is asked again an hour later; the swap queue leaves the rest of the night's 10 GB free."""
    from offload import substitute
    w = _nights(tmp_path, monkeypatch, n=3)
    for id in ("m1", "m2", "m3"):
        w.state.rows[id]["punch_lo"] = None
    day, booked = [full != "the day's limit"], []
    monkeypatch.setenv("TIERING_SWAP_GB_PER_DAY", "100")
    monkeypatch.setattr(orunner, "waiting", lambda db: 30 * GB_)
    monkeypatch.setattr(substitute, "copy_room",
                        lambda db, n, cap, now, take=False: booked.append((n, cap, take)) or day[0])

    def seams(db, id, room):
        w.cut.append(id)
        return Res(room(4 * GB_), "offloaded")
    w.runner.deps = dataclasses.replace(w.runner.deps, seams=seams)
    w.run()
    if day[0]:
        assert w.cut == ["m1", "m2", "m3"] and w.state.kv["ends_wait"][1] == 10 * GB_
    else:
        assert w.cut == ["m1"]
        day[0], w.cut[:] = True, []
    assert set(booked) == {(4 * GB_, 70 * GB_, True)}  # behind what the lost files wait for
    w.cut.clear()
    w.run()
    assert w.cut == []  # not every minute
    w.clock.t += 3601
    w.run()
    assert w.cut == (["m3"] if full != "the day's limit" else ["m1", "m2", "m3"])
    assert w.runner._load_night()["ends"] == 8 * GB_ and w.runner._load_night()["short"]["m1"] is False  # also after a restart
    w.clock.t += 3601
    w.run()
    assert w.state.kv["ends_wait"] == [w.clock.t, 2 * GB_]


@pytest.mark.parametrize("how", ["mover", "stop", "window"])
def test_what_stops_the_demotes_stops_the_night_step(tmp_path, monkeypatch, how):
    w = _nights(tmp_path, monkeypatch)
    mover = []
    monkeypatch.setattr(oops, "mover_running", lambda: mover and "mover" or "")

    def then():
        mover.append(1) if how == "mover" else w.runner.stop.set() if how == "stop" else setattr(w.clock, "t", NOON)
        return True
    w.fate["m4"] = then
    w.run()
    assert w.cut == ["m4"]


@pytest.mark.parametrize("apply", [True, False])
def test_every_pass_settles_a_stopped_cut_first(tmp_path, monkeypatch, apply):
    w = _nights(tmp_path, monkeypatch, n=1, clock_t=NOON, apply=apply)
    w.state.kv[oops.SHORTEN_KEY + "m1"] = {"k": 1}
    got = []
    monkeypatch.setattr(oops, "_id_lock", lambda db, id: contextlib.nullcontext(True))
    monkeypatch.setattr(oops, "settle_shorten", lambda db, id, manifests: got.append((id, manifests)) or "")
    w.run()
    assert got == ([("m1", w.cfg.manifests)] if apply else [])


def test_a_stopped_cut_that_cannot_be_settled_does_not_hold_up_the_next(tmp_path, monkeypatch):
    w = _nights(tmp_path, monkeypatch, n=2, clock_t=NOON)
    w.state.kv.update({oops.SHORTEN_KEY + i: {"k": 1} for i in ("m1", "m2")})
    got = []
    monkeypatch.setattr(oops, "_id_lock", lambda db, id: contextlib.nullcontext(True))

    def settle(db, id, manifests):
        got.append(id)
        raise oops.OpsError("no")
    monkeypatch.setattr(oops, "settle_shorten", settle)
    w.run()
    assert sorted(got) == ["m1", "m2"]


def test_the_night_step_waits_for_a_watched_fetch(tmp_path, monkeypatch):
    w = _nights(tmp_path, monkeypatch, n=2)
    seen = []
    monkeypatch.setattr(orunner.Runner, "_yield_to_watched", lambda s, id=None: seen.append((id, list(w.cut))))
    w.run()
    assert seen == [(None, []), (None, ["m2"])]


def test_a_viewer_who_came_during_the_cut_is_served_right_after(tmp_path, monkeypatch):
    w = _nights(tmp_path, monkeypatch, n=1)

    def play():
        w.runner._want({"ev": "want", "id": "m1", "ts": w.clock()})
        assert w.ops("promote") == []  # the cut holds the row
        return False
    w.fate["m1"] = play
    w.run()
    assert w.ops("promote") == ["m1"]


# ---- a fresh offload

@pytest.mark.parametrize("case, secs", [("quiet", 300), ("off", 1200), ("watched", 1200), ("no spare", 1200),
                                        ("twin", 300), ("episode", 1200)])
def test_a_fresh_offload_gets_the_short_head_by_the_same_rule(tmp_path, monkeypatch, case, secs):
    w = World(tmp_path, monkeypatch, short_start_s=0.0 if case == "off" else 300.0)
    heads = {}

    def demote(db, row, apply, head_frac=None):
        heads[row["id"]] = head_frac
        w.state.set_state(db, row["id"], "offloaded")
        return Res(True, "offloaded")

    def qualify(row):
        q = w._qualify(row)
        q.fields.update({"no spare": {"nzb_path2": None}, "twin": {"nzb_path2": None, "twin_nzb_path": "/t.nzb"}}.get(case, {}))
        return q
    monkeypatch.setattr(w.state.__class__, "COLUMNS", (*w.state.COLUMNS, "twin_nzb_path"))
    monkeypatch.setattr(oshort, "unquiet", lambda db, rk, now: "watched" if case == "watched" else "")
    w.runner.deps = dataclasses.replace(w.runner.deps, demote=demote, qualify=qualify)
    w.row("m", 1, _timed_movie(w, 1, 120), "whole", kind="episode" if case == "episode" else "movie")
    w.run()
    assert heads["m"] == pytest.approx(secs / 7200)


# ---- a born import

OTHER = TB.nzb("Movie.2000.2160p.WEB-DL.mkv")


def _born(tmp_path, monkeypatch, *extra, other=OTHER, stat="ok", secs="300", dry=False, play_s=7200.0, **movie):
    from offload import born, shortstart as ss
    w = TB.born_world(tmp_path, monkeypatch)
    w.stat[other] = stat
    w.deps.probe = lambda head: {"duration_s": play_s}
    w.kept = []
    w.deps.archive = lambda raw, title: w.kept.append((raw, title)) or f"/arch/{title}"
    h = TB.RP.hand(tmp_path, monkeypatch, w)
    h.env.update(TIERING_ARR_PATH_MAP=f"/movies={tmp_path / 'lib'}", TIERING_SHORT_START_S=secs)
    for name, raw in (("Movie", TB.GOOD), ("k", other)):
        (tmp_path / f"{name}.nzb").write_bytes(raw)
    (tmp_path / "k.json").write_text(json.dumps({"sceneName": "Movie.2000.2160p.WEB-DL"}))
    w.asked = []
    monkeypatch.setattr(ss, "unquiet", lambda db, rk, now: w.asked.append(rk) or ("watched" if rk != "quiet" else ""))
    r = types.SimpleNamespace(get=lambda path, **kw: {**TB.MOVIE, "path": "/movies", **movie})
    w.rc = born.main(["--nzb", str(tmp_path / "Movie.nzb"), "--backup-nzb", str(tmp_path / "k.nzb"), *(extra or ("--movie-id", "7"))]
                     + (["--dry-run"] if dry else []), env=h.env, deps=w.deps, radarrs=[r])
    ids = [i for i, in w.db.execute("SELECT id FROM files WHERE id!=?", (TB.OLD,))]
    w.new = w.st.get(w.db, ids[0]) if ids else None
    return w


def test_a_missing_movie_comes_back_with_the_short_start_and_its_backup(tmp_path, monkeypatch):
    from offload import backups
    w = _born(tmp_path, monkeypatch)
    assert w.rc == 0 and w.asked == []  # it has no file, so no plays
    assert w.new["head_len"] == oops.plan_layout("x", TB.TS.SIZE, 300 / 7200).head_len
    (e,) = backups.load(w.db, w.new)
    assert e["nzb"] == w.new["nzb_path2"] == "/arch/Movie.2000.2160p.WEB-DL" and w.new["nzb_path"] == "/arch/Movie"
    assert w.kept == [(TB.GOOD, "Movie"), (OTHER, "Movie.2000.2160p.WEB-DL")]


@pytest.mark.parametrize("kw, why", [
    ({"secs": "0"}, "TIERING_SHORT_START_S is off"), ({"other": TB.GOOD}, "the other release: the same upload"),
    ({"stat": "missing"}, "the other release: articles missing"), ({"other": TB.nzb("a.mp4")}, "the other release: .mp4 is not"),
    ({"hasFile": True, "movieFile": {"path": "/movies/Movie.mkv"}}, "watched"),
])
def test_an_import_that_may_not_be_short_is_refused_not_made_longer(tmp_path, monkeypatch, caplog, kw, why):
    with caplog.at_level("INFO"):
        w = _born(tmp_path, monkeypatch, **kw)
    assert w.rc == 1 and w.new is None and not w.importer.calls
    assert f"no short start: {why}" in caplog.text


def test_an_import_of_unknown_play_time_gets_no_fifth_of_the_file_instead(tmp_path, monkeypatch, caplog):
    w = _born(tmp_path, monkeypatch, play_s=None)
    assert w.rc == 1 and w.new is None and "the play time is unknown" in caplog.text


# ---- the swap queue

class Live(SQ.Live):
    other = "/t/other.nzb"

    def row_of(self, f):
        return {**super().row_of(f), "kind": "movie", "play_ms": 7200_000, "rating_key": "1"}

    def spare(self, i, row, args, others):
        self.others = [r["title"] for r in others]
        return self.other


@pytest.mark.parametrize("case", ["short", "no spare", "episode", "off"])
def test_the_queue_books_what_the_short_start_downloads(tmp_path, monkeypatch, case):
    w = SQ.W(tmp_path, monkeypatch, n=1)
    w.live = Live()
    w.live.extra = True  # a second listing
    if case == "no spare":
        w.live.other = None
    q = w.queue()
    q.cfg = types.SimpleNamespace(short_start_s=0.0 if case == "off" else 300.0)
    if case == "episode":
        w.live.row_of = lambda f: {**Live.row_of(w.live, f), "kind": "episode"}
    w.drain(q)
    (args, *_), short = w.live.runs, case == "short"
    assert (args[-2:] == ["--backup-nzb", "/t/other.nzb"]) is short
    assert w.booked() == (40 * GB_ // 24 + 34 * oops.MIB if short else 30 * GB_)
    assert q.recs["0-1"]["state"] == "done"
    assert case in ("episode", "off") or w.live.others == ["Rel.1b"]


@pytest.mark.parametrize("case", ["small", "not three copies", "watched", "episode"])
def test_the_queue_books_what_the_smallest_part_downloads(tmp_path, monkeypatch, case):
    """Without three whole copies the movie's next turn is today's swap, with its own booking, and no try is lost."""
    from offload import born
    w = SQ.W(tmp_path, monkeypatch, n=1)
    w.live = Live()
    w.live.quiet = lambda row: case != "watched"
    w.live.run_rcs = [born.NOT_SMALL_RC] if case == "not three copies" else []
    q = w.queue()
    q.cfg = types.SimpleNamespace(short_start_s=0.0, fully_remote=True)
    if case == "episode":
        w.live.row_of = lambda f: {**Live.row_of(w.live, f), "kind": "episode"}
    w.drain(q)
    asked = [args[-1] == "--small" for args in w.live.runs]
    assert asked == {"small": [True], "not three copies": [True, False]}.get(case, [False])
    small = max(oops.SMALL_START, 40 * GB_ * 22 // 7200 - 70 * 10 ** 6) + sub.SMALL_MORE
    assert w.booked() == (small if case == "small" else 30 * GB_)
    assert q.recs["0-1"]["state"] == "done" and q.recs["0-1"]["tries"] == 1


GB_ = 10**9


def test_the_second_listing_is_saved_only_for_a_quiet_movie_and_a_usable_release(tmp_path, monkeypatch):
    from offload import shortstart as ss, swapqueue
    L = object.__new__(swapqueue.Live)
    L.db, L.tmp = None, str(tmp_path)
    main = tmp_path / "7.nzb"
    main.write_bytes(TB.GOOD)
    (tmp_path / "7.json").write_text("{}")
    args = ["--nzb", str(main), "--movie-id", "7", "--radarr", "0", "--release-json", str(tmp_path / "7.json")]
    raws = {"dead": OSError("dead link"), "same": TB.GOOD, "gone": TB.nzb("b.mkv"), "fine": OTHER}

    def fetch(r):
        if isinstance(raws[r["title"]], Exception):
            raise raws[r["title"]]
        return raws[r["title"]]
    L.fetch = fetch
    L.deps = lambda i, row: types.SimpleNamespace(stat_raw=lambda raw: "missing" if raw == raws["gone"] else "ok")
    row, others = {"rating_key": "1"}, [{"title": t} for t in raws]
    monkeypatch.setattr(ss, "unquiet", lambda *a: "watched")
    assert L.spare(0, row, args, others) is None
    monkeypatch.setattr(ss, "unquiet", lambda *a: "")
    assert L.spare(0, row, args, []) is None and L.spare(0, row, args, others[:3]) is None
    p = L.spare(0, row, args, others)
    from offload import born
    assert born._release(p, None)[0] == "fine" and open(p, "rb").read() == OTHER and main.read_bytes() == TB.GOOD
    L.drop(args)
    assert os.listdir(tmp_path) == []


def test_a_short_start_that_is_off_at_the_import_is_no_failed_try(monkeypatch):
    from offload import born, swapqueue
    L = object.__new__(swapqueue.Live)
    L.radarrs, L.deps = [], lambda i, row: types.SimpleNamespace(fetched=False)
    monkeypatch.setattr(born, "main", lambda a, **kw: born.log.info("%s: watched", born.NOT_SHORT) or 1)
    assert L.run(0, [], None) == "later"
    monkeypatch.setattr(born, "main", lambda a, **kw: 1)
    assert L.run(0, [], None) == 1
