"""The approved-swap queue (offload.swapqueue): the plan, the check, the swap order and cap, the tries, the halt.
Real sqlite and a real plan file in a temp dir; Radarr, Plex, Deluge, the indexers and the import are a fake."""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402

GB = 1e9


class Stop:
    def __init__(self):
        self.flag = False

    def is_set(self):
        return self.flag


class Live:
    """Answers per movie id; `swapped` movies show the new offloaded row."""

    fetched = False

    def __init__(self):
        self.tags, self.sizes, self.watch, self.shared_why = {}, {}, set(), {}
        self.dry_rc, self.run_rcs, self.refused_now, self.swapped = {}, [], False, set()
        self.runs, self.dries, self.on_dry, self.searches = [], [], None, 0
        self.multi_why = {}
        self.empty, self.unchecked, self.bad_fetch, self.no_swap, self.extra, self.dropped = set(), set(), set(), set(), False, []

    def movie(self, i, mid):
        if mid in self.empty:
            return {}, set()
        return ({"id": mid, "hasFile": True, "movieFile": {"path": f"/m/{mid}", "size": self.sizes.get(mid, 50 * GB)}},
                self.tags.get(mid, set()))

    def row_of(self, f):
        mid = int(f["path"].rsplit("/", 1)[1])
        return {"id": f"new{mid}" if mid in self.swapped else f"row{mid}", "state": "offloaded" if mid in self.swapped else "whole",
                "lib_path": f"/lib/{mid}.mkv"}

    def test_row(self, row):
        return False

    def multi(self, row):
        return self.multi_why.get(row["id"], "")

    def proof_deps(self):
        return object()

    def torrents(self):
        return {}

    def relabel(self, h):
        return True

    def quality_args(self, i, mid, new_row, q):
        return ["--movie-id", str(mid), "--quality-only"]

    def shared(self, row):
        return self.shared_why.get(row["id"], "")

    def idle(self, row):
        return row["id"] not in self.watch

    def paused(self):
        return False

    def listed(self, i, m):
        self.searches += 1
        return [{"title": f"Rel.{m['id']}{x}", "size": 40 * GB, "downloadUrl": f"u{m['id']}{x}", "quality": {}}
                for x in ("", "b")[:2 if self.extra else 1]]

    def fetch(self, r):
        if r["downloadUrl"] in self.bad_fetch:
            raise OSError("dead link")
        return b"nzb"

    def drop(self, args):
        self.dropped.append(args)

    def dry(self, i, m, r, raw):
        self.dries.append(m["id"])
        if self.on_dry:
            self.on_dry(m["id"])
        return ["--movie-id", str(m["id"]), r["title"]], "unchecked" if m["id"] in self.unchecked else self.dry_rc.get(m["id"], 0)

    def run(self, i, args, row):
        self.runs.append(args)
        rc = self.run_rcs.pop(0) if self.run_rcs else 0
        if isinstance(rc, BaseException):
            raise rc
        if rc in (0, 3) and row is not None and int(row["id"][3:]) not in self.no_swap:
            self.swapped.add(int(row["id"][3:]))
        return rc

    def refused(self, rid, since):
        return self.refused_now


class W:
    def __init__(self, tmp, monkeypatch, n=3, kept=30 * GB, gb=100):
        from offload import state as st, swapqueue as sq
        self.sq, self.st, self.tmp, self.alerts, self.t = sq, st, str(tmp), [], [1_000_000.0]
        monkeypatch.setattr(sq, "gate_ok", lambda: True)
        self.live, self.stop = Live(), Stop()
        self.db = st.open_db(os.path.join(self.tmp, "t.db"))
        self.plan = {"gb_per_day": gb, "movies": [
            {"radarr": 0, "movie": k, "row": f"row{k}", "size": 50 * GB, "kept": kept, "tag": None, "releases": [[f"Rel.{k}", 40 * GB], [f"Rel.{k}b", 40 * GB]]}
            for k in range(1, n + 1)]}
        self.write()

    def write(self):
        with open(os.path.join(self.tmp, "plan.json"), "w") as f:
            json.dump(self.plan, f)

    def queue(self, live=True):
        return self.sq.Queue(None, self.db, self.stop, lambda kind, id, **kw: self.alerts.append(kind), base=self.tmp,
                             live=self.live if live else None, clock=lambda: self.t[0])

    def drain(self, q, n=25):
        for _ in range(n):
            q.round()

    def booked(self):
        return sum(x[1] for x in self.st.kv_get(self.db, "swap_bytes", []) or [])


