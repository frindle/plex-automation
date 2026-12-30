"""The approved-swap queue (offload.swapqueue): the plan, the check, the swap order and cap, the tries, the halt.
Real sqlite and a real plan file in a temp dir; Radarr, Plex, Deluge, the indexers and the import are a fake."""
import json
import os
import sys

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

    def __init__(self):
        self.tags, self.sizes, self.watch, self.shared_why = {}, {}, set(), {}
        self.dry_rc, self.run_rcs, self.refused_now, self.swapped = {}, [], False, set()
        self.runs, self.dries, self.on_dry = [], [], None

    def movie(self, i, mid):
        return ({"id": mid, "hasFile": True, "movieFile": {"path": f"/m/{mid}", "size": self.sizes.get(mid, 50 * GB)}},
                self.tags.get(mid, set()))

    def row_of(self, f):
        mid = int(f["path"].rsplit("/", 1)[1])
        return {"id": f"new{mid}" if mid in self.swapped else f"row{mid}", "state": "offloaded" if mid in self.swapped else "whole",
                "lib_path": f"/lib/{mid}.mkv"}

    def test_row(self, row):
        return False

    def shared(self, row):
        return self.shared_why.get(row["id"], "")

    def idle(self, row):
        return row["id"] not in self.watch

    def paused(self):
        return False

    def listed(self, i, m):
        return [{"title": f"Rel.{m['id']}", "size": 40 * GB, "downloadUrl": f"u{m['id']}", "quality": {}}]

    def fetch(self, r):
        return b"nzb"

    def dry(self, i, m, r, raw):
        self.dries.append(m["id"])
        if self.on_dry:
            self.on_dry(m["id"])
        return ["--movie-id", str(m["id"])], self.dry_rc.get(m["id"], 0)

    def run(self, i, args, row):
        self.runs.append(args)
        rc = self.run_rcs.pop(0) if self.run_rcs else 0
        if isinstance(rc, BaseException):
            raise rc
        if rc in (0, 3):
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
            {"radarr": 0, "movie": k, "row": f"row{k}", "size": 50 * GB, "kept": kept, "tag": None, "releases": [[f"Rel.{k}", 40 * GB]]}
            for k in range(1, n + 1)]}
        self.write()

    def write(self):
        with open(os.path.join(self.tmp, "plan.json"), "w") as f:
            json.dump(self.plan, f)

    def queue(self, live=True):
        return self.sq.Queue(None, self.db, self.stop, lambda kind, id, **kw: self.alerts.append(kind), base=self.tmp,
                             live=self.live if live else None, clock=lambda: self.t[0])

    def drain(self, q, n=40):
        for _ in range(n):
            if not q.round():
                return
        raise AssertionError("never settled")

    def booked(self):
        return sum(x[1] for x in self.st.kv_get(self.db, "swap_bytes", []) or [])


@pytest.fixture
def w(tmp_path, monkeypatch):
    return W(tmp_path, monkeypatch)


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
    w.live.listed = lambda i, m: []
    q.round()
    assert q.recs["0-1"]["state"] == "no" and w.booked() == 0 and not w.live.runs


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


def test_refused_release_not_tried_again(w):
    w.plan["movies"] = w.plan["movies"][:1]
    w.write()
    q = w.queue()
    w.live.run_rcs = [1]
    w.live.refused_now = True
    w.drain(q)
    assert len(w.live.runs) == 1 and q.recs["0-1"]["tries"] == 0
    assert q.recs["0-1"]["state"] == "no" and q.recs["0-1"]["refused"] == ["rel1"]


def test_three_failures_stop_and_a_new_plan_starts_again(tmp_path, monkeypatch):
    w = W(tmp_path, monkeypatch, gb=1000)  # room for every try: only the halt stops it
    q = w.queue()
    w.live.run_rcs = [2, 2, 2]
    w.drain(q)
    assert len(w.live.runs) == 3 and w.alerts == ["swap_queue_halt"]
    w.t[0] += 21 * 3600
    w.drain(q)
    assert len(w.live.runs) == 3 and w.alerts == ["swap_queue_halt"]  # still stopped, one alert
    p = os.path.join(w.tmp, "plan.json")
    os.utime(p, (os.stat(p).st_atime, os.stat(p).st_mtime + 5))
    w.drain(q)
    assert len(w.live.runs) > 3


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