@pytest.fixture
def w(tmp_path, monkeypatch):
    return W(tmp_path, monkeypatch)


@pytest.mark.parametrize("age, swaps", [(3600, 2), (86401, 3)])
def test_the_cue_aligned_ends_of_files_on_disk_go_before_a_better_copy(w, age, swaps):
    """What the runner last said the night still needs; not for good when it says nothing any more."""
    w.st.kv_set(w.db, "ends_wait", [w.t[0] - age, 10 * GB + 1])
    w.drain(w.queue())
    assert len(w.live.runs) == swaps and w.booked() == swaps * 30 * GB


def test_a_lost_film_that_waits_for_room_goes_before_a_better_copy(w):
    """30 GB a swap, 100 GB a day, 60 GB wanted by a lost film: one swap, not three. One the arr cannot have holds nothing."""
    w.st.kv_set(w.db, "lost_pending", {"x": {"needs": 50 * GB}, "big": {"too_big": 200 * GB}})
    w.st.kv_set(w.db, "redownloads", {"y": {"needs": 10 * GB}, "gone": {"needs": 90 * GB, "stalled": True}})
    w.drain(w.queue())
    assert w.booked() == 30 * GB and len(w.live.runs) == 1
    assert w.live.searches < 10  # and it does not search in vain meanwhile


def test_no_plan_builds_nothing(tmp_path, monkeypatch):
    w = W(tmp_path, monkeypatch)
    os.remove(os.path.join(w.tmp, "plan.json"))
    from offload import swapqueue as sq
    monkeypatch.setattr(sq, "Live", lambda *a: pytest.fail("clients built"))
    q = w.queue(live=False)
    assert q.round() is False
    w.plan["movies"] = []
    w.write()
    assert q.round() is False and q.live is None


def test_malformed_plan_is_one_alert(w):
    with open(os.path.join(w.tmp, "plan.json"), "w") as f:
        f.write("{not json")
    q = w.queue()
    assert q.round() is False and q.round() is False
    assert w.alerts == ["swap_queue_plan"]


def test_swap_order_and_cap(tmp_path, monkeypatch):
    w = W(tmp_path, monkeypatch, n=4)  # 30 + 30 + 50 GB against 100 GB a day; the fourth is small
    w.plan["movies"][2]["kept"], w.plan["movies"][3]["kept"] = 50 * GB, 5 * GB
    w.write()
    q = w.queue()
    w.drain(q)
    assert [r[1] for r in w.live.runs] == ["1", "2"]  # the small one is not taken out of order
    assert w.booked() == 60 * GB <= 100 * GB
    assert q.recs["0-4"]["state"] == "ready" and q.recs["0-1"]["state"] == "done"


def test_checks_go_on_with_the_limit_used_up(w):
    w.st.kv_set(w.db, "swap_bytes", [[w.t[0], 100 * GB]])
    q = w.queue()
    w.drain(q)
    assert {r["state"] for r in q.recs.values()} == {"ready"} and len(q.recs) == 3 and not w.live.runs


def test_recheck_not_listed_books_nothing(w):
    q = w.queue()
    q.round()  # first check: ready
    assert q.recs["0-1"]["state"] == "ready"
    w.live.listed = lambda i, m: [{"title": "Another", "size": 40 * GB, "downloadUrl": "x", "quality": {}}]
    q.round()
    assert q.recs["0-1"]["state"] == "no" and w.booked() == 0 and not w.live.runs


@pytest.mark.parametrize("how", ["empty", "error", "dead"])
def test_outage_keeps_the_ready_ones(tmp_path, monkeypatch, how):
    w = W(tmp_path, monkeypatch, n=10)
    q = w.queue()
    monkeypatch.setattr(w.sq, "gate_ok", lambda: False)
    w.drain(q, 10)
    assert {r["state"] for r in q.recs.values()} == {"ready"} and len(w.live.dropped) == 10
    monkeypatch.setattr(w.sq, "gate_ok", lambda: True)

    def away(*a):
        raise OSError("away")
    w.live.fetch = away if how == "dead" else w.live.fetch
    w.live.listed = {"empty": lambda i, m: [], "error": away, "dead": w.live.listed}[how]
    w.drain(q, 50)
    s = [r["state"] for r in q.recs.values()]
    assert s.count("ready") == 7 and s.count("waits") == 3 and not w.live.runs  # rests after three


def test_a_recheck_stops_at_twice_the_searches(w, monkeypatch):
    q = w.queue()
    q.round()
    w.st.kv_set(w.db, "swap_searches", [w.t[0]] * 120)
    w.drain(q)
    assert q.recs["0-1"]["state"] == "ready" and not w.live.runs
    w.t[0] += 25 * 3600
    w.drain(q)
    assert q.recs["0-1"]["state"] == "done"


def test_third_name_is_reached_when_two_are_refused_at_two_sites(w):
    w.plan["movies"] = [{**w.plan["movies"][0], "releases": [["A", 40 * GB], ["B", 40 * GB], ["C", 40 * GB]]}]
    w.write()
    w.live.listed = lambda i, m: [{"title": t, "size": 40 * GB, "downloadUrl": f"{t}{n}", "quality": {}} for t in "ABC" for n in (1, 2)]
    q = w.queue()
    q.put("0-1", state="waits", refused=["a", "b"])
    q.round()
    assert q.recs["0-1"]["state"] == "ready" and q.recs["0-1"]["release"] == "C"


@pytest.mark.parametrize("how", ["watch", "torrent"])
def test_viewer_or_torrent_waits_without_a_try(w, how):
    getattr(w.live, "watch").add("row1") if how == "watch" else w.live.shared_why.update(row1="a torrent seeds")
    q = w.queue()
    q.round()
    assert q.recs["0-1"]["state"] == "waits" and q.recs["0-1"]["tries"] == 0 and not w.live.runs


def test_waits_asked_again_after_an_hour(w):
    w.live.watch.add("row1")
    q = w.queue()
    q.round()
    w.live.watch.clear()
    w.t[0] += 600
    assert q.due("0-1") is False
    w.t[0] += 3000
    assert q.due("0-1") is True


def test_kill_during_import_is_a_try_after_restart(w):
    q = w.queue()
    w.live.run_rcs = [KeyboardInterrupt()]
    with pytest.raises(KeyboardInterrupt):
        w.drain(q)
    q2 = w.queue()  # the restart
    assert q2.recs["0-1"]["tries"] == 1 and q2.recs["0-1"]["state"] == "ready"
    assert q2.tryable("0-1") is False  # 20 h between tries
    w.t[0] += 21 * 3600
    assert q2.tryable("0-1") is True


def test_three_tries_at_most(w):
    w.plan["movies"] = w.plan["movies"][:1]
    w.write()
    q = w.queue()
    w.live.run_rcs = [1, 1, 1, 1]
    for _ in range(4):
        w.t[0] += 21 * 3600
        w.drain(q)
    assert len(w.live.runs) == 3 and q.recs["0-1"]["tries"] == 3
    assert q.recs["0-1"]["state"] == "check" and q.due("0-1") is False  # no more searches for it


def test_refused_release_not_tried_again(w):
    w.plan["movies"] = w.plan["movies"][:1]
    w.write()
    q = w.queue()
    w.live.run_rcs = [1]
    w.live.refused_now = True
    w.drain(q)
    assert len(w.live.runs) == 1 and q.recs["0-1"]["tries"] == 0
    assert q.recs["0-1"]["state"] == "no" and q.recs["0-1"]["refused"] == ["rel1"]


def test_viewer_right_after_a_refusal_is_asked_again_in_an_hour(w):
    w.live.extra = True
    q = w.queue()
    w.live.run_rcs, w.live.refused_now = [1], True
    q.round()
    run = w.live.run
    w.live.run = lambda *a: (w.live.watch.add("row1"), run(*a))[1]
    q.round()
    r = q.recs["0-1"]
    assert r["state"] == "waits" and r["next"] == w.t[0] + 3600


def test_the_real_born_says_unchecked_in_these_words():  # Live.dry tells an outage from a missing article by them
    from types import SimpleNamespace as NS
    from offload import born
    import unittest.mock as mock
    with mock.patch.object(born, "reject", lambda raw: None):
        r = born.born_import(None, b"", "t", {}, [], NS(peek=None, stat_raw=lambda raw: "unchecked"), apply=False)
    assert not r.ok and "articles unchecked" in r.reason


def touch(w):
    p = os.path.join(w.tmp, "plan.json")
    os.utime(p, (os.stat(p).st_atime, os.stat(p).st_mtime + 5))


def test_three_failures_stop_survive_a_restart_and_a_new_plan_starts_again(tmp_path, monkeypatch):
    w = W(tmp_path, monkeypatch, gb=1000)  # room for every try: only the halt stops it
    q = w.queue()
    w.live.run_rcs = [2, 2, 2]
    w.drain(q)
    assert len(w.live.runs) == 3 and w.alerts == ["swap_queue_halt"]
    w.t[0] += 21 * 3600
    q = w.queue()  # the restart: still stopped
    w.drain(q)
    assert len(w.live.runs) == 3 and w.alerts == ["swap_queue_halt"]
    touch(w)
    w.drain(q)
    assert len(w.live.runs) > 3


def test_changed_plan_clears_the_streak(tmp_path, monkeypatch):
    w = W(tmp_path, monkeypatch, n=2, gb=1000)
    q = w.queue()
    w.live.run_rcs = [2, 2, 2]
    w.drain(q)
    assert q.halt["streak"] == ["0-1", "0-2"]
    w.plan["movies"].append({**w.plan["movies"][0], "movie": 3, "row": "row3", "releases": [["Rel.3", 40 * GB]]})
    w.write()
    touch(w)
    w.drain(q)
    assert len(w.live.runs) == 3 and q.halt["streak"] == ["0-3"] and not q.halt["halted"]


def test_a_full_limit_does_not_touch_the_streak(tmp_path, monkeypatch):
    w = W(tmp_path, monkeypatch, gb=1000)
    q = w.queue()
    w.live.run_rcs = [2, 2]
    w.live.on_dry = lambda mid: mid == 3 and w.st.kv_set(w.db, "swap_bytes", [[w.t[0], 1000 * GB]])
    w.drain(q)
    assert len(w.live.runs) == 2 and q.halt["streak"] == ["0-1", "0-2"] and not q.halt["halted"]


def test_book_itself_refuses(w):  # the only guard here: the cap test before the re-check cannot see this
    q = w.queue()
    q.round()
    w.live.on_dry = lambda mid: w.st.kv_set(w.db, "swap_bytes", [[w.t[0], 100 * GB]])
    q.round()
    assert not w.live.runs and q.halt["streak"] == []


def test_plan_compared_before_every_booking(w):
    w.live.extra = True
    q = w.queue()
    w.live.run_rcs = [1]
    w.live.refused_now = True

    def drop_plan(mid):  # the movie leaves the plan while the second release is checked
        if len(w.live.dries) > 2:
            w.plan["movies"] = w.plan["movies"][1:]
            w.write()
    w.live.on_dry = drop_plan
    w.drain(q)
    assert len(w.live.runs) == 1


def test_other_gate_stamp_no_swap(w, monkeypatch):
    monkeypatch.setattr(w.sq, "gate_ok", lambda: False)
    q = w.queue()
    w.drain(q)
    assert not w.live.runs and w.booked() == 0 and q.recs["0-1"]["state"] == "ready"


def test_removed_from_plan_between_check_and_swap_is_not_touched(w):
    q = w.queue()
    q.round()
    assert q.recs["0-1"]["state"] == "ready"

    def drop(mid):  # the plan loses the movie while its recheck runs
        w.plan["movies"] = [m for m in w.plan["movies"] if m["movie"] != mid]
        w.write()
    w.live.on_dry = drop
    q.round()
    assert not w.live.runs and w.booked() == 0


def test_tag_removed_is_not_touched(w):
    w.plan["movies"][0]["tag"] = "remux"
    w.write()
    w.live.tags[1] = {"remux"}
    q = w.queue()
    q.round()
    assert q.recs["0-1"]["state"] == "ready"
    w.live.tags[1] = set()
    q.round()
    assert q.recs["0-1"]["state"] == "no" and not w.live.runs and w.booked() == 0


def test_done_and_status_file(w):
    q = w.queue()
    w.drain(q)
    with open(os.path.join(w.tmp, "status.json")) as f:
        assert json.load(f)["0-1"]["state"] == "done"


def test_rc3_runs_quality_only_and_is_done(w):
    q = w.queue()
    w.live.run_rcs = [3]
    w.drain(q)
    assert w.live.runs[1][-1] == "--quality-only" and q.recs["0-1"]["state"] == "done"


def test_result_not_as_expected_is_check(w):
    w.live.no_swap.add(1)
    q = w.queue()
    w.drain(q)
    assert q.recs["0-1"]["state"] == "check" and not q.due("0-1")


def test_swap_done_but_not_recorded_is_check_never_no(w):
    q = w.queue()
    w.live.run_rcs = [KeyboardInterrupt()]
    with pytest.raises(KeyboardInterrupt):
        w.drain(q)
    w.live.swapped.add(1)  # the import had finished before the kill
    q2 = w.queue()
    assert q2.record_check("0-1", w.plan["movies"][0])[0] == "check"


def test_error_in_one_listing_goes_on_to_the_next(w):
    w.live.extra = True
    w.live.bad_fetch = {"u1"}
    q = w.queue()
    q.round()
    assert q.recs["0-1"]["state"] == "ready" and q.recs["0-1"]["release"] == "Rel.1b"


def test_every_listing_failing_waits_20_hours(w):
    w.live.extra = True
    w.live.bad_fetch = {"u1", "u1b"}
    q = w.queue()
    q.round()
    r = q.recs["0-1"]
    assert r["state"] == "waits" and r["next"] - r["checked"] == 20 * 3600


def test_second_release_after_a_refusal(w):
    w.live.extra = True
    w.plan["movies"] = w.plan["movies"][:1]
    w.write()
    q = w.queue()
    w.live.run_rcs = [1, 0]
    w.live.refused_now = True
    w.drain(q)
    assert [r[-1] for r in w.live.runs] == ["Rel.1", "Rel.1b"] and q.recs["0-1"]["state"] == "done"
    assert q.recs["0-1"]["tries"] == 1 and w.booked() == 30 * GB  # the refused one is given back


def test_a_failed_release_is_tried_last_next_time(w):
    w.live.extra = True
    w.plan["movies"] = w.plan["movies"][:1]
    w.write()
    q = w.queue()
    w.live.run_rcs = [1]
    w.drain(q)  # rc 1, not a final refusal
    w.t[0] += 21 * 3600
    w.drain(q)
    assert [r[-1] for r in w.live.runs] == ["Rel.1", "Rel.1b"]


def test_search_limit_survives_a_restart_and_a_recheck_is_not_blocked(w):
    w.st.kv_set(w.db, "swap_searches", [w.t[0]] * 60)
    q = w.queue()
    q.round()
    assert q.recs["0-1"]["state"] == "waits" and w.live.searches == 0
    q = w.queue()  # restart
    q.round()
    assert w.live.searches == 0
    assert q.record_check("0-1", w.plan["movies"][0], force=True)[0] == "ready" and w.live.searches == 1
    w.t[0] += 25 * 3600  # the day rolls on
    w.live.searches = 0
    q.round()
    assert w.live.searches == 1


def test_how_long_a_result_is_good(w, monkeypatch):
    w.live.watch.add("row2")
    monkeypatch.setattr(w.sq, "gate_ok", lambda: False)  # checks only
    q = w.queue()
    w.drain(q, 3)
    gap = {k: r["next"] - r["checked"] for k, r in q.recs.items()}
    assert gap == {"0-1": 7 * 86400, "0-2": 3600, "0-3": 7 * 86400}


@pytest.mark.parametrize("how", ["unchecked", "empty"])
def test_outage_guard_pauses_checks_and_never_says_no(w, how):
    getattr(w.live, how).update({1, 2, 3})
    q = w.queue()
    w.drain(q, 6)
    assert {r["state"] for r in q.recs.values()} == {"waits"} and len(q.recs) == 3
    assert q.outage_until == w.t[0] + 3600
    n = w.live.dries.copy(), w.live.searches
    w.t[0] += 600
    w.drain(q, 3)
    assert (w.live.dries, w.live.searches) == n  # resting


def test_gate_ok_wrong_and_right_stamp(tmp_path, monkeypatch):
    from offload import classgate, swapqueue as sq
    f = tmp_path / "allowed.json"
    monkeypatch.setattr(classgate, "ALLOWED", str(f))
    assert sq.gate_ok() is False  # no file
    f.write_text(json.dumps({"gate": "other"}))
    assert sq.gate_ok() is False
    f.write_text(json.dumps({"gate": classgate.gate_tag()}))
    assert sq.gate_ok() is True


def test_the_real_live_against_fake_services(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from offload import born, born_batch, notify, ops, register, runner, slowpull, state as st, swapqueue as sq, wiring
    lib = tmp_path / "lib" / "a.mkv"
    lib.parent.mkdir()
    lib.write_bytes(b"x")

    class Arr:
        def get(self, path, **kw):
            if path == "/api/v3/tag":
                return [{"id": 1, "label": "Remux"}]
            if path == "/api/v3/release":
                return [{"protocol": "usenet", "title": "Foo.Bar.2020.2160p", "size": 1, "downloadUrl": "u"},
                        {"protocol": "torrent", "title": "Foo.Bar.2020.2160p", "size": 1, "downloadUrl": "t"}]
            return {"id": 7, "title": "Foo Bar", "year": 2020, "tags": [1], "hasFile": True, "movieFile": {"path": str(lib), "size": 5}}

    gate = {"v": "free"}
    monkeypatch.setattr(register, "clients_from_env", lambda env=None, timeout=60: ([Arr()], []))
    monkeypatch.setattr(runner, "_http_gate", lambda cfg: lambda p: gate["v"])
    monkeypatch.setattr(notify, "notify_from_env", lambda **k: "notify")
    monkeypatch.setenv("TIERING_NEWZNAB_STATE", str(tmp_path / "nz.json"))
    db = st.open_db(str(tmp_path / "t.db"))
    st.upsert(db, {"id": "r1", "lib_path": str(lib), "state": "whole", "size": 1})
    L = sq.Live(NS(db=str(tmp_path / "t.db"), path_map=[(str(tmp_path), str(tmp_path))]), db)
    m, tags = L.movie(0, 7)
    assert m["id"] == 7 and tags == {"remux"}
    row = L.row_of(m["movieFile"])
    held = tmp_path / "held.json"
    held.write_text('{"r1": {"hold_path": "x"}}')
    monkeypatch.setenv("TIERING_TEST_HOLDCOPY_FILE", str(held))  # a finished test's kept copy does not stop the swap
    monkeypatch.setenv("TIERING_TEST_HOLD_FILE", str(tmp_path / "hold.json"))
    assert row["id"] == "r1" and L.test_row(row) is False
    (tmp_path / "hold.json").write_text('{"r1": true}')
    assert L.test_row(row) is True
    monkeypatch.setattr(ops, "scan_open_holders", lambda p, ignore_comm=(): [])
    assert L.shared(row) == ""
    gate["v"] = "wait"
    assert "Deluge did not answer" in L.shared(row)
    monkeypatch.setattr(ops, "scan_open_holders", lambda p, ignore_comm=(): [1])
    assert "open right now" in L.shared(row)
    lib.unlink()
    assert "not found" in L.shared(row)
    monkeypatch.setattr(slowpull, "_plex_idle", lambda r: r["id"] == "r1")
    assert L.idle(row) is True
    nz = tmp_path / "nz.json"
    assert L.paused() is False  # never written
    nz.write_text(json.dumps({"dropped": {"s": time.time() + 600}}))
    assert L.paused() is True
    nz.write_text("{broken")
    assert L.paused() is True  # unreadable
    nz.write_text(json.dumps({"dropped": {"s": time.time() - 600}}))
    assert L.paused() is False
    got = L.listed(0, m)
    assert [r["downloadUrl"] for r in got] == ["u"]
    monkeypatch.setattr(born_batch, "_fetch", lambda url, guid=None: b"nzb")
    assert L.fetch(got[0]) == b"nzb"
    seen = []
    monkeypatch.setattr(wiring, "substitute_deps", lambda cfg: NS(fetched=False))
    monkeypatch.setattr(born, "reject", lambda raw: None)

    from offload import nntp_stat as _ns  # the copy the queue itself uses
    lanes = []

    def main(args, deps=None, radarrs=None):
        seen.append((args, deps))
        lanes.append(getattr(_ns._LIM, "lane", "now"))
        if "--dry-run" in args:
            born.log.info("dry run: rejected: articles unchecked")
            return 1
        deps.fetched = True  # the build sets it
        return 0
    monkeypatch.setattr(born, "main", main)
    args, rc = L.dry(0, m, {**got[0], "quality": {}}, b"nzb")
    assert rc == "unchecked" and os.path.exists(args[1]) and os.path.exists(args[-1])
    assert seen[0][1].swap_day_bytes is None and seen[0][1].plex_idle is None and seen[0][1].notify == "notify"
    L.drop(args)
    assert not os.path.exists(args[1]) and not os.path.exists(args[-1])
    assert L.run(0, args, row) == 0 and seen[1][1].plex_idle() is True and L.fetched is True
    assert lanes == ["later", "now"]  # a check serves a swap later; the swap itself asks in the offloads' lane
    st.log_event(db, "r1", "substitute_failed", {"why": "it cannot be rebuilt"})
    assert L.refused("r1", time.time()) is True and L.refused("r2", time.time()) is False
    from offload import substitute
    st.log_event(db, "r3", "substitute_failed", {"reason": f"{substitute.OTHER_FILM}: another cut: its run time differs by 300 s"})
    assert L.refused("r3", time.time()) is True  # a film upgrade that fails the bar of proof (a) before the swap

    def says(text, rc=1):
        def main(args, deps=None, radarrs=None):
            born.log.info("%s", text)
            return rc
        monkeypatch.setattr(born, "main", main)
        return L.run(0, args, row)
    assert says("the new release cannot be imported or read (ImportFailed: x)") == "unread"  # the upgrade path's wording
    assert says("it cannot be imported or read") == "unread"
    assert says("the local file is open; deferred") == "later"
    assert says("the movie's row is failed, not swappable") == 1
    assert says("fine", rc=0) == 0


def test_a_running_mover_holds_the_queue(w, monkeypatch):
    from offload import ops
    q = w.queue()
    monkeypatch.setattr(ops, "mover_running", lambda: "glacier-mover.sh")
    w.drain(q)
    assert not q.recs and w.booked() == 0
    monkeypatch.setattr(ops, "mover_running", lambda: "")
    w.drain(q)
    assert q.recs


def test_a_refusal_marks_the_movie_and_is_not_counted(w):
    w.live.run_rcs = [1, 1, 1]
    w.live.refused_now = True
    q = w.queue()
    w.drain(q)
    assert len(w.live.runs) == 3 and q.halt["streak"] == [] and not q.halt["halted"] and w.alerts == []
    assert {r["state"] for r in q.recs.values()} == {"no"} and w.booked() == 0  # given back: nothing was downloaded


@pytest.mark.parametrize("rc", ["later", "unread", 5])
def test_an_import_that_had_begun_to_download_stays_booked(w, rc):
    w.plan["movies"] = w.plan["movies"][:1]
    w.write()
    w.live.run_rcs, w.live.fetched = [rc], True
    w.drain(w.queue())
    assert w.live.runs and w.booked() == 30 * GB * len(w.live.runs)  # a second try downloads again


def test_a_deferral_is_later_again_without_a_try_or_bytes(w):
    w.plan["movies"] = w.plan["movies"][:1]
    w.write()
    w.live.run_rcs = ["later"]
    q = w.queue()
    w.drain(q)
    assert q.halt["streak"] == [] and q.recs["0-1"]["state"] == "done" and q.recs["0-1"]["tries"] == 1
    assert len(w.live.runs) == 2 and w.booked() == 30 * GB  # the deferred booking was given back


def test_the_thread_idles_after_a_failure_and_goes_on_after_a_swap(tmp_path, monkeypatch):
    w = W(tmp_path, monkeypatch, gb=1000)
    q = w.queue()
    w.live.run_rcs = [2, 0]
    assert q.round() is False  # the first check
    assert q.round() is False  # the swap that failed: idle
    q.round()
    assert q.round() is True  # the second one went through


def test_a_file_on_disk1_with_more_names_is_left_out(w):
    w.live.multi_why["row1"] = "on disk1 with 2 names: left out"
    q = w.queue()
    w.drain(q)
    assert q.recs["0-1"]["state"] == "no" and "left out" in q.recs["0-1"]["why"]
    with open(os.path.join(w.tmp, "status.json")) as f:
        assert "left out" in json.load(f)["0-1"]["why"]


def test_quality_not_set_is_tried_again_and_alerted_after_three(tmp_path, monkeypatch):
    w = W(tmp_path, monkeypatch, n=1, gb=1000)
    w.live.run_rcs = [3, 2, 2, 2]  # the import, its quality-only, then two more tries
    q = w.queue()
    w.drain(q)
    assert q.recs["0-1"]["q"]["n"] == 1 and w.alerts == []
    q = w.queue()  # a restart keeps it
    for _ in range(2):
        w.t[0] += 3601
        w.drain(q, 3)
    assert q.recs["0-1"]["q"]["n"] == 3 and w.alerts == ["swap_queue_quality"]
    w.t[0] += 3601
    w.drain(q, 3)  # the fourth succeeds (default rc 0)
    assert q.recs["0-1"]["q"] is None and w.alerts == ["swap_queue_quality"]


def test_a_restart_inside_the_quality_step_is_found_again(tmp_path, monkeypatch):
    w = W(tmp_path, monkeypatch, n=1, gb=1000)
    q = w.queue()
    w.live.run_rcs = [KeyboardInterrupt()]
    with pytest.raises(KeyboardInterrupt):
        w.drain(q)
    assert q.recs["0-1"]["q"]  # noted before the import
    w.live.swapped.add(1)  # the swap had finished, the kill came inside the quality step
    q = w.queue()
    w.drain(q, 3)
    assert q.recs["0-1"]["q"] is None and w.live.runs[-1][-1] == "--quality-only"


def test_a_failed_proof_halts_the_queue_once(w, monkeypatch):
    from offload import swapproof
    from offload import substitute as sub
    sub._put(w.db, sub.UNDO_KEY, "n1", {"old": "o1"})  # a swap that waits for its proof
    calls = []
    monkeypatch.setattr(swapproof, "sweep", lambda db, d, book, alert, now, **kw: calls.append(book(7)) or "failed")
    q = w.queue()
    assert q.round() is False
    assert q.halt["halted"] and w.alerts == ["swap_queue_halt"] and calls == [True]
    monkeypatch.setattr(swapproof, "sweep", lambda *a, **k: None)
    w.drain(q)
    assert not w.live.runs  # nothing more is swapped; the checks go on
    assert q.recs["0-1"]["state"] == "ready"


def test_an_episodes_failed_proof_halts_the_episodes_not_the_movies(w, monkeypatch):
    from offload import substitute as sub
    from offload import swapproof, swapqueue
    sub._put(w.db, sub.UNDO_KEY, "n1", {"old": "o1"})
    monkeypatch.setattr(swapproof, "sweep", lambda *a, **kw: "episode failed")
    q = w.queue()
    tv = swapqueue.TvQueue(*(getattr(q, k) for k in ("cfg", "db", "stop", "alert", "base")))
    q.others = [tv]
    assert q.round() is False and tv.halt["halted"] and not q.halt["halted"]
    monkeypatch.setattr(swapproof, "sweep", lambda *a, **kw: None)
    w.drain(q)
    assert w.live.runs


def test_a_proof_step_takes_the_round_before_any_swap(w, monkeypatch):
    from offload import substitute as sub, swapproof
    sub._put(w.db, sub.UNDO_KEY, "n1", {"old": "o1"})
    monkeypatch.setattr(swapproof, "sweep", lambda *a, **k: "done")
    q = w.queue()
    assert q.round() is False and not q.recs


def test_an_unread_release_is_a_try_without_the_halt_and_gives_the_bytes_back(tmp_path, monkeypatch):
    w = W(tmp_path, monkeypatch, gb=1000)
    w.live.run_rcs = ["unread", "unread", "unread"]
    q = w.queue()
    w.drain(q)
    assert [q.recs[k]["tries"] for k in ("0-1", "0-2", "0-3")] == [1, 1, 1]
    assert q.halt["streak"] == [] and not q.halt["halted"] and w.alerts == [] and w.booked() == 0


def test_the_proof_sweep_runs_without_a_plan_when_a_hold_waits(tmp_path, monkeypatch):
    from offload import substitute as sub, swapproof
    w = W(tmp_path, monkeypatch)
    os.remove(os.path.join(w.tmp, "plan.json"))
    calls = []
    monkeypatch.setattr(swapproof, "sweep", lambda db, d, book, alert, now, **kw: calls.append(book(5)) or None)
    q = w.queue()
    assert q.round() is False and calls == []  # no plan and no hold: nothing runs
    sub._put(w.db, sub.UNDO_KEY, "n1", {"old": "o1"})
    assert q.round() is False and calls == [True] and w.booked() == 0 and w.st.kv_get(w.db, "swap_proof_bytes")[0][1] == 5


def test_after_the_second_unread_the_other_listing_is_tried(tmp_path, monkeypatch):
    w = W(tmp_path, monkeypatch, n=1, gb=1000)
    w.live.extra = True
    w.live.run_rcs = ["unread", "unread"]
    q = w.queue()
    w.drain(q)
    w.t[0] += 21 * 3600
    w.drain(q)
    assert q.recs["0-1"]["failed"] == ["rel1"]
    w.t[0] += 21 * 3600
    q.recs["0-1"]["state"] = "waits"  # the next check
    q.recs["0-1"]["next"] = 0
    w.drain(q)
    assert w.live.runs[-1][-1] == "Rel.1b" and q.recs["0-1"]["state"] == "done"


def test_proofs_book_their_own_ledger_and_version_99s_entries_do_not_count(w, monkeypatch):
    from offload import substitute as sub, swapproof
    sub._put(w.db, sub.UNDO_KEY, "n1", {"old": "o1"})
    w.st.kv_set(w.db, "swap_bytes", [[w.t[0], 300_000_000], [w.t[0], 5 * GB]])
    q = w.queue()
    assert q.spent() == 5 * GB and q.book(1, 6 * GB)  # the 0.3 GB entry is not new-copy data
    monkeypatch.setattr(swapproof, "sweep", lambda db, d, book, alert, now, **kw: book(swapproof.BOOK) and None)
    q.round()
    assert w.st.kv_get(w.db, "swap_proof_bytes") == [[w.t[0], 300_000_000]] and q.spent() == 5 * GB + 1
