import importlib.util
import dataclasses
import json
import logging
import os
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from offload import paths, plex_watch, runner, torrent  # noqa: E402
from offload.runner import Config, Deps, Runner  # noqa: E402

GB = 10**9
NIGHT = datetime(2026, 3, 10, 3, 0).timestamp()  # inside 02:00-06:00
GOOD_REGISTER = {"listed": 100, "missing_local": 0, "ambiguous": 0, "errors": 0, "new": 0,
                 "updated": 0, "unchanged": 100, "skipped_state": 0, "unlisted": 0,
                 "applied": True}
NOON = datetime(2026, 3, 10, 12, 0).timestamp()


@dataclass
class Res:
    ok: bool
    state: str | None
    step: int = 0
    reason: str = ""
    dry_run: bool = False


@dataclass
class Q:
    ok: bool
    reasons: list = field(default_factory=list)
    fields: dict = field(default_factory=dict)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class FakeState:
    COLUMNS = ("id", "lib_path", "stub_path", "remote_path", "size", "sha256", "nzb_path",
               "nzb_path2", "state", "restore_score", "restore_note", "last_check_ts",
               "rating_key", "updated_ts", "created_ts")

    def __init__(self, clock):
        self.rows, self.evlog, self.mu, self.clock = {}, [], threading.Lock(), clock
        self.kv, self.plays_seen = {}, {}

    def open_db(self, path):
        return self

    def get(self, db, id):
        with self.mu:
            r = self.rows.get(id)
            return dict(r) if r else None

    def set_state(self, db, id, state, **f):
        with self.mu:
            self.rows[id].update(f, state=state, updated_ts=self.clock())

    def upsert(self, db, row):
        with self.mu:
            self.rows.setdefault(row["id"], {}).update(row)

    def update_if(self, db, id, expect_state, **f):
        with self.mu:
            r = self.rows.get(id)
            if r is None or r["state"] != expect_state:
                return False
            bad = [k for k in f if k not in self.COLUMNS]
            assert not bad, bad
            r.update(f, updated_ts=self.clock())
            return True

    def list_files(self, db, state=None):
        with self.mu:
            return [dict(r) for r in self.rows.values() if state in (None, r["state"])]

    def log_event(self, db, id, kind, detail):
        self.evlog.append((id, kind, detail))

    def events(self, db, id=None, after_seq=0):
        return [{"seq": n, "id": i, "kind": k, "detail": d}
                for n, (i, k, d) in enumerate(self.evlog, 1)
                if id in (None, i) and n > after_seq]

    def kv_get(self, db, key, default=None):
        return self.kv.get(key, default)

    def kv_list(self, db, prefix):
        return {k[len(prefix):]: v for k, v in self.kv.items() if k.startswith(prefix)}

    def kv_set(self, db, key, value):
        self.kv[key] = json.loads(json.dumps(value))

    def kv_update(self, db, key, fn, default=None):
        self.kv[key] = json.loads(json.dumps(fn(self.kv.get(key, default))))
        return self.kv[key]

    def last_plays(self, db):
        return dict(self.plays_seen)

    def merge_last_plays(self, db, plays):
        for k, v in plays.items():
            self.plays_seen[str(k)] = max(self.plays_seen.get(str(k), 0), float(v))


class World:
    def __init__(self, tmp_path, monkeypatch, clock_t=NIGHT, break_open=False, **cfgkw):
        if not break_open:  # the daily break: Plex counts as watched (test_break_demotes has the other case)
            monkeypatch.setattr(Runner, "_break_watched", lambda s: "somebody is watching")
        self.tmp = tmp_path
        self.clock = Clock(clock_t)
        self.state = FakeState(self.clock)
        self.items, self.plays, self.sessions, self.deck, self.progress = [], [], [], [], []
        self.fail = set()
        self.calls = []
        self.delay = 0.0
        self.demoted_rows = {}
        self.promote_result = {}
        self.gate_answer = "free"
        self.qualify_ok = True
        self.cur = self.maxc = 0
        self.mu = threading.Lock()
        (tmp_path / "lib").mkdir(exist_ok=True)
        kw = dict(db=str(tmp_path / "t.db"), tierfs_mount="/tfs", manifests=str(tmp_path),
                  stub_roots=str(tmp_path), apply=True, alerts=str(tmp_path / "alerts.jsonl"),
                  window=runner.parse_window("02:00-06:00"))
        kw.update(cfgkw)
        self.cfg = Config(**kw)
        for name, fn in (("library_items", lambda: [self._timed(it) for it in self.items]),
                         ("play_history", lambda since: self.plays),
                         ("sessions", lambda: self.sessions),
                         ("on_deck", lambda: self.deck),
                         ("in_progress", lambda: self.progress)):
            monkeypatch.setattr(plex_watch, name, self._wrap(name, fn))
        deps = Deps(self.state, self._promote, self._demote, self._qualify,
                    lambda p: (self.calls.append(("gate", p)), self.gate_answer)[1])
        self.runner = Runner(self.cfg, deps, clock=self.clock, sleep=lambda s: None)

    @staticmethod
    def _timed(it):
        """Plex gives every file its play time; a test item without one is a 2-hour file."""
        if "durations" in it:
            return it
        return {**it, "durations": {f: 2 * 3600 * 1000 for f in it.get("files") or []}}

    def _wrap(self, name, fn):
        def f(*a):
            if name in self.fail:
                raise RuntimeError(f"{name} down")
            return fn(*a)
        return f

    # fake ops
    def _promote(self, db, row, apply):
        assert apply
        with self.mu:
            self.cur += 1
            self.maxc = max(self.maxc, self.cur)
            self.calls.append(("promote", row["id"]))
        time.sleep(self.delay)
        with self.mu:
            self.cur -= 1
        res = self.promote_result.get(row["id"])
        if res is None:
            self.state.set_state(db, row["id"], "whole")
            return Res(True, "whole")
        self.state.set_state(db, row["id"], res.state)
        return res

    def _demote(self, db, row, apply):
        assert apply
        self.calls.append(("demote", row["id"]))
        self.demoted_rows[row["id"]] = dict(row)
        self.state.set_state(db, row["id"], "offloaded")
        return Res(True, "offloaded")

    def _qualify(self, row):
        self.calls.append(("qualify", row["id"]))
        return Q(self.qualify_ok, [] if self.qualify_ok else ["no_exact_nzb"],
                 {"nzb_path": "/n.nzb", "remote_path": "r", "sha256": "ff" * 32,
                  "nzb_path2": "/n2.nzb", "restore_score": 2, "restore_note": "ok",
                  "steps": {"x": 1}})

    # builders
    def movie(self, rk, section="Movies", added=0, path=None):
        path = path or str(self.tmp / "lib" / f"m{rk}.mkv")
        self.items.append({"ratingKey": str(rk), "type": "movie", "addedAt": added,
                           "section": section, "files": [path]})
        return path

    def episode(self, rk, show, season, index, path=None):
        path = path or str(self.tmp / "lib" / f"e{rk}.mkv")
        self.items.append({"ratingKey": str(rk), "type": "episode",
                           "grandparentRatingKey": str(show), "parentIndex": season,
                           "index": index, "addedAt": 0, "section": "TV", "files": [path]})
        return path

    def row(self, id, rk, path, state="whole", size=GB, **kw):
        if state == "whole":
            open(path, "a").close()
        elif state == "offloaded" and kw.pop("symlink", True):
            if os.path.lexists(path):
                os.unlink(path)
            os.symlink(f"/tfs/{id}{os.path.splitext(path)[1]}", path)
        self.state.rows[id] = dict(id=id, rating_key=str(rk) if rk is not None else None,
                                   lib_path=path, state=state, size=size, sha256="aa",
                                   updated_ts=0, **kw)

    def run(self, wait=True):
        return self.runner.run_pass(wait=wait)

    def ops(self, kind):
        return [c[1] for c in self.calls if c[0] == kind]


@pytest.fixture
def w(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


# ---------------------------------------------------------------- promotes


def test_live_session_then_episodes_after_it_then_watched_then_rest(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, promote_concurrency=1)
    # ratingKeys deliberately not in episode order
    for rk, idx in ((50, 1), (40, 2), (30, 3), (20, 4)):
        p = w.episode(rk, 7, 1, idx)
        w.row(f"e{rk}", rk, p, "offloaded")
    p = w.movie(99)
    w.row("m99", 99, p, "offloaded")
    w.deck = [{"ratingKey": "99"}]
    w.sessions = [{"ratingKey": "30"}]
    w.run()
    ops = w.ops("promote")
    # The live session's promote is a want: it starts on its own thread, outside the limit, so it
    # can be recorded just before or just after the queue's first promote. The queue keeps its order.
    assert sorted(ops) == ["e20", "e30", "e40", "e50", "m99"]
    assert "e30" in w.runner.want_last
    # the playing episode (e30) is the want; then the ones after it, then the earlier ones
    assert [o for o in ops if o != "e30"] == ["e20", "e50", "e40", "m99"]


def test_a_row_that_was_never_hashed_is_fetched_for_a_viewer_only(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.row("p", 1, w.movie(1), "offloaded")
    (tmp_path / "p.json").write_text('{"pending": true}')
    w.deck = [{"ratingKey": "1"}]  # wanted on disk, but nobody watches it
    w.run()
    assert w.ops("promote") == []
    w.clock.t += 120
    w.sessions = [{"ratingKey": "1"}]
    w.run()
    assert w.ops("promote") == ["p"]


def test_a_promote_that_could_not_settle_a_chunk_is_no_failure_and_not_asked_again_in_the_same_play(tmp_path, monkeypatch):
    from offload import ops
    assert runner.UNDECIDED == ops.REASON_UNDECIDED
    w = World(tmp_path, monkeypatch)
    w.row("p", 1, w.movie(1), "offloaded")
    (tmp_path / "p.json").write_text('{"pending": true}')
    w.promote_result["p"] = Res(False, "offloaded", reason=runner.UNDECIDED)
    w.sessions = [{"ratingKey": "1"}]
    for _ in range(4):
        w.run()
        w.clock.t += 1800
    assert w.ops("promote") == ["p"] and not w.runner.fails and not w.runner.retry_after
    w.clock.t += runner.HASH_GAVE_UP_RETRY
    w.run()
    assert w.ops("promote") == ["p", "p"]


def test_promote_concurrency_cap(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, promote_concurrency=2)
    w.delay = 0.05
    for i in range(5):
        w.row(f"m{i}", i, w.movie(i), "offloaded")
        w.deck.append({"ratingKey": str(i)})
    for _ in range(8):  # a row that finds the slot taken stays queued for the next pass: no worker waits for it
        w.run()
    assert w.maxc == 1  # two workers, but what nobody watches is fetched one file at a time
    assert sorted(w.ops("promote")) == [f"m{i}" for i in range(5)]


def test_replaying_a_pass_is_idempotent(w):
    w.row("a", 1, w.movie(1), "offloaded")
    w.deck = [{"ratingKey": "1"}]
    w.row("b", 2, w.movie(2), "whole")
    w.run()
    first = list(w.calls)
    snap = {k: dict(v) for k, v in w.state.rows.items()}
    w.run()
    assert w.ops("promote") == ["a"]
    assert w.calls[:len(first)] == first
    assert w.state.rows["a"]["state"] == "whole" and w.state.rows["a"]["state"] == snap["a"]["state"]


# ---------------------------------------------------------------- demotes


def test_demote_window_and_midnight_crossing():
    day = runner.parse_window("02:00-06:00")
    night = runner.parse_window("22:00-02:00")
    at = lambda h, m=0: datetime(2026, 3, 10, h, m).timestamp()  # noqa: E731
    assert runner.night_start(at(3), day) is not None
    assert runner.night_start(at(6), day) is None
    assert runner.night_start(at(12), day) is None
    assert runner.night_start(at(23, 30), night) == at(22)
    assert runner.night_start(at(1), night) == datetime(2026, 3, 9, 22, 0).timestamp()
    assert runner.night_start(at(2), night) is None
    assert runner.night_start(at(12), night) is None
    with pytest.raises(ValueError):
        runner.parse_window("nonsense")


def test_demote_only_inside_window(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=NOON)
    w.row("a", 1, w.movie(1), "whole")
    w.run()
    assert w.ops("demote") == []
    w.clock.t = NIGHT
    w.run()
    assert w.ops("demote") == ["a"]
    assert w.ops("qualify") == ["a"]
    assert w.state.rows["a"]["nzb_path"] == "/n.nzb"


def test_demote_in_midnight_crossing_window(tmp_path, monkeypatch):
    t = datetime(2026, 3, 10, 0, 30).timestamp()
    w = World(tmp_path, monkeypatch, clock_t=t, window=runner.parse_window("22:00-02:00"))
    w.row("a", 1, w.movie(1), "whole")
    w.run()
    assert w.ops("demote") == ["a"]


def test_demote_gb_cap_per_night(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, demote_bytes_per_night=int(2.5 * GB))
    for i in range(3):
        w.row(f"m{i}", i, w.movie(i), "whole")
    w.run()
    assert len(w.ops("demote")) == 2
    w.run()
    assert len(w.ops("demote")) == 2
    w.clock.t += 86400
    w.run()
    assert len(w.ops("demote")) == 3


def _in_folder(w, folder, name):
    (w.tmp / "lib" / folder).mkdir(parents=True, exist_ok=True)
    return str(w.tmp / "lib" / folder / name)


def test_a_season_stays_together_the_one_with_the_largest_file_first(tmp_path, monkeypatch):
    # its episodes share a pack's NZB and the client keeps 16: scattered by size, each episode pays the grab again
    w = World(tmp_path, monkeypatch)
    for i, (folder, size) in enumerate((("A", 2), ("B", 3), ("A", 4), ("B", 1), ("C", 5), ("A", 1))):
        w.row(f"m{i}", i, w.movie(i, path=_in_folder(w, folder, f"m{i}.mkv")), "whole", size=size * GB)
    w.run()
    assert w.ops("demote") == ["m4", "m0", "m2", "m5", "m1", "m3"]


def test_the_nights_demotes_go_largest_first_and_one_too_big_for_the_cap_stops_no_smaller_one(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, demote_bytes_per_night=int(4.5 * GB))
    for i, size in enumerate((1, 3, 2, 3)):
        w.row(f"m{i}", i, w.movie(i, path=_in_folder(w, f"M{i}", "m.mkv")), "whole", size=size * GB)
    w.run()
    # the first 3 GB row goes; the other 3 GB row and the 2 GB row would pass the cap; the 1 GB row still fits
    assert w.ops("demote") == ["m1", "m0"]
    assert sorted(w.runner.night["tried"]) == ["m0", "m1", "m2", "m3"]


def test_a_resumed_offload_still_goes_before_the_largest_row(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.row("big", 1, w.movie(1, path=_in_folder(w, "Big", "m.mkv")), "whole", size=9 * GB)
    cut = w.movie(2)
    open(cut, "a").close()  # a kill before the link: the file is still there
    w.row("cut", 2, cut, "offloading")
    w.run()
    assert w.ops("demote") == ["cut", "big"]


def test_movies_go_before_larger_episodes_and_a_resume_before_both(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.row("ep", 1, w.movie(1, path=_in_folder(w, "Show", "e.mkv")), "whole", size=9 * GB, kind="episode")
    w.row("film", 2, w.movie(2, path=_in_folder(w, "Film", "m.mkv")), "whole", size=2 * GB, kind="movie")
    cut = w.movie(3)
    open(cut, "a").close()  # a kill before the link: the file is still there
    w.row("cut", 3, cut, "offloading", kind="episode")
    w.run()
    assert w.ops("demote") == ["cut", "film", "ep"]


def test_dry_run_plans_the_rows_behind_one_too_big_for_the_cap(tmp_path, monkeypatch, caplog):
    w = World(tmp_path, monkeypatch, apply=False, demote_bytes_per_night=int(2.5 * GB))
    w.row("big", 1, w.movie(1), "whole", size=3 * GB)
    w.row("small", 2, w.movie(2), "whole")
    with caplog.at_level(logging.INFO, logger="tiering.runner"):
        w.run()
    assert "id=small (idle" in caplog.text and "id=big (idle" not in caplog.text


def test_planning_does_not_scan_the_queue_once_for_every_row(tmp_path, monkeypatch):
    class Id(str):  # counts the comparisons of a list scan; a set asks the hash
        n = 0

        def __ne__(self, other):
            Id.n += 1
            return str.__ne__(self, other)
    w = World(tmp_path, monkeypatch, apply=False)
    for i in range(60):
        w.row(Id(f"m{i:02d}"), i, w.movie(i), "whole")
    w.run()
    assert w.runner.counts["demotes_planned"] == 60 and Id.n < 600  # the scan made 1770


class _SpentReads:
    """The rolling counter of whole-file reads after a day of promotes: all of it used."""

    def used(self):
        return 3


def test_a_spent_read_counter_holds_no_demote_back_while_no_qualify_reads_an_upload_whole(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, max_bg_reads=3)  # TIERING_QUALIFY_FULL_READ off, as deployed
    w.runner.reads = _SpentReads()
    w.row("a", 1, w.movie(1), "whole")
    w.run()
    assert w.ops("qualify") == ["a"] and w.ops("demote") == ["a"]


def test_a_spent_read_counter_holds_demotes_back_when_a_qualify_may_read_the_upload(tmp_path, monkeypatch, caplog):
    w = World(tmp_path, monkeypatch, max_bg_reads=3, qualify_full_read=True)
    w.runner.reads = _SpentReads()
    w.row("a", 1, w.movie(1), "whole")
    with caplog.at_level(logging.INFO, logger="tiering.runner"):
        w.run()
    assert w.ops("qualify") == [] and w.ops("demote") == []
    assert "whole-file read cap reached" in caplog.text


def test_the_full_read_switch_is_read_from_the_env_and_off_by_default():
    assert Config.from_env({"TIERING_DB": "/x/t.db"}).qualify_full_read is False
    assert Config.from_env({"TIERING_DB": "/x/t.db", "TIERING_QUALIFY_FULL_READ": "1"}).qualify_full_read is True


def test_a_whole_upload_read_and_the_offload_count_a_file_once_against_the_night(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, demote_bytes_per_night=int(2.5 * GB))
    for i in range(3):
        w.row(f"m{i}", i, w.movie(i), "whole")
    real = w._qualify

    def qualify(row):  # the full read ran for the first file only
        q = real(row)
        q.read_bytes = GB if row["id"] == "m0" else 0
        return q
    w.runner.deps.qualify = qualify
    w.run()
    assert len(w.ops("demote")) == 2 and w.runner.night["bytes"] == 2 * GB


def test_no_demote_while_a_promote_is_pending(w):
    w.row("p", 1, w.movie(1), "offloaded")
    w.deck = [{"ratingKey": "1"}]
    w.row("d", 2, w.movie(2), "whole")
    w.run()
    assert w.ops("promote") == ["p"] and w.ops("demote") == []
    w.run()
    assert w.ops("demote") == ["d"]


def test_no_demote_when_the_promote_finished_before_the_demote_check(w):
    # the promote worker can finish before run_pass reaches the demote check; the
    # pass still planned a promote, so its demotes wait for the next pass
    w.row("p", 1, w.movie(1), "offloaded")
    w.deck = [{"ratingKey": "1"}]
    w.row("d", 2, w.movie(2), "whole")
    orig = w.runner._demote_block

    def late(now, **kw):
        t0 = time.monotonic()
        while (w.runner.promote_todo or w.runner.promote_running) and time.monotonic() - t0 < 5:
            time.sleep(0.001)
        return orig(now, **kw)

    w.runner._demote_block = late
    w.run()
    assert w.ops("promote") == ["p"] and w.ops("demote") == []
    w.run()
    assert w.ops("demote") == ["d"]


def test_no_demote_after_hash_failure_that_night(w):
    w.row("p", 1, w.movie(1), "offloaded")
    w.deck = [{"ratingKey": "1"}]
    w.row("d", 2, w.movie(2), "whole")
    w.promote_result["p"] = Res(False, "failed", reason="sha256 mismatch")
    w.run()
    w.run()
    assert w.ops("demote") == []
    assert json.loads(open(w.cfg.alerts).readline())["kind"] == "promote_failed"
    w.clock.t += 86400
    w.run()
    assert w.ops("demote") == ["d"]


@pytest.mark.parametrize("failing", ["play_history", "sessions", "on_deck", "in_progress"])
def test_no_demote_when_any_plex_read_failed(w, failing):
    w.row("p", 1, w.movie(1), "offloaded")
    w.deck = [{"ratingKey": "1"}]
    w.row("d", 2, w.movie(2), "whole")
    w.fail = {failing}
    w.run()
    w.run()
    assert w.ops("demote") == []
    if failing != "on_deck":
        assert w.ops("promote") == ["p"]  # promotes from the data we did get


def test_demote_skips_gate_nlink_qualify_never_and_wanted(w):
    w.row("gate", 1, w.movie(1), "whole")
    w.gate_answer = "wait"
    w.run()
    assert w.ops("demote") == [] and w.ops("qualify") == []
    w.gate_answer = "free"
    p = w.movie(2)
    w.row("link", 2, p, "whole")
    os.link(p, p + ".other")
    w.run()
    assert "link" not in w.ops("demote") and "link" in w.runner.two_names and "gate" not in w.runner.two_names
    w.qualify_ok = False
    w.run()
    assert w.ops("demote") == []
    w.qualify_ok = True
    w.row("adult", 3, w.movie(3, section="Adult"), "whole")
    w.row("hot", 4, w.movie(4, added=w.clock.t), "whole")
    w.run()
    assert "adult" not in w.ops("demote") and "hot" not in w.ops("demote")



def test_demote_skips_a_file_a_live_rebuild_could_not_fill(w):
    w.row("mp4", 1, w.movie(1), "whole")
    w.row("mkv", 2, w.movie(2), "whole")
    w.runner.deps.rebuild_blockers = lambda p, walk=True: "video codec V_AV1" if p.endswith("1.mkv") else None
    w.run()
    assert w.ops("demote") == ["mkv"]


# ---------------------------------------------------------------- dry run


def test_dry_run_calls_nothing_mutating(tmp_path, monkeypatch, caplog):
    w = World(tmp_path, monkeypatch, apply=False)
    w.row("p", 1, w.movie(1), "offloaded")
    w.deck = [{"ratingKey": "1"}]
    w.row("d", 2, w.movie(2), "whole")
    w.row("x", 3, w.movie(3), "offloaded", symlink=False)  # L replaced
    before = {k: dict(v) for k, v in w.state.rows.items()}
    with caplog.at_level(logging.INFO, logger="tiering.runner"):
        w.run()
        w.clock.t += 60
        w.run()
    assert w.calls == []
    assert w.state.rows == before and w.state.evlog == []
    assert "plan: promote" in caplog.text
    assert not os.path.exists(w.cfg.alerts)


def test_dry_run_logs_demote_plan(tmp_path, monkeypatch, caplog):
    w = World(tmp_path, monkeypatch, apply=False)
    w.row("d", 2, w.movie(2), "whole")
    with caplog.at_level(logging.INFO, logger="tiering.runner"):
        w.run()
    assert "plan: demote" in caplog.text and "head 17%" in caplog.text and w.calls == []


def _timed_movie(w, rk, minutes):
    path = w.movie(rk)
    w.items[-1]["durations"] = {path: int(minutes * 60 * 1000)} if minutes else {}
    return path


def test_head_is_the_smaller_of_twenty_minutes_and_twenty_percent(tmp_path, monkeypatch, caplog):
    w = World(tmp_path, monkeypatch, demote_bytes_per_night=100 * GB)
    heads = {}

    def demote(db, row, apply, head_frac=None):
        heads[row["id"]] = head_frac
        w.state.set_state(db, row["id"], "offloaded")
        return Res(True, "offloaded")
    w.runner.deps = dataclasses.replace(w.runner.deps, demote=demote)
    w.row("long", 1, _timed_movie(w, 1, 150), "whole")  # 20 min is 13 %
    w.row("mid", 2, _timed_movie(w, 2, 45), "whole")  # 20 min is 44 %: the 20 % cap
    w.row("short", 3, _timed_movie(w, 3, 22), "whole")  # a half-hour show: stays whole
    w.row("unknown", 4, _timed_movie(w, 4, 0), "whole")  # no play time from anyone
    w.row("arr", 5, _timed_movie(w, 5, 0), "whole")  # Plex has none, the arr measured 60 min
    w.state.rows["arr"]["play_ms"] = 60 * 60 * 1000
    w.row("both", 6, _timed_movie(w, 6, 25), "whole")  # Plex's 25 min wins over the arr's
    w.state.rows["both"]["play_ms"] = 60 * 60 * 1000
    with caplog.at_level(logging.INFO, logger="tiering.runner"):
        w.run()
    assert heads["long"] == pytest.approx(20 / 150)
    assert heads["mid"] == pytest.approx(0.20)
    assert heads["arr"] == pytest.approx(0.20)
    assert not {"short", "unknown", "both"} & set(heads)
    assert ("demotes skipped by the head rule: no play time from Plex or the arr (the head is "
            "sized by it) 1, under 30 minutes of play 2") in caplog.text
    assert "demote short skipped" not in caplog.text, "one line a pass, not one per file"
    assert w.ops("qualify") == ["long", "mid", "arr"], \
        "a file that cannot be offloaded is not qualified"


def test_head_minutes_follow_the_setting(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, head_min_s=600.0)
    heads = {}

    def demote(db, row, apply, head_frac=None):
        heads[row["id"]] = head_frac
        return Res(True, "offloaded")
    w.runner.deps = dataclasses.replace(w.runner.deps, demote=demote)
    w.row("ep", 1, _timed_movie(w, 1, 120), "whole")
    w.run()
    assert heads["ep"] == pytest.approx(10 / 120)
    assert Config.from_env({"TIERING_DB": "/x", "TIERING_HEAD_MIN_S": "900"}).head_min_s == 900.0
    assert Config.from_env({"TIERING_DB": "/x"}).head_min_s == 1200.0
    assert Config.from_env({"TIERING_DB": "/x"}).min_play_s == 1800.0
    assert Config.from_env({"TIERING_DB": "/x", "TIERING_MIN_PLAY_S": "1500"}).min_play_s == 1500.0


def test_min_play_follows_the_setting(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, min_play_s=1200.0)
    heads = {}

    def demote(db, row, apply, head_frac=None):
        heads[row["id"]] = head_frac
        return Res(True, "offloaded")
    w.runner.deps = dataclasses.replace(w.runner.deps, demote=demote)
    w.row("ep", 1, _timed_movie(w, 1, 26), "whole")
    w.run()
    assert heads["ep"] == pytest.approx(0.20)


# ---------------------------------------------------------------- failures


def test_bad_chunk_flags_a_promote_and_alerts(tmp_path, monkeypatch, caplog):
    ev = tmp_path / "events.jsonl"
    w = World(tmp_path, monkeypatch, events=str(ev))
    w.row("bad", 1, w.movie(1), "offloaded")
    w.deck = [{"ratingKey": "1"}]
    ev.write_text(json.dumps({"ts": NIGHT - 5, "id": "bad", "ev": "bad_chunk", "offset": 4096}) + "\n"
                  + "garbage\n")
    with caplog.at_level(logging.ERROR, logger="tiering.runner"):
        w.run()
    # not failed at once: a promote is flagged and decides (it fails only on every copy)
    assert w.state.rows["bad"]["state"] != "failed"
    assert "4096" in w.state.rows["bad"]["restore_note"]
    assert "bad" in w.runner.flagged or w.ops("promote") == ["bad"]
    alert = json.loads(open(w.cfg.alerts).readline())
    assert alert["kind"] == "bad_chunk" and alert["id"] == "bad"
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    w.run()
    assert len(open(w.cfg.alerts).readlines()) == 1


def _bad_event(ev, id, offset=5 << 20):
    ev.write_text(json.dumps({"ts": NIGHT - 5, "id": id, "ev": "bad_chunk", "offset": offset}) + "\n")


def _settle(w):
    """The recheck and the stub-back promote run on their own threads."""
    t0 = time.monotonic()
    while (w.runner.rechecking or w.runner.promote_running) and time.monotonic() - t0 < 5:
        time.sleep(0.005)


def test_bad_chunk_before_the_punch_is_not_failed_but_promoted_from_the_stub(tmp_path, monkeypatch):
    ev = tmp_path / "events.jsonl"
    w = World(tmp_path, monkeypatch, events=str(ev), auto_restore=True)
    restored = []
    w.runner.deps = dataclasses.replace(w.runner.deps,
                                        restore=lambda *a, **k: restored.append(a))
    w.row("early", 1, w.movie(1), "offloading", step=3)
    _bad_event(ev, "early")
    w.run()
    _settle(w)
    assert w.state.rows["early"]["state"] != "failed"
    assert w.ops("promote") == ["early"]
    assert restored == []
    assert not os.path.exists(w.cfg.alerts) or \
        all(json.loads(x)["kind"] != "bad_chunk" for x in open(w.cfg.alerts))


def test_bad_chunk_that_reads_fine_again_does_not_fail_the_row(tmp_path, monkeypatch):
    ev = tmp_path / "events.jsonl"
    w = World(tmp_path, monkeypatch, events=str(ev))
    seen = []
    w.runner.deps = dataclasses.replace(
        w.runner.deps, recheck=lambda db, row, offset: seen.append((row["id"], offset)) or True)
    w.row("blip", 1, w.movie(1), "offloaded")
    _bad_event(ev, "blip", 4096)
    w.run()
    _settle(w)
    assert seen == [("blip", 4096)]
    assert w.state.rows["blip"]["state"] == "offloaded"
    assert not os.path.exists(w.cfg.alerts)
    assert "bad_chunk_recovered" in [k for _, k, _ in w.state.evlog]


def test_bad_chunk_that_still_fails_the_recheck_fails_the_row(tmp_path, monkeypatch):
    # with auto-restore on the row fails at once; without it the row is flagged for promote
    ev = tmp_path / "events.jsonl"
    w = World(tmp_path, monkeypatch, events=str(ev), auto_restore=True)
    w.runner.deps = dataclasses.replace(w.runner.deps, recheck=lambda db, row, offset: False)
    w.row("bad", 1, w.movie(1), "offloaded")
    _bad_event(ev, "bad", 4096)
    w.run()
    _settle(w)
    assert w.state.rows["bad"]["state"] == "failed"
    assert json.loads(open(w.cfg.alerts).readline())["kind"] == "bad_chunk"


def test_reconcile_replaced_l_marks_failed_and_deletes_nothing(w):
    p = w.movie(1)
    w.row("gone", 1, p, "offloaded", symlink=False)
    open(p, "w").write("new bytes")  # an arr upgrade put a real file there
    q = w.movie(2)
    w.row("ok", 2, q, "offloaded")
    stub = w.tmp / "gone.mkv"
    stub.write_text("stub")
    w.run()
    assert w.state.rows["gone"]["state"] == "failed"
    assert w.state.rows["gone"]["restore_note"] == "L replaced"
    assert w.state.rows["ok"]["state"] == "offloaded"
    assert open(p).read() == "new bytes" and stub.exists()


def test_reconcile_never_fails_a_row_whose_l_went_after_it_was_listed(w, monkeypatch):
    p = w.movie(1)
    w.row("moved", 1, p, "offloaded")
    real = os.readlink

    def readlink(path, *a, **kw):  # an arr rename takes L between the pass's listing and its readlink
        if path == p and os.path.lexists(p):
            os.unlink(p)
        return real(path, *a, **kw)
    monkeypatch.setattr(os, "readlink", readlink)
    w.runner._reconcile(w.state, w.state.list_files(w.state), w.clock())
    assert w.state.rows["moved"]["state"] == "offloaded"  # not "L replaced": the next pass judges a missing L


# ---------------------------------------------------------------- process


def test_lock_prevents_second_instance(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    first = runner.acquire_lock(db)
    assert first is not None
    assert runner.acquire_lock(db) is None
    env = {"TIERING_DB": db}
    assert runner.main(["--once"], env=env, deps=object()) == 1
    first.close()
    second = runner.acquire_lock(db)
    assert second is not None
    second.close()


def test_gate_path_map():
    pairs = runner.parse_gate_map("/mnt/disk1=/data,/mnt/disk2=/data,/mnt/disk2/deep=/deep")
    assert runner.gate_path("/mnt/disk1/a.mkv", pairs) == "/data/a.mkv"
    assert runner.gate_path("/mnt/disk2/a.mkv", pairs) == "/data/a.mkv"
    assert runner.gate_path("/mnt/disk2/deep/a.mkv", pairs) == "/deep/a.mkv"
    assert runner.gate_path("/mnt/disk10/a.mkv", pairs) is None  # unmapped: never sent to the gate


def test_plex_file_paths_match_rows_by_share_path(tmp_path, monkeypatch):
    d1 = tmp_path / "d1"
    d1.mkdir()
    pm = paths.parse_path_map(f"/share={d1}")
    w = World(tmp_path, monkeypatch, path_map=pm)
    os.symlink("/tfs/a.mkv", d1 / "a.mkv")
    w.items.append({"ratingKey": "5", "type": "movie", "addedAt": 0, "section": "Movies",
                    "files": ["/share/a.mkv"]})
    w.state.rows["a"] = dict(id="a", rating_key=None, lib_path="/share/a.mkv",
                             state="offloaded", size=GB, sha256="aa", updated_ts=0)
    w.deck = [{"ratingKey": "5"}]
    w.run()
    assert w.ops("promote") == ["a"]
    assert w.state.rows["a"]["rating_key"] == "5"
    assert w.state.rows["a"]["lib_path"] == "/share/a.mkv"


def test_token_never_logged(w, monkeypatch, caplog):
    monkeypatch.setenv("PLEX_TOKEN", "sekrit-token-123")
    w.fail = set()
    monkeypatch.setattr(plex_watch, "sessions",
                        lambda: (_ for _ in ()).throw(RuntimeError("bad sekrit-token-123")))
    with caplog.at_level(logging.DEBUG):
        w.run()
        monkeypatch.setattr(plex_watch, "library_items",
                            lambda: (_ for _ in ()).throw(RuntimeError("x sekrit-token-123")))
        w.runner.sleep = lambda s: w.runner.stop.set()
        w.runner.run_forever()
        runner.log.error("direct sekrit-token-123", exc_info=(RuntimeError, RuntimeError("sekrit-token-123"), None))
    assert "plex read sessions failed" in caplog.text
    assert "sekrit-token-123" not in caplog.text
    assert all("sekrit-token-123" not in (r.exc_text or "") for r in caplog.records)


def test_pass_exception_does_not_kill_loop(w):
    n = {"calls": 0}
    good = w.items

    def items():
        n["calls"] += 1
        if n["calls"] < 3:
            raise RuntimeError("down")
        return good

    w.items = good
    plex_watch.library_items = items  # restored by monkeypatch teardown below
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        if len(sleeps) >= 4:
            w.runner.stop.set()

    w.runner.sleep = sleep
    w.runner.run_forever()
    assert w.runner.passes == 4 and w.runner.errors == 2
    assert os.path.exists(w.runner.heartbeat_path)


def test_healthz_localhost_only(w):
    w.run()
    srv = runner.start_health_server(w.runner, "127.0.0.1:0")
    try:
        port = srv.server_address[1]
        body = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5))
        assert body["passes"] == 1 and body["last_pass_ts"] == NIGHT
        assert "counts" in body
    finally:
        srv.shutdown()
    with pytest.raises(ValueError):
        runner.start_health_server(w.runner, "0.0.0.0:0")


# ---------------------------------------------------------------- config


def test_config_defaults_and_overrides(tmp_path):
    c = Config.from_env({"TIERING_DB": str(tmp_path / "t.db")})
    assert c.apply is False and c.promote_concurrency == 2
    assert c.window == (120, 360) and c.demote_bytes_per_night == 200 * GB
    assert c.hot.never_sections == ("Adult",) and c.pass_seconds == 60
    assert c.hot.new_days == 30 and c.hot.idle_days == 182 and c.hot.near_end_eps == 3
    assert c.alerts == str(tmp_path / "alerts.jsonl") and c.http == "127.0.0.1:8471"
    c = Config.from_env({"TIERING_DB": str(tmp_path / "t.db"), "TIERING_APPLY": "1",
                         "TIERING_GATE_PATH_MAP": "/a=/data/a", "TIERFS_STUB_ROOTS": "/d/s",
                         "TIERFS_EVENTS": str(tmp_path / "ev.jsonl"), "TIERFS_MOUNT": "/tfs",
                         "TIERFS_MANIFESTS": "/m",
                         "TIERING_NEVER_SECTIONS": "A, B", "TIERING_KEEP_4K": "1",
                         "TIERING_MAX_STREAM_KBPS": "9000", "TIERING_DEMOTE_GB_PER_NIGHT": "1.5"})
    assert c.apply and c.hot.never_sections == ("A", "B") and c.hot.keep_4k
    assert c.hot.max_stream_kbps == 9000 and c.demote_bytes_per_night == int(1.5 * GB)


def test_rule_timing_env(tmp_path):
    c = Config.from_env({"TIERING_DB": str(tmp_path / "t.db"), "TIERING_NEW_DAYS": "0.5",
                         "TIERING_IDLE_DAYS": "0.01", "TIERING_NEAR_END_EPS": "1"})
    assert c.hot.new_days == 0.5 and c.hot.idle_days == 0.01 and c.hot.near_end_eps == 1


def test_always_window(tmp_path, monkeypatch):
    c = Config.from_env({"TIERING_DB": str(tmp_path / "t.db"),
                         "TIERING_DEMOTE_WINDOW": "00:00-24:00"})
    assert c.window == (0, 1440)
    w = World(tmp_path, monkeypatch, clock_t=NOON, window=c.window)
    w.row("a", 1, w.movie(1), "whole")
    w.run()
    assert w.ops("demote") == ["a"]
    for h in (0, 5, 23):
        assert runner.night_start(datetime(2026, 3, 10, h, 59).timestamp(), c.window) is not None


def test_pass_seconds_sets_interval(tmp_path, monkeypatch):
    c = Config.from_env({"TIERING_DB": str(tmp_path / "t.db"), "TIERING_PASS_SECONDS": "2.5"})
    assert c.pass_seconds == 2.5
    w = World(tmp_path, monkeypatch, pass_seconds=2.5)
    sleeps = []
    w.runner.sleep = lambda s: (sleeps.append(s), w.runner.stop.set())
    w.runner.run_forever()
    assert sleeps == [2.5]


# ---- follow-up fixes


def test_qualified_row_reaches_ops_with_sha256(w):
    w.row("a", 1, w.movie(1), "whole")
    w.state.rows["a"]["sha256"] = None
    w.run()
    assert w.ops("demote") == ["a"]
    got = w.demoted_rows["a"]
    assert got["sha256"] == "ff" * 32 and got["nzb_path"] == "/n.nzb"
    assert got["nzb_path2"] == "/n2.nzb" and got["remote_path"] == "r"
    assert got["restore_score"] == 2 and got["restore_note"] == "ok"
    assert "steps" not in w.state.rows["a"]


def _TFS(tmp_path):
    return {"TIERFS_EVENTS": str(tmp_path / "ev.jsonl"), "TIERFS_MOUNT": "/tfs",
            "TIERFS_MANIFESTS": "/m"}


def test_apply_needs_gate_path_map(tmp_path):
    env = {"TIERING_DB": str(tmp_path / "t.db"), "TIERING_APPLY": "1",
           "TIERFS_STUB_ROOTS": "/mnt/disk1/s", **_TFS(tmp_path)}
    with pytest.raises(ValueError, match="TIERING_GATE_PATH_MAP"):
        Config.from_env(env)
    with pytest.raises(ValueError):
        Config.from_env({**env, "TIERING_GATE_PATH_MAP": " , "})
    assert runner.main(["--once"], env=env, deps=object()) == 2
    c = Config.from_env({**env, "TIERING_GATE_PATH_MAP": "/mnt/a=/data/a"})
    assert c.gate_path_map == [("/mnt/a", "/data/a")]
    assert Config.from_env({"TIERING_DB": env["TIERING_DB"]}).apply is False


def test_apply_needs_stub_roots(tmp_path):
    env = {"TIERING_DB": str(tmp_path / "t.db"), "TIERING_APPLY": "1",
           "TIERING_GATE_PATH_MAP": "/mnt/a=/data/a", **_TFS(tmp_path)}
    with pytest.raises(ValueError, match="TIERFS_STUB_ROOTS"):
        Config.from_env(env)
    assert runner.main(["--once"], env=env, deps=object()) == 2
    c = Config.from_env({**env, "TIERFS_STUB_ROOTS": "/mnt/disk1/s,/mnt/disk2/s"})
    assert c.stub_roots == "/mnt/disk1/s,/mnt/disk2/s"
    assert Config.from_env({"TIERING_DB": env["TIERING_DB"]}).apply is False


def _two_disks(tmp_path, monkeypatch, names=("one",)):
    d1, d2 = tmp_path / "d1", tmp_path / "d2"
    for d in (d1, d2):
        d.mkdir()
    pm = paths.parse_path_map(f"/share={d1},/share={d2}")
    w = World(tmp_path, monkeypatch, path_map=pm)
    for i, name in enumerate(names, 1):
        w.items.append({"ratingKey": str(i), "type": "movie", "addedAt": 0, "section": "Movies",
                        "files": [f"/share/{name}.mkv"]})
        w.state.rows[name] = dict(id=name, rating_key=str(i), lib_path=f"/share/{name}.mkv",
                                  state="whole", size=GB, sha256="aa", updated_ts=0)
    return w, d1, d2


def test_demote_keeps_share_path_and_skips_ambiguous(tmp_path, monkeypatch, caplog):
    w, d1, d2 = _two_disks(tmp_path, monkeypatch, ("one", "two", "gone"))
    (d1 / "one.mkv").write_text("x")
    (d1 / "two.mkv").write_text("x")
    (d2 / "two.mkv").write_text("x")
    with caplog.at_level(logging.WARNING, logger="tiering.runner"):
        w.run()
    assert w.ops("demote") == ["one"]
    assert w.demoted_rows["one"]["lib_path"] == "/share/one.mkv"  # the DB row, unchanged
    assert ("gate", str(d1 / "one.mkv")) in w.calls
    assert w.state.rows["two"]["state"] == "whole"
    skipped = [r for r in caplog.records if "skipping" in r.getMessage()]
    assert len(skipped) == 2


def test_whole_file_moves_between_disks_row_keeps_id(tmp_path, monkeypatch):
    w, d1, d2 = _two_disks(tmp_path, monkeypatch)
    (d1 / "one.mkv").write_text("x")
    seen = []
    orig = w.runner.deps.gate
    w.runner.deps.gate = lambda p: (seen.append(p), "wait")[1]
    w.run()
    assert seen == [str(d1 / "one.mkv")] and w.ops("demote") == []
    os.rename(d1 / "one.mkv", d2 / "one.mkv")  # a mover took it to the other disk
    w.runner.deps.gate = orig
    w.clock.t += 86400  # the next night; tonight's try is spent
    w.run()
    assert w.ops("demote") == ["one"]
    assert ("gate", str(d2 / "one.mkv")) in w.calls
    assert w.demoted_rows["one"]["id"] == "one"
    assert w.demoted_rows["one"]["lib_path"] == "/share/one.mkv"
    assert list(w.state.rows) == ["one"]


def test_duplicate_on_both_disks_is_skipped(tmp_path, monkeypatch):
    w, d1, d2 = _two_disks(tmp_path, monkeypatch)
    (d1 / "one.mkv").write_text("x")
    (d2 / "one.mkv").write_text("x")
    w.run()
    assert w.ops("demote") == [] and w.ops("qualify") == []
    assert w.state.rows["one"]["state"] == "whole"


def test_reconcile_does_not_fail_a_row_whose_disk_path_is_unresolved(tmp_path, monkeypatch):
    w, d1, d2 = _two_disks(tmp_path, monkeypatch, ("gone", "dup", "ok"))
    for n in ("dup", "ok"):
        w.state.rows[n]["state"] = "offloaded"
    w.state.rows["gone"]["state"] = "offloaded"  # on neither disk
    os.symlink("/tfs/dup.mkv", d1 / "dup.mkv")
    os.symlink("/tfs/dup.mkv", d2 / "dup.mkv")  # on both
    os.symlink("/tfs/ok.mkv", d2 / "ok.mkv")
    w.run()
    assert w.state.rows["gone"]["state"] == "offloaded"
    assert w.state.rows["dup"]["state"] == "offloaded"
    assert w.state.rows["ok"]["state"] == "offloaded"
    os.unlink(d2 / "ok.mkv")
    (d2 / "ok.mkv").write_text("replaced")  # resolved, and a real file now
    w.run()
    assert w.state.rows["ok"]["state"] == "failed"


def test_promote_gets_the_unchanged_row(tmp_path, monkeypatch):
    w, d1, d2 = _two_disks(tmp_path, monkeypatch)
    w.state.rows["one"]["state"] = "offloaded"
    os.symlink("/tfs/one.mkv", d2 / "one.mkv")
    w.deck = [{"ratingKey": "1"}]
    w.run()
    assert w.ops("promote") == ["one"]
    assert w.state.rows["one"]["lib_path"] == "/share/one.mkv"


def test_load_deps_passes_path_map_and_no_stub_root(tmp_path, monkeypatch):
    import types
    got = {}
    pkg = runner.__package__
    ops = types.ModuleType(f"{pkg}.ops")
    ops.demote = lambda db, row, **kw: got.update(demote=kw)
    ops.promote = lambda db, id, reader, torrent=None, **kw: (
        got.update(promote=kw, rd=reader, torrent=torrent) or types.SimpleNamespace(ok=False))
    ops._read_restore_nzb = lambda path: b""  # the promote's article reader takes it (c73319a)
    alt = types.ModuleType(f"{pkg}.altmount")
    alt.WebDavReader = lambda: "reader"
    monkeypatch.setitem(sys.modules, f"{pkg}.ops", ops)
    monkeypatch.setitem(sys.modules, f"{pkg}.altmount", alt)
    monkeypatch.setitem(sys.modules, f"{pkg}.state", types.ModuleType(f"{pkg}.state"))
    # `from . import ops` prefers the package attribute: an earlier test that imported the real
    # module would otherwise win over the stand-in.
    for name, mod in (("ops", ops), ("altmount", alt), ("state", sys.modules[f"{pkg}.state"])):
        monkeypatch.setattr(sys.modules[pkg], name, mod, raising=False)
    from offload import wiring
    monkeypatch.setattr(wiring, "qualify_from_env", lambda env=None: "q")
    monkeypatch.setattr(wiring, "weekly_from_env", lambda env=None: "w")
    monkeypatch.setattr(wiring, "check", lambda env=None: None)
    pm = paths.parse_path_map("/share=/d1")
    deps = runner.load_deps(Config(db=str(tmp_path / "t.db"), path_map=pm, apply=True,
                                   gate_path_map=[("/a", "/b")], stub_roots="/d1/s"))
    deps.demote("db", {"id": "x"}, True)
    deps.promote("db", {"id": "x"}, True)
    assert got["demote"]["path_map"] == pm and "stub_root" not in got["demote"]
    assert got["promote"]["path_map"] == pm
    assert not isinstance(got["rd"], runner._HeldCopy)
    holds = tmp_path / "holds.json"  # a test row with a kept copy is read from it, below its lost stretches
    holds.write_text('{"x": {"hold_path": "/nope"}}')
    monkeypatch.setenv("TIERING_TEST_HOLDCOPY_FILE", str(holds))
    deps.promote("db", {"id": "x"}, True)
    assert isinstance(got["rd"], runner._HeldCopy)
    monkeypatch.setattr(runner, "_test_dead", lambda id: [(0, 4)])
    deps.promote("db", {"id": "x"}, True)
    assert isinstance(got["rd"], runner._ZeroRanges)
    # a finished torrent would bring the test's lost stretch and no rebuild would run: only a test that asks gets it
    monkeypatch.setattr(runner.torrent, "hook_for", lambda *a, **k: types.SimpleNamespace(tr=None))
    par2 = tmp_path / "par2.json"
    monkeypatch.setenv("TIERING_TEST_PAR2_FILE", str(par2))
    for mark, dead, on in (("{}", [(0, 4)], False), ('{"x": true}', [(0, 4)], False),
                           ('{"x": "torrent"}', [(0, 4)], True), ("{}", [], True)):
        par2.write_text(mark)
        monkeypatch.setattr(runner, "_test_dead", lambda id, dead=dead: dead)
        deps.promote("db", {"id": "x"}, True)
        assert (got["torrent"] is not None) is on, (mark, dead)


def test_load_deps_confirm_exact_judges_articles_across_both_providers(tmp_path, monkeypatch):
    """The per-provider wiring: two real-shaped checkers, each lacking a different article, are a
    readable copy (the chunk read decides); both lacking the same article is gone. Handing lostcheck a
    combined status instead of the per-provider answers would make every verdict "unsure"."""
    import types
    pkg = runner.__package__
    reads = []
    ops = importlib.import_module(f"{pkg}.ops")
    alt = importlib.import_module(f"{pkg}.altmount")
    monkeypatch.setattr(ops, "_read_restore_nzb", lambda p: b"<nzb/>")
    monkeypatch.setattr(ops, "recheck_chunk_verdict",
                        lambda row, reader, offset, manifests, pauses=(): reads.append(offset) or "right")

    class Reader:
        def size(self, path):
            return 100
    monkeypatch.setattr(alt, "WebDavReader", Reader)
    monkeypatch.setattr(alt, "ImportClient", lambda reader=None, fix_nzb=None, fixed_dir=None: None)
    from offload import wiring

    class Checker:
        def __init__(self, lacks):
            self.lacks = set(lacks)
            self.again = None  # what a second look (check_ids) lacks; None: the same as the full STAT

        def __call__(self, path):
            return {"total": 5, "missing": len(self.lacks), "missing_ids": sorted(self.lacks)}

        def check_ids(self, ids):
            lacks = self.lacks if self.again is None else self.again
            miss = [i for i in ids if i in lacks]
            return {"total": len(ids), "missing": len(miss), "missing_ids": miss}
    fake = types.SimpleNamespace(stat_primary=Checker(["b"]), stat_secondary=Checker(["a"]))
    monkeypatch.setattr(wiring, "clients", lambda env=None: fake)
    monkeypatch.setattr(wiring, "qualify_from_env", lambda env=None: "q")
    monkeypatch.setattr(wiring, "weekly_from_env", lambda env=None: "w")
    monkeypatch.setattr(wiring, "check", lambda env=None: None)
    monkeypatch.delenv("TIERING_QUALIFY_FACTORY", raising=False)
    nzb = tmp_path / "e.nzb"
    nzb.write_bytes(b"<nzb/>")
    row = {"id": "a", "state": "failed", "nzb_path": str(nzb), "remote_path": "/r/a.mkv", "size": 100,
           "head_len": 10}
    deps = runner.load_deps(Config(db=str(tmp_path / "t.db"), gate_path_map=[("/a", "/b")]))
    assert deps.confirm_exact(None, row) == "readable" and len(reads) == 1
    fake.stat_primary.lacks, fake.stat_secondary.lacks = {"a"}, {"a"}
    assert deps.confirm_exact(None, row) == "gone" and len(reads) == 1
    # both full STATs lack "a", but the second look finds it on the primary: the ids are asked again
    # through each provider's check_ids before they are believed, and the chunk read decides
    fake.stat_primary.again = set()
    assert deps.confirm_exact(None, row) == "readable" and len(reads) == 2


def test_the_par2_way_gets_a_reader_that_remembers_nothing_of_the_own_articles_try(tmp_path, monkeypatch):
    mod = {n: importlib.import_module(f"{runner.__package__}.{n}")
           for n in ("ops", "altmount", "usenet_read", "nntp_stat", "repair")}
    from offload import wiring
    for n in ("qualify_from_env", "weekly_from_env", "check"):
        monkeypatch.setattr(wiring, n, lambda env=None: None)
    monkeypatch.delenv("TIERING_QUALIFY_FACTORY", raising=False)
    monkeypatch.setattr(mod["altmount"], "WebDavReader", lambda: "reader")
    monkeypatch.setattr(mod["altmount"], "ImportClient", lambda reader=None, fix_nzb=None, fixed_dir=None: None)
    monkeypatch.setattr(mod["ops"], "_read_restore_nzb", lambda p: b"<nzb/>")
    monkeypatch.setattr(mod["nntp_stat"].ProviderCfg, "from_env", classmethod(lambda cls, n, env=None: n))
    closed, used = [], []

    class File:
        def __init__(self, *a, **kw):
            pass

        def close(self):
            closed.append(self)

    class Hook:
        def __init__(self, db, id, nzb, read, usenet):
            self.usenet = usenet

        def restore_own(self, *a):
            used.append(self.usenet())

        def restore(self, *a):
            used.append(self.usenet())
            return {"lost": 1}
    monkeypatch.setattr(mod["usenet_read"], "UsenetFile", File)
    monkeypatch.setattr(mod["repair"], "Hook", Hook)
    deps = runner.load_deps(Config(db=str(tmp_path / "t.db"), gate_path_map=[("/a", "/b")]))
    row = {"id": "a", "nzb_path": "n", "remote_path": "/r/a.mkv", "size": 9}
    assert deps.repair_exact(None, row, "lib", "tmp", "w", [(0, 1)])[1] == {"lost": 1}
    assert len(used) == 2 and used[0] is not used[1] and closed == used  # both are closed


def test_register_unhealthy_results_block_demotes_and_alert(tmp_path, monkeypatch):
    def r(**kw):
        return {"listed": 100, "missing_local": 0, "ambiguous": 0, "errors": 0, **kw}
    cases = [(r(missing_local=6), True),
             (r(missing_local=3, ambiguous=3), True), (r(missing_local=5), False),
             (r(), False), ({"new": 2}, True), ({}, True), (r(listed=0), True),
             ({"missing_local": 1}, True), (None, True), (r(errors=[1]), True),
             (r(ambiguous="0"), True), (r(missing_local=True), True),
             (r(on_pool=40), False), (r(on_pool=40, missing_local=6), True)]  # on_pool is not missing
    for i, (res, bad) in enumerate(cases):
        sub = tmp_path / str(i)
        sub.mkdir()
        w = World(sub, monkeypatch)
        w.runner.deps.register = lambda db, apply, res=res: res
        w.row("a", 1, w.movie(1), "whole")
        w.run()
        assert (w.ops("demote") == []) is bad, res
        alerts = [json.loads(line) for line in open(w.cfg.alerts)] if \
            os.path.exists(w.cfg.alerts) else []
        assert bool([a for a in alerts if a["kind"] == "register_failed"]) is bad, res


def test_ops_events_alert_once_per_id(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.state.evlog.append(("a", "promote_short_remote", {"offset": 5}))
    w.state.evlog.append(("b", "takeover_orphan", {"stub": "/s/b.mkv"}))
    w.state.evlog.append(("c", "qualify_failed", {}))
    w.run()
    w.state.evlog.append(("a", "promote_short_remote", {"offset": 5}))
    w.run()
    got = sorted((a["kind"], a["id"]) for a in map(json.loads, open(w.cfg.alerts)))
    assert got == [("promote_short_remote", "a"), ("takeover_orphan", "b")]
    w2 = Runner(w.cfg, w.runner.deps, clock=w.clock, sleep=lambda s: None)  # restart
    w2.run_pass(wait=True)
    assert len(open(w.cfg.alerts).readlines()) == 2


def test_register_runs_once_a_night_before_window(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=NOON)
    calls = []
    w.runner.deps.register = lambda db, apply: calls.append(apply) or dict(GOOD_REGISTER)
    w.row("a", 1, w.movie(1), "whole")
    w.run()
    assert calls == []  # 12:00 is more than an hour before 02:00
    w.clock.t = datetime(2026, 3, 11, 1, 30).timestamp()
    w.run()
    w.run()
    assert calls == [True]
    w.clock.t = datetime(2026, 3, 11, 3, 0).timestamp()
    w.run()
    assert calls == [True] and w.ops("demote") == ["a"]
    w.clock.t = datetime(2026, 3, 12, 1, 30).timestamp()
    w.run()
    assert calls == [True, True]


def test_register_failure_skips_the_nights_demotes(tmp_path, monkeypatch, caplog):
    w = World(tmp_path, monkeypatch, clock_t=NIGHT)

    def boom(db, apply):
        raise RuntimeError("arr down")
    w.runner.deps.register = boom
    w.row("a", 1, w.movie(1), "whole")
    with caplog.at_level(logging.ERROR, logger="tiering.runner"):
        w.run()
    assert w.ops("demote") == [] and w.ops("qualify") == []
    assert any("register failed" in r.getMessage() for r in caplog.records)


def _register_alerts(w):
    if not os.path.exists(w.cfg.alerts):
        return 0
    return sum(1 for line in open(w.cfg.alerts) if json.loads(line)["kind"] == "register_failed")


def test_register_an_arr_did_not_answer_is_tried_again(tmp_path, monkeypatch):
    t0 = datetime(2026, 3, 11, 1, 30).timestamp()
    w = World(tmp_path, monkeypatch, clock_t=t0)
    results = [dict(GOOD_REGISTER, errors=2), dict(GOOD_REGISTER, errors=1), dict(GOOD_REGISTER)]
    calls = []
    w.runner.deps.register = lambda db, apply: calls.append(apply) or results[len(calls) - 1]
    w.row("a", 1, w.movie(1), "whole")
    w.run()
    w.run()  # before the retry delay: no second try
    assert len(calls) == 1 and _register_alerts(w) == 0
    w.clock.t = t0 + runner.REGISTER_RETRY
    w.run()
    w.clock.t = t0 + 2 * runner.REGISTER_RETRY
    w.run()
    w.run()
    assert len(calls) == 3 and _register_alerts(w) == 0
    w.clock.t = datetime(2026, 3, 11, 3, 0).timestamp()
    w.run()
    assert len(calls) == 3 and w.ops("demote") == ["a"]


def test_register_alerts_when_the_last_try_fails(tmp_path, monkeypatch):
    t0 = datetime(2026, 3, 11, 1, 30).timestamp()
    w = World(tmp_path, monkeypatch, clock_t=t0)
    calls = []

    def boom(db, apply):
        calls.append(apply)
        raise RuntimeError("arr down")
    w.runner.deps.register = boom
    w.row("a", 1, w.movie(1), "whole")
    for i in range(runner.REGISTER_TRIES):
        w.clock.t = t0 + i * runner.REGISTER_RETRY
        w.run()
        assert _register_alerts(w) == (1 if i == runner.REGISTER_TRIES - 1 else 0)
    w.clock.t = t0 + runner.REGISTER_TRIES * runner.REGISTER_RETRY
    w.run()
    assert len(calls) == runner.REGISTER_TRIES and _register_alerts(w) == 1
    w.clock.t = datetime(2026, 3, 11, 3, 0).timestamp()
    w.run()
    assert w.ops("demote") == []


def test_register_missing_files_are_not_tried_again(tmp_path, monkeypatch):
    t0 = datetime(2026, 3, 11, 1, 30).timestamp()
    w = World(tmp_path, monkeypatch, clock_t=t0)
    calls = []
    w.runner.deps.register = lambda db, apply: calls.append(apply) or dict(GOOD_REGISTER, missing_local=50)
    w.row("a", 1, w.movie(1), "whole")
    w.run()
    assert len(calls) == 1 and _register_alerts(w) == 1
    w.clock.t = t0 + runner.REGISTER_RETRY
    w.run()
    w.clock.t = datetime(2026, 3, 11, 3, 0).timestamp()
    w.run()
    assert len(calls) == 1 and _register_alerts(w) == 1 and w.ops("demote") == []


def test_register_dry_run_passes_apply_false(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, apply=False)
    calls = []
    w.runner.deps.register = lambda db, apply: calls.append(apply) or dict(GOOD_REGISTER)
    w.row("a", 1, w.movie(1), "whole")
    w.run()
    assert calls == [False] and w.ops("demote") == []
    assert w.ops("qualify") == []


def test_slot_timeout_alerts_once_per_id_per_night_and_counts(tmp_path, monkeypatch):
    ev = tmp_path / "events.jsonl"
    w = World(tmp_path, monkeypatch, events=str(ev))
    w.row("s", 1, w.movie(1), "offloaded")

    def put(t, i="s"):
        with open(ev, "a") as fh:
            fh.write(json.dumps({"ts": t, "id": i, "ev": "slot_timeout"}) + "\n")
    put(NIGHT - 5)
    put(NIGHT - 4)
    put(NIGHT - 3, "t")
    c = w.run()
    assert c["slot_timeouts"] == 3
    kinds = [json.loads(line) for line in open(w.cfg.alerts)]
    assert sorted(k["id"] for k in kinds) == ["s", "t"]
    assert all(k["kind"] == "slot_timeout" for k in kinds)
    assert w.state.rows["s"]["state"] == "offloaded"
    put(NIGHT - 2)
    c = w.run()
    assert c["slot_timeouts"] == 1 and len(open(w.cfg.alerts).readlines()) == 2
    w.clock.t = NIGHT + 86400
    put(NIGHT + 86400 - 1)
    w.run()
    assert len(open(w.cfg.alerts).readlines()) == 3


def _fake_intake(monkeypatch, calls):
    import types
    pkg = runner.__package__

    def mk(name, **attrs):
        m = types.ModuleType(f"{pkg}.{name}")
        m.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, f"{pkg}.{name}", m)
        monkeypatch.setattr(sys.modules[pkg], name, m, raising=False)  # `from . import x` takes the package's own when a test before imported it

    class Cfg:
        @staticmethod
        def from_env(name, env=None):
            e = env or {}
            return None if ("NO_SECONDARY" in e and name == "secondary") or ("NO_PRIMARY" in e and name == "primary") else name

    mk("nntp_stat", ProviderCfg=Cfg, Checker=lambda *cfgs, body_file=None: ("checker", *cfgs))
    mk("newznab", load_indexers=lambda raw: [("idx", raw)],
       NewznabClient=lambda ix, state_path=None: ("indexers", ix, state_path))
    mk("altmount", WebDavReader=lambda: "reader",
       ImportClient=lambda reader=None, fix_nzb=None, fixed_dir=None: ("importer", reader))
    mk("qualify", qualify=lambda row, **kw: (calls.append((row, kw)), "result")[1])


def test_wiring_reports_unreadable_feeds_only_when_configured(tmp_path, monkeypatch):
    from offload import wiring
    import types
    _fake_intake(monkeypatch, [])
    got = []
    nz = types.ModuleType(f"{runner.__package__}.newznab")
    nz.load_indexers = lambda raw: []
    nz.NewznabClient = lambda ix, state_path=None, **kw: got.append(kw) or "indexers"
    monkeypatch.setitem(sys.modules, f"{runner.__package__}.newznab", nz)
    env = {"TIERING_DB": str(tmp_path / "t.db"), "NEWZNAB_INDEXERS": "[]"}
    wiring.check(env)
    assert got == [{}]  # off by default: the client is built exactly as before
    wiring.check({**env, "ESCALATION_QUEUE_URL": "http://queue.example.test:8080", "ESCALATION_QUEUE_TOKEN": "t" * 32})
    assert got == [{}, {}]  # all three settings or nothing
    wiring.check({**env, "ESCALATION_QUEUE_URL": "http://queue.example.test:8080", "ESCALATION_QUEUE_TOKEN": "t" * 32,
                  "ESCALATION_REPO": "owner/repo"})
    assert list(got[2]) == ["on_unreadable"] and callable(got[2]["on_unreadable"])


def test_wiring_builds_clients_from_env(tmp_path, monkeypatch):
    from offload import wiring
    calls = []
    _fake_intake(monkeypatch, calls)
    env = {"TIERING_DB": str(tmp_path / "t.db"), "NEWZNAB_INDEXERS": "[]"}
    fn = wiring.qualify_from_env(env)
    assert fn({"id": "a"}) == "result"
    row, kw = calls[0]
    assert kw["stat_primary"] == ("checker", "primary", "secondary")  # both count as one
    assert kw["stat_secondary"] is None
    assert kw["reader"] == "reader" and kw["importer"] == ("importer", "reader")
    assert kw["indexers"] == ("indexers", [("idx", "[]")], str(tmp_path / "newznab_state.json"))
    assert kw["archive_dir"] == str(tmp_path / "nzb")
    env["TIERING_NZB_DIR"] = "/x/nzb"
    wiring.qualify_from_env(env)({"id": "b"})
    assert calls[1][1]["archive_dir"] == "/x/nzb"
    # the clients are built on the first call: a missing provider fails there and in check()
    import types
    wk = types.ModuleType(f"{runner.__package__}.weekly")
    wk.run_weekly = lambda db, **kw: []
    monkeypatch.setitem(sys.modules, f"{runner.__package__}.weekly", wk)
    bad = {**env, "NO_SECONDARY": "1"}
    fn = wiring.qualify_from_env(bad)
    weekly = wiring.weekly_from_env(bad)
    with pytest.raises(wiring.WiringError):
        fn({"id": "c"})
    with pytest.raises(wiring.WiringError):
        weekly("db")
    with pytest.raises(wiring.WiringError):
        wiring.check(bad)
    assert len(calls) == 2
    # TIERING_SINGLE_PROVIDER accepts the primary alone: no secondary checker
    one = {**bad, "TIERING_SINGLE_PROVIDER": "1"}
    wiring.check(one)
    wiring.qualify_from_env(one)({"id": "d"})
    assert calls[2][1]["stat_primary"] == ("checker", "primary") and calls[2][1]["stat_secondary"] is None
    with pytest.raises(wiring.WiringError):  # never the primary
        wiring.check({**one, "NO_PRIMARY": "1"})


def test_dry_run_loads_without_usenet_settings_apply_does_not(tmp_path, monkeypatch):
    """A dry run never qualifies a file or runs the weekly check, so it starts with no
    providers, indexers or AltMount API. APPLY checks them at start."""
    import types
    from offload import wiring
    pkg = runner.__package__
    _fake_intake(monkeypatch, [])
    mk = types.ModuleType(f"{pkg}.weekly")
    mk.run_weekly = lambda db, **kw: []
    monkeypatch.setitem(sys.modules, f"{pkg}.weekly", mk)
    for name in ("ops", "state"):
        monkeypatch.setitem(sys.modules, f"{pkg}.{name}", types.ModuleType(f"{pkg}.{name}"))
    monkeypatch.delenv("TIERING_QUALIFY_FACTORY", raising=False)
    monkeypatch.setenv("NO_SECONDARY", "1")  # the fake ProviderCfg: no secondary provider
    monkeypatch.setattr(wiring, "_clients", {})
    cfg = dict(db=str(tmp_path / "t.db"), gate_path_map=[("/a", "/b")])
    deps = runner.load_deps(Config(**cfg))
    assert callable(deps.qualify) and callable(deps.weekly)
    with pytest.raises(wiring.WiringError):
        runner.load_deps(Config(**cfg, apply=True))


def test_main_reports_a_settings_error_and_exits_2(tmp_path, monkeypatch, caplog):
    from offload import wiring

    def boom(cfg):
        raise wiring.WiringError("NNTP_PRIMARY_HOST is not set")
    monkeypatch.setattr(runner, "load_deps", boom)
    env = {"TIERING_DB": str(tmp_path / "t.db"), "TIERING_GATE_PATH_MAP": "/a=/b"}
    with caplog.at_level("ERROR"):
        assert runner.main(["--once"], env=env) == 2
    assert "settings: WiringError: NNTP_PRIMARY_HOST is not set" in caplog.text
    assert runner.acquire_lock(env["TIERING_DB"]) is not None  # the lock was let go


def test_default_factory_is_wiring(tmp_path, monkeypatch):
    from offload import wiring
    monkeypatch.delenv("TIERING_QUALIFY_FACTORY", raising=False)
    monkeypatch.setattr(wiring, "qualify_from_env", lambda env=None: "built")
    monkeypatch.setattr(wiring, "weekly_from_env", lambda env=None: "weekly")
    _fake_intake(monkeypatch, [])
    import types
    for name in ("ops", "state"):
        monkeypatch.setitem(sys.modules, f"{runner.__package__}.{name}",
                            types.ModuleType(f"{runner.__package__}.{name}"))
    cfg = Config(db=str(tmp_path / "t.db"), gate_path_map=[("/a", "/b")])
    deps = runner.load_deps(cfg)
    assert deps.qualify == "built" and deps.register is not None and deps.weekly == "weekly"


_HAVE_INTAKE = all(importlib.util.find_spec(f"offload.{m}") for m in
                   ("qualify", "nntp_stat", "newznab", "altmount", "register"))


@pytest.mark.skipif(not _HAVE_INTAKE, reason="tiering-intake (#82) is not merged yet")
def test_wiring_against_real_intake_modules(tmp_path, monkeypatch):
    from offload import wiring
    env = {"TIERING_DB": str(tmp_path / "t.db"), "NNTP_PRIMARY_HOST": "p.example",
           "NNTP_SECONDARY_HOST": "s.example", "NEWZNAB_INDEXERS": "[]",
           "ALTMOUNT_URL": "https://altmount.example", "ALTMOUNT_API_KEY": "k",
           "TIERFS_REMOTE_BASE": "https://dav.example"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert callable(wiring.qualify_from_env(env))


def test_demotes_yield_to_a_watched_promote(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    seen = []
    w.runner._yield_to_watched = lambda id=None: seen.append(id)
    w.row("a", 1, w.movie(1), "whole")
    w.run()
    assert w.ops("demote") == ["a"] and seen == [None], "the demote worker yields before each file"


def test_yield_blocks_only_while_someone_else_is_watched(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    r = w.runner
    monkeypatch.setattr(runner, "YIELD_POLL", 0.01)
    r.promote_running.update({"x", "y"})
    r.watched["x"] = w.clock()
    done = threading.Event()
    th = threading.Thread(target=lambda: (r._yield_to_watched("y"), done.set()), daemon=True)
    th.start()
    assert not done.wait(0.2), "y waits while x, which someone watches, is fetched"
    r._yield_to_watched("x")  # x is the watched one: it never waits on itself
    r.watched["y"] = w.clock()
    assert done.wait(2), "y is watched now too: both go"
    r.watched.pop("y")
    r.promote_running.discard("x")
    r._yield_to_watched("y")  # nothing watched is running


def test_a_promote_reads_slowly_from_a_disk_someone_plays_from(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    r = w.runner
    waits = []
    monkeypatch.setattr(r.stop, "wait", waits.append)
    r.promote_dev.update({"y": 7, "z": 8})
    r.played_devs = (w.clock(), frozenset({7}))
    r._yield_to_watched("z")  # another disk: full speed
    r._yield_to_watched(None)  # offloading: full speed
    r._yield_to_watched("y")
    assert waits == [0.0], "the first read goes at once"
    r._yield_to_watched("y")
    assert waits[1:] == [pytest.approx(runner.ops.CHUNK / 12e6, abs=0.01)], "no time passed since: 12 MB/s"
    r.played_devs = (w.clock(), frozenset())
    r._yield_to_watched("y")
    assert len(waits) == 2, "nobody plays from the disk any more: full speed"


def _two_whole(w):
    a, b = w.movie(1), w.movie(2)
    w.row("a", 1, a, "whole")
    w.row("b", 2, b, "whole")
    return a, b


def test_only_paths_unset_changes_nothing(w):
    assert w.cfg.only_paths == frozenset()
    assert Config.from_env({"TIERING_DB": "/x/t.db"}).only_paths == frozenset()
    assert Config.from_env({"TIERING_DB": "/x/t.db", "TIERING_ONLY_PATHS": " \n "}).only_paths \
        == frozenset()
    _two_whole(w)
    w.run()
    assert sorted(w.ops("demote")) == ["a", "b"]


def test_only_paths_demotes_only_the_listed_file(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    a, b = _two_whole(w)
    w.cfg.only_paths = runner.parse_only_paths(a + "/")  # a trailing slash is stripped
    w.run()
    assert w.ops("demote") == ["a"]
    assert w.state.rows["a"]["state"] == "offloaded" and w.state.rows["b"]["state"] == "whole"


def test_only_paths_unlisted_file_is_never_qualified(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    a, b = _two_whole(w)
    w.cfg.only_paths = frozenset([b])
    w.run()
    w.clock.t += 60
    w.run()
    assert w.ops("qualify") == ["b"] and w.ops("demote") == ["b"]
    assert not [c for c in w.calls if c[0] == "gate" and c[1].endswith("m1.mkv")]


class _Gate:
    """classgate.ClassGate as the pass uses it: admits `yes`, notes what it is given to work out."""
    def __init__(self, *yes):
        self.yes, self.asked = yes, []
        self.movies, self.extra, self.is_test = set(), set(), lambda id: False

    def refresh(self):
        pass

    def ok(self, row):
        return row["id"] in self.yes

    def closed(self, row):
        return False

    def by_twins(self, row):
        return False

    def fill_bg(self, rows):
        self.asked.append([r["id"] for r in rows])


def test_an_unlisted_file_of_a_proven_class_is_demoted(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.cfg.only_paths, w.runner.classgate = frozenset([_two_whole(w)[0]]), _Gate("b")
    for _ in range(3):
        w.run()
        w.clock.t += 60
    assert sorted(w.ops("demote")) == ["a", "b"] and not any(w.runner.classgate.asked)


def test_a_broken_class_file_does_not_stop_the_files_on_the_list(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.cfg.only_paths, w.runner.classgate = frozenset([_two_whole(w)[0]]), _Gate()
    w.runner.classgate.ok = lambda row: tuple(None)
    w.run()
    assert w.ops("demote") == ["a"] and w.runner.classgate.allowed == {"classes": set(), "audio_class": {}}


def test_a_row_no_longer_allowed_after_its_check_is_dropped(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    g = w.runner.classgate = _Gate("a", "b")
    _two_whole(w)
    w.cfg.only_paths = frozenset(["/m/other.mkv"])
    inner = w.runner.deps.qualify

    def qualify(row, **kw):
        g.yes = ()  # the format closes while the file is read
        return inner(row, **kw)
    w.runner.deps.qualify = qualify
    w.run()
    assert w.ops("qualify") and w.ops("demote") == []


def test_the_class_is_worked_out_only_for_files_not_on_the_list(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.cfg.only_paths, w.runner.classgate = frozenset([_two_whole(w)[0]]), _Gate()
    w.run()
    assert w.runner.classgate.asked == [["b"]] and w.ops("demote") == ["a"]


def test_only_paths_unlisted_row_is_not_demoted_by_the_worker_either(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    a, b = _two_whole(w)
    w.cfg.only_paths = frozenset([a])
    w.run()
    w.runner._demote_inner(w.runner.db(), "b", w.clock.t)
    assert w.ops("qualify") == ["a"] and w.ops("demote") == ["a"]


def test_only_paths_never_blocks_a_promote(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    a = w.movie(1)
    w.row("a", 1, a, "whole")
    w.row("p", 2, w.movie(2), "offloaded")
    w.deck = [{"ratingKey": "2"}]
    w.cfg.only_paths = frozenset([a])
    w.run()
    assert w.ops("promote") == ["p"] and w.state.rows["p"]["state"] == "whole"
    assert w.ops("demote") == []  # the pending promote holds this pass's demotes, as before


def test_test_hold_row_is_promoted_only_by_a_viewer(tmp_path, monkeypatch):
    hold = tmp_path / "test-hold.json"
    hold.write_text('{"p": true}')
    monkeypatch.setenv("TIERING_TEST_HOLD_FILE", str(hold))
    w = World(tmp_path, monkeypatch)
    w.row("p", 2, w.movie(2), "offloaded")
    w.row("q", 3, w.movie(3), "offloaded")
    w.deck = [{"ratingKey": "2"}, {"ratingKey": "3"}]
    w.run()
    assert w.ops("promote") == ["q"] and w.state.rows["p"]["state"] == "offloaded"
    w.sessions = [{"ratingKey": "2"}]
    w.run()
    assert "p" in w.ops("promote") and w.state.rows["p"]["state"] == "whole"


def test_only_paths_file_form_with_comments(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    a, b = _two_whole(w)
    lst = tmp_path / "only.txt"
    lst.write_text("# first test file\n\n  " + b + "/  \n  # " + a + "\n")
    cfg = Config.from_env({"TIERING_DB": str(tmp_path / "t.db"),
                           "TIERING_ONLY_PATHS": "@" + str(lst)})
    assert cfg.only_paths == frozenset([b])
    w.cfg.only_paths = cfg.only_paths
    w.run()
    assert w.ops("demote") == ["b"]
    with pytest.raises(ValueError):
        runner.parse_only_paths("@" + str(tmp_path / "missing.txt"))
    lst.write_text("# nothing\n")
    with pytest.raises(ValueError):
        runner.parse_only_paths("@" + str(lst))


def test_only_paths_inline_comma_and_newline():
    got = runner.parse_only_paths("/m/a.mkv, /m/b.mkv/\n/m/c.mkv\n# /m/d.mkv\n,")
    assert got == frozenset(["/m/a.mkv", "/m/b.mkv", "/m/c.mkv"])
    for bad in (",", " , \n", "# /m/a.mkv", "#a,#b"):
        with pytest.raises(ValueError):
            runner.parse_only_paths(bad)


def test_only_paths_match_exactly_no_globs_no_prefixes(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    a, b = _two_whole(w)
    w.cfg.only_paths = frozenset([str(tmp_path / "lib" / "*"), str(tmp_path / "lib"),
                                  a[:-1], a.upper(), a + "x"])
    w.run()
    assert w.ops("demote") == [] and w.ops("qualify") == []


def test_only_paths_startup_logs_count_not_paths(tmp_path, monkeypatch, caplog):
    w = World(tmp_path, monkeypatch)
    a, b = _two_whole(w)
    w.cfg.only_paths = frozenset([a, "/synthetic/nowhere.mkv"])
    with caplog.at_level(logging.INFO, logger="tiering.runner"):
        w.runner.announce_only_paths()
    assert "only 2 path(s)" in caplog.text and "1 path(s) match no row" in caplog.text
    assert a not in caplog.text and "nowhere" not in caplog.text


def test_only_paths_dry_run_logs_skips(tmp_path, monkeypatch, caplog):
    w = World(tmp_path, monkeypatch, apply=False)
    a, b = _two_whole(w)
    w.cfg.only_paths = frozenset([a])
    with caplog.at_level(logging.DEBUG, logger="tiering.runner"):
        w.run()
    assert "demotes skipped by TIERING_ONLY_PATHS: 1" in caplog.text
    assert "plan: demote " + b + " id=b skipped" in caplog.text
    assert "plan: demote " + a + " id=a (idle" in caplog.text and w.calls == []


# ---------------------------------------------------------------- relink at start


def test_relink_at_start_only_offloaded_rows_and_never_stops_the_start(w):
    for id, state in (("a", "offloaded"), ("b", "offloaded"), ("c", "whole")):
        w.row(id, None, w.movie(id), state)
    calls = []

    def relink(db, row, mount_wait):
        calls.append((row["id"], mount_wait))
        if row["id"] == "b":
            raise OSError("boom")
        return "relinked"

    w.runner.deps.relink = relink
    assert w.runner.relink_moved_mount() == {"relinked": 1, "skip": 1}
    assert calls == [("a", 60.0), ("b", 2.0)]  # the first waits for tierfs, the rest barely


def test_relink_at_start_not_in_a_dry_run_or_without_the_dep(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, apply=False)
    w.row("a", None, w.movie("a"), "offloaded")
    calls = []
    w.runner.deps.relink = lambda db, row, mount_wait: calls.append(row["id"]) or "relinked"
    assert w.runner.relink_moved_mount() == {} and calls == []
    w.runner.cfg.apply = True
    w.runner.deps.relink = None
    assert w.runner.relink_moved_mount() == {}


def test_a_night_failure_says_what_failed_and_keeps_it_across_a_restart(tmp_path, monkeypatch):
    # Any failure stops the night's demotes. The skip line once said "a hash check failed tonight" for every kind,
    # a refused hole punch included, which read as data going bad when no hash had failed.
    w = World(tmp_path, monkeypatch)
    w.runner.complete = True
    w.runner._note_failure(w.clock(), "demote 0123abcd raised OpsError: hole punching did not release space")
    w.runner._note_failure(w.clock(), "a later failure the same night")
    block = w.runner._demote_block(w.clock())
    assert block == ("a demote or promote failed tonight "
                     "(demote 0123abcd raised OpsError: hole punching did not release space)")
    assert "hash" not in block
    w.runner.night = w.runner._load_night()
    assert "hole punching" in w.runner._demote_block(w.clock())


def test_a_lost_piece_of_an_offloaded_file_stops_the_night_only_at_the_third_file(tmp_path, monkeypatch):
    # 12-24: one expired article of one offloaded episode, found by the nightly check at 02:57, ended the night's demotes.
    w = World(tmp_path, monkeypatch)
    w.runner.complete = True
    ev = {"offset": 4096, "ts": w.clock()}
    for n, i in enumerate(("a1", "a2", "a3"), 1):
        w.row(i, n, w.movie(n), "offloaded")
    bad = lambda i: w.runner._fail_bad_chunk(w.runner.db(), i, w.state.rows[i], dict(ev), w.clock())  # noqa: E731
    bad("a1"), bad("a2"), bad("a2")  # the same file again is not a third one
    assert not w.runner.night["failed"] and "failed tonight" not in (w.runner._demote_block(w.clock()) or "")
    w.runner.night = w.runner._load_night()  # the count outlives a restart
    bad("a3")
    assert w.runner.night["failed"] and "a3" in w.runner._demote_block(w.clock())


def test_a_promote_that_finds_the_piece_gone_counts_the_same_file_once(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.runner.complete = True
    for why, stops in (("remote unreadable", False), ("chunk mismatch", True)):  # wrong bytes are never wear
        w.runner._note_failure(w.clock(), "promote a1 failed: " + why, id="a1", worn=why != "chunk mismatch")
        assert w.runner.night["failed"] is stops


def test_a_lost_piece_of_a_file_still_being_offloaded_stops_the_night_at_once(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.runner.complete = True
    w.row("a1", 1, w.movie(1), "offloading", step=99)
    w.runner._fail_bad_chunk(w.runner.db(), "a1", w.state.rows["a1"], {"offset": 0, "ts": w.clock()}, w.clock())
    assert w.runner.night["failed"]


def test_a_test_rows_failure_does_not_stop_the_nights_demotes(tmp_path, monkeypatch):
    # a test-dead stretch fails its promote on purpose (12-22: f3's failed promote of a test row stopped the
    # whole night's bulk offload). Test-held, test-dead and test-unreadable rows report through their test.
    w = World(tmp_path, monkeypatch)
    w.runner.complete = True
    for name, val in (("hold", {"t1": True}), ("dead", {"t2": [[0, 4]]}), ("unreadable", {"t3": True})):
        p = tmp_path / f"test-{name}.json"
        p.write_text(json.dumps(val))
        monkeypatch.setenv(f"TIERING_TEST_{name.upper()}_FILE", str(p))
    for i in ("t1", "t2", "t3"):
        w.runner._note_failure(w.clock(), f"promote {i} failed: chunk mismatch", id=i)
    assert not w.runner.night["failed"] and "failed tonight" not in w.runner._demote_block(w.clock())
    w.runner._note_failure(w.clock(), "promote r9 failed: chunk mismatch", id="r9")
    assert w.runner.night["failed"] and "r9" in w.runner._demote_block(w.clock())


def test_a_test_rows_failure_after_its_test_ended_does_not_stop_the_night(tmp_path, monkeypatch):
    # 12-22: f3 ended and removed its marks; the planner then promoted the played test row (on deck) and its
    # failure stopped the night. The setup's hold-copy entry stays until the row is whole again.
    w = World(tmp_path, monkeypatch)
    w.runner.complete = True
    p = tmp_path / "hdr-hold.json"
    p.write_text(json.dumps({"t4": {"copy": "x"}, "t5": {}}))
    monkeypatch.setenv("TIERING_TEST_HOLDCOPY_FILE", str(p))
    w.runner._note_failure(w.clock(), "promote t4 failed: chunk mismatch", id="t4")
    assert not w.runner.night["failed"]
    w.runner._note_failure(w.clock(), "promote t5 failed: chunk mismatch", id="t5")  # an empty entry holds nothing
    assert w.runner.night["failed"] and "t5" in w.runner._demote_block(w.clock())


def test_a_test_rows_promote_does_not_hold_the_nights_demotes(tmp_path, monkeypatch):
    # 12-22: an mp4 test row sat in "promoting" for 17 minutes and the night's demotes waited for it
    w = World(tmp_path, monkeypatch)
    w.runner.complete = True
    p = tmp_path / "test-dead.json"
    p.write_text(json.dumps({"t2": [[0, 4]]}))
    monkeypatch.setenv("TIERING_TEST_DEAD_FILE", str(p))
    w.runner.promote_running.add("t2")
    w.runner.promote_todo.append("t2")
    assert w.runner._demote_block(w.clock()) == ""
    w.runner.promote_running.add("r1")
    assert w.runner._demote_block(w.clock()) == "a promote is pending"


def _restart(w):
    w.runner = Runner(w.cfg, w.runner.deps, clock=w.clock, sleep=lambda s: None)


def test_a_restart_in_the_window_does_not_qualify_tonights_rows_again(w):
    # the night file held tried, prelink and indexers_hold, but a start read back only the counters:
    # every deploy or crash inside the window sent the night's refused rows through the indexers again
    _two_whole(w)
    w.qualify_ok = False
    w.run()
    assert sorted(w.ops("qualify")) == ["a", "b"]
    with w.runner.mu:
        w.runner.night["prelink"] = {"a": "odd file"}
        w.runner.night["indexers_hold"] = w.clock() + 900
        w.runner._save_night()
    _restart(w)
    assert sorted(w.runner.night["tried"]) == ["a", "b"] and w.runner.night["prelink"] == {"a": "odd file"}
    w.runner.complete = True
    assert w.runner._search_held("a", w.clock() + 60)
    w.clock.t += 1000  # past the hold
    w.run()
    assert sorted(w.ops("qualify")) == ["a", "b"]


def test_a_restart_still_resumes_the_offload_it_cut_short_once(w):
    _two_whole(w)
    _raising_demote(w, {"a"}, step=5)  # stands for the kill: the row is left offloading
    w.run()
    assert w.ops("demote") == ["a"] and w.state.rows["a"]["state"] == "offloading"
    with w.runner.mu:  # a kill notes no failure
        w.runner.night.update(failed=False, why="")
        w.runner._save_night()
    _restart(w)
    w.run()
    assert w.ops("demote") == ["a", "a"] and w.runner.night["tried"].count("a") == 1
    with w.runner.mu:
        w.runner.night.update(failed=False, why="")
    w.run()
    assert w.ops("demote").count("a") == 2  # tried in this process: the next night


def test_the_demote_skip_reason_is_logged_when_it_changes_not_every_pass(tmp_path, monkeypatch, caplog):
    w = World(tmp_path, monkeypatch)
    _two_whole(w)
    w.runner._note_failure(w.clock(), "demote 0123abcd failed: refused")
    with caplog.at_level(logging.INFO, logger="tiering.runner"):
        for _ in range(3):
            w.run()
    assert caplog.text.count("demotes skipped: a demote or promote failed tonight (demote 0123abcd failed: refused)") == 1
    assert w.ops("demote") == []


def test_the_rebuild_gate_is_on_unless_set_to_0():
    assert runner.Config.from_env({"TIERING_DB": "/x.db"}).rebuild_gate is True
    assert runner.Config.from_env({"TIERING_DB": "/x.db", "TIERING_REBUILD_GATE": "0"}).rebuild_gate is False


def test_play_screen_open_checks_its_offloaded_row_now(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.row("a", 10, str(tmp_path / "lib" / "a.mkv"), state="offloaded")
    w.row("b", 20, str(tmp_path / "lib" / "b.mkv"), state="offloaded")
    asked = []

    def weekly(db, **kw):
        asked.append(kw)
        for id in kw["only"]:
            w.state.rows[id]["last_check_ts"] = w.clock()
    w.runner.deps.weekly = weekly
    assert w.runner._page_check(None, "10")
    assert asked[0]["only"] == {"a"}
    assert not w.runner._page_check(None, "10")  # checked just now
    assert not w.runner._page_check(None, "99")  # nothing offloaded behind it
    with w.runner.check_mu:  # the scheduled check is running: the page open runs beside it
        assert w.runner._page_check(None, "20")
    assert len(asked) == 2 and asked[1]["only"] == {"b"}


def test_a_check_more_often_than_daily_starts_outside_the_night(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=NIGHT + 10 * 3600, check_every_h=4.0)
    w.runner.deps.weekly = lambda db, **kw: None
    spawned = []
    monkeypatch.setattr(w.runner, "_spawn", lambda fn: spawned.append(fn))
    w.runner.weekly_tried = True
    w.runner._weekly(None, w.clock())
    assert spawned


@pytest.mark.parametrize("minutes,want", [(120, 1 / 6), (45, 0.20), (100, 0.20)])
def test_head_is_the_smaller_of_a_fifth_and_twenty_minutes(tmp_path, monkeypatch, minutes, want):
    w = World(tmp_path, monkeypatch)
    w.row("film", 1, _timed_movie(w, 1, minutes), "whole")
    w.runner.durations = {"film": minutes * 60_000}
    assert w.runner._head_frac(w.state.rows["film"])[0] == pytest.approx(want)


# ---------------------------------------------------------------- demote failures before the link


def _raising_demote(w, bad, step=None):
    """A demote that raises for the ids in bad; step: the row it leaves 'offloading' there (None: untouched)."""
    def demote(db, row, apply, **kw):
        if row["id"] not in bad:
            return w._demote(db, row, apply)
        w.calls.append(("demote", row["id"]))
        if step is not None:
            w.state.set_state(db, row["id"], "offloading", step=step)
        raise RuntimeError("odd file")
    w.runner.deps.demote = demote


def _whole_rows(w, n):
    for i in range(1, n + 1):
        w.row(f"r{i}", i, w.movie(i), "whole")


def test_a_pre_link_demote_failure_skips_only_that_row(w):
    _whole_rows(w, 3)
    _raising_demote(w, {"r1"})
    w.run()
    assert sorted(w.ops("demote")) == ["r1", "r2", "r3"]
    assert w.state.rows["r1"]["state"] == "whole" and w.state.rows["r2"]["state"] == "offloaded"
    assert not w.runner.night["failed"] and "r1" in w.runner.night["prelink"]
    assert "r1" in w.runner.night["tried"]  # not retried tonight


def test_a_post_link_demote_failure_still_stops_the_night(w):
    _whole_rows(w, 3)
    _raising_demote(w, {"r1"}, step=5)
    w.run()
    assert w.ops("demote") == ["r1"] and w.runner.night["failed"]


def test_three_pre_link_demote_failures_stop_the_night(w):
    _whole_rows(w, 5)
    _raising_demote(w, {"r1", "r2", "r3", "r4", "r5"})
    w.run()
    assert len(w.ops("demote")) == 3 and w.runner.night["failed"]


def test_a_rotation_reads_only_the_unread_end_of_the_old_event_file(tmp_path):
    ev = tmp_path / "events.jsonl"

    def line(id):
        return json.dumps({"ts": 1.0, "id": id, "ev": "bad_chunk", "offset": 0}) + "\n"
    ev.write_text(line("a"))
    sc = runner.BadChunkScanner(str(ev))
    assert [e["id"] for e in sc.scan()] == ["a"]
    with open(ev, "a") as fh:
        fh.write(line("b"))  # written after the last look, before the rotation
    os.rename(ev, f"{ev}.1")
    ev.write_text(line("c"))
    assert [e["id"] for e in sc.scan()] == ["b", "c"]  # "a" was handled: not a second time
    # a file put in its place that is not the one being read (or a first look): everything, as before
    os.rename(f"{ev}.1", f"{ev}.2")
    os.rename(ev, f"{ev}.1")
    (tmp_path / "other").write_text(line("x"))
    os.rename(f"{ev}.1", f"{ev}.3")
    os.rename(tmp_path / "other", f"{ev}.1")
    ev.write_text(line("d"))
    assert [e["id"] for e in sc.scan()] == ["c", "a", "b", "x", "d"]


def test_the_hourly_torrent_search_runs_beside_the_pass_and_never_twice(w, monkeypatch):
    import threading
    rn = runner
    gate, dbs, calls = threading.Event(), [], []
    monkeypatch.setattr(rn.torrent, "load_cfg", lambda: object())
    monkeypatch.setattr(rn.torrent, "janitor", lambda db, cfg: [])

    class Conn:
        closed = False

        def close(self):
            self.closed = True
    conn = Conn()
    monkeypatch.setattr(w.runner, "_open", lambda: conn)

    def scan(db, cfg):
        dbs.append(db)
        calls.append(1)
        gate.wait(10)
        return {}
    monkeypatch.setattr(rn.torrent, "scan", scan)
    r = w.runner
    r._torrent_janitor(None, 10_000.0)  # returns while the scan blocks
    for _ in range(500):
        if calls:
            break
        time.sleep(0.01)
    assert dbs == [conn]
    r._torrent_janitor(None, 20_000.0)  # an hour on, still running: no second one
    assert len(calls) == 1
    gate.set()
    r._torrent_scan_t.join(5)
    assert conn.closed
    r._torrent_janitor(None, 30_000.0)
    r._torrent_scan_t.join(5)
    assert len(calls) == 2


def test_the_hourly_torrent_run_also_checks_the_seeders(w, monkeypatch):
    rn, got = runner, []
    cfg = object()
    monkeypatch.setattr(rn.torrent, "load_cfg", lambda: cfg)
    monkeypatch.setattr(rn.torrent, "janitor", lambda db, cfg: [])
    monkeypatch.setattr(rn.torrent, "scan", lambda db, cfg: {})
    monkeypatch.setattr(rn.torrent, "check_seeders", lambda db, c: got.append((db, c)) or {})
    conn = type("C", (), {"close": lambda s: None})()
    monkeypatch.setattr(w.runner, "_open", lambda: conn)
    w.runner._torrent_janitor(None, 10_000.0)
    w.runner._torrent_scan_t.join(5)
    assert got == [(conn, cfg)]


def test_a_second_silence_of_the_seeder_check_alerts_again(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.state.evlog.append(("a", "torrent_seeders_unknown", {"days": 3, "rows": 5}))
    w.run()
    w.state.evlog.append(("a", "torrent_seeders_unknown", {"days": 3, "rows": 1}))
    w.run()
    got = [(a["kind"], a["id"]) for a in map(json.loads, open(w.cfg.alerts))]
    assert got == [("torrent_seeders_unknown", "a")] * 2


def test_a_failing_torrent_search_is_asked_again_and_the_janitor_still_runs(w, monkeypatch, caplog):
    rn = runner
    ran = []
    monkeypatch.setattr(rn.torrent, "load_cfg", lambda: object())
    monkeypatch.setattr(rn.torrent, "janitor", lambda db, cfg: ran.append(1) or [])
    monkeypatch.setattr(w.runner, "_open", lambda: type("C", (), {"close": lambda s: None})())

    def boom(db, cfg):
        raise RuntimeError("secret detail")
    monkeypatch.setattr(rn.torrent, "scan", boom)
    w.runner._torrent_janitor(None, 10_000.0)
    w.runner._torrent_scan_t.join(5)
    assert ran and "torrent scan: RuntimeError" in caplog.text and "secret detail" not in caplog.text


# ---- rows a test setup requests of the running service (no pause, no second runner)

DAYTIME = NIGHT + 10 * 3600  # outside 02:00-06:00


def _request(w, tmp_path, monkeypatch, ids, hold=("a",), name="r1", until=None, **extra):
    """A request file for ids; hold: the ids that have a test-hold entry and a hold copy of their size."""
    d = tmp_path / "req"
    d.mkdir(exist_ok=True)
    holds = {}
    for i in hold:
        hp = tmp_path / f"{i}.orig"
        with open(hp, "wb") as fh:
            fh.truncate(GB)
        holds[i] = {"hold_path": str(hp)}
    (tmp_path / "th.json").write_text(json.dumps({i: True for i in hold}))
    (tmp_path / "hh.json").write_text(json.dumps(holds))
    monkeypatch.setenv("TIERING_OFFLOAD_REQ_DIR", str(d))
    monkeypatch.setenv("TIERING_TEST_HOLD_FILE", str(tmp_path / "th.json"))
    monkeypatch.setenv("TIERING_TEST_HOLDCOPY_FILE", str(tmp_path / "hh.json"))
    (d / f"{name}.json").write_text(json.dumps({"rows": ids, "until": until or w.clock() + 3600, **extra}))
    return d


def _result(d, name="r1"):
    return json.loads((d / f"{name}.result.json").read_text())["rows"]


def test_request_offloads_a_row_outside_the_window(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=DAYTIME)
    _two_whole(w)
    d = _request(w, tmp_path, monkeypatch, ["a"])
    w.run()
    assert w.ops("demote") == ["a"], "b is nobody's request and it is daytime"
    assert _result(d)["a"]["state"] == "done"
    assert w.runner.night.get("tried", []) == [] and w.runner.night["bytes"] == 0, "the normal night record is untouched"


def _torrent_seen_at_qualify(w):
    seen = []
    real = w.runner.deps.qualify

    def qualify(row):
        seen.append(row["id"] in torrent.OFFLOAD_IDS)
        return real(row)
    w.runner.deps.qualify = qualify
    return seen


def test_a_request_with_torrent_true_lets_only_its_row_qualify_as_torrent_offload(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=DAYTIME)
    _two_whole(w)
    d = _request(w, tmp_path, monkeypatch, ["a"], torrent=True)
    seen = _torrent_seen_at_qualify(w)
    w.run()
    assert seen == [True] and _result(d)["a"]["state"] == "done"
    assert "a" not in torrent.OFFLOAD_IDS, "gone once the request is final"


def test_a_request_without_the_torrent_flag_leaves_the_set_alone(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=DAYTIME)
    _two_whole(w)
    _request(w, tmp_path, monkeypatch, ["a"])
    seen = _torrent_seen_at_qualify(w)
    w.run()
    assert seen == [False]


def test_a_later_plain_request_for_the_same_row_takes_the_torrent_flag_back(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=DAYTIME)
    _two_whole(w)
    _request(w, tmp_path, monkeypatch, ["a"], torrent=True)
    _request(w, tmp_path, monkeypatch, ["a"], name="r2")
    seen = _torrent_seen_at_qualify(w)
    w.run()
    assert seen == [False] and not torrent.OFFLOAD_IDS


@pytest.mark.parametrize("flag", [True, False])
def test_only_a_torrent_request_asks_again_about_a_row_without_an_exact_nzb(tmp_path, monkeypatch, flag):
    w = World(tmp_path, monkeypatch, clock_t=DAYTIME)
    _two_whole(w)
    w.state.kv["nzb_miss"] = {"a": DAYTIME - 3600}
    _request(w, tmp_path, monkeypatch, ["a"], torrent=flag)
    seen = _torrent_seen_at_qualify(w)
    w.run()
    assert seen == ([True] if flag else [])


def test_an_expired_or_refused_torrent_request_leaves_nothing_in_the_set(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=DAYTIME)
    _two_whole(w)
    _request(w, tmp_path, monkeypatch, ["a", "b"], hold=("a",), until=DAYTIME - 1, torrent=True)
    w.run()
    assert not torrent.OFFLOAD_IDS


def test_request_without_hold_copy_or_test_hold_is_refused(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=DAYTIME)
    _two_whole(w)
    d = _request(w, tmp_path, monkeypatch, ["a", "b", "zz"], hold=("a",))
    os.unlink(tmp_path / "a.orig")  # a's hold copy is gone
    w.run()
    res = _result(d)
    assert {i: v["state"] for i, v in res.items()} == {"a": "refused", "b": "refused", "zz": "refused"}
    assert w.ops("demote") == []


def test_request_read_again_after_a_restart_keeps_its_ended_rows(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=DAYTIME)
    _two_whole(w)
    d = _request(w, tmp_path, monkeypatch, ["a"])
    (d / "r1.result.json").write_text(json.dumps({"rows": {"a": {"state": "done", "why": "", "ts": 1.0}}}))
    w.run()
    assert w.ops("demote") == [], "its setup has put it back since"
    assert _result(d)["a"]["state"] == "done"


def test_a_requested_row_that_vanishes_does_not_stop_the_pass(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=DAYTIME)
    _two_whole(w)
    d = _request(w, tmp_path, monkeypatch, ["a"])
    w.runner.req_rows["r1"] = {"a": {"state": "queued", "why": "", "ts": 1.0}}
    w.runner.req_active["a"] = "r1"
    assert w.runner._requests(None, DAYTIME, []) == []
    assert _result(d)["a"]["state"] == "refused"


def test_an_old_request_that_ends_leaves_the_row_to_the_newer_one(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=DAYTIME)
    _request(w, tmp_path, monkeypatch, ["a"])
    w.runner._req_set("r1", "a", "queued")
    w.runner._req_set("r2", "a", "queued")
    w.runner._req_set("r1", "a", "expired")
    assert w.runner.req_active == {"a": "r2"}
    w.runner._req_set("r2", "a", "done")
    assert w.runner.req_active == {}


def test_the_nights_search_pause_does_not_hold_a_requested_row(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=NIGHT)
    _two_whole(w)
    d = _request(w, tmp_path, monkeypatch, ["a"])
    w.runner._tonight(NIGHT)["indexers_hold"] = w.clock() + 900
    w.run()
    assert _result(d)["a"]["state"] == "done"
    assert w.ops("demote") == ["a"], "the regular row still waits"


def test_request_withdrawn_before_it_is_taken_expires(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=DAYTIME)
    _two_whole(w)
    d = _request(w, tmp_path, monkeypatch, ["a"], until=DAYTIME - 1)
    w.run()
    assert _result(d)["a"]["state"] == "expired" and w.ops("demote") == []
    (d / "r1.json").unlink()
    w.run()
    assert not (d / "r1.result.json").exists(), "a withdrawn request's result is cleaned up"


def test_failed_request_row_does_not_stop_the_night_and_a_later_request_runs(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=NIGHT)
    _two_whole(w)
    w.qualify_ok = False
    d = _request(w, tmp_path, monkeypatch, ["a"], hold=("a", "b"))
    w.run()
    assert _result(d)["a"]["state"] == "failed" and w.runner.night["failed"] is False
    assert w.runner.req_night["tried"] == [], "the requests' night starts again once nothing is asked for"
    w.qualify_ok = True
    w.runner.nzb_miss.clear()  # the failed qualify's "no exact NZB" is remembered for days
    (d / "r2.json").write_text(json.dumps({"rows": ["b"], "until": NIGHT + 3600}))
    w.run()
    assert _result(d, "r2")["b"]["state"] == "done"


def test_pending_viewer_promote_delays_a_request(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=DAYTIME)
    _two_whole(w)
    d = _request(w, tmp_path, monkeypatch, ["a"])
    w.row("p", 3, w.movie(3), "offloaded")
    w.deck = [{"ratingKey": "3"}]  # a viewer wants p back
    w.run()
    assert w.ops("promote") == ["p"] and w.ops("demote") == [] and _result(d)["a"]["state"] == "queued"
    w.run()
    assert w.ops("demote") == ["a"] and _result(d)["a"]["state"] == "done"


def _wanted_request(tmp_path, monkeypatch, hold=("a",), requested=True, sessions=False):
    """Row a (rating key 1) is on a viewer's deck; hold: the ids with a test hold."""
    w = World(tmp_path, monkeypatch, clock_t=DAYTIME if requested else NIGHT + 3600)
    _two_whole(w)
    w.deck = [{"ratingKey": "1"}]
    if sessions:
        w.sessions = [{"ratingKey": "1"}]
    if requested:
        _request(w, tmp_path, monkeypatch, ["a"], hold=hold)
    else:
        (tmp_path / "th.json").write_text(json.dumps({i: True for i in hold}))
        monkeypatch.setenv("TIERING_TEST_HOLD_FILE", str(tmp_path / "th.json"))
    return w


def test_a_requested_test_held_row_is_offloaded_though_the_play_record_wants_it(tmp_path, monkeypatch):
    w = _wanted_request(tmp_path, monkeypatch)
    w.run()
    assert w.ops("demote") == ["a"]


def test_a_requested_row_without_a_test_hold_is_still_refused_when_wanted(tmp_path, monkeypatch):
    w = _wanted_request(tmp_path, monkeypatch, hold=())
    w.run()
    assert w.ops("demote") == []


def test_a_test_held_row_nobody_requested_is_still_refused_when_wanted(tmp_path, monkeypatch):
    w = _wanted_request(tmp_path, monkeypatch, requested=False)
    w.run()
    assert "a" not in w.ops("demote")


def test_a_requested_test_held_row_with_a_live_session_is_refused(tmp_path, monkeypatch):
    w = _wanted_request(tmp_path, monkeypatch, sessions=True)
    w.run()
    assert w.ops("demote") == []


def test_request_keeps_the_read_cap(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, clock_t=DAYTIME, max_bg_reads=3, qualify_full_read=True)
    w.runner.reads = _SpentReads()
    _two_whole(w)
    _request(w, tmp_path, monkeypatch, ["a"])
    w.run()
    assert w.ops("demote") == []


def test_a_play_from_before_this_version_does_not_fetch_an_offloaded_file_back(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.row("m1", 1, w.movie(1), "offloaded")
    w.plays = [{"ratingKey": "1", "viewedAt": NIGHT - 100 * 86400}]  # inside 182 days, outside the old 60
    w.run()
    assert w.ops("promote") == []  # the first pass sets the start; an old play keeps only what is whole
    w.plays = [{"ratingKey": "1", "viewedAt": NIGHT + 60}]
    w.run()
    assert w.ops("promote") == ["m1"]


def test_plex_scan_asks_for_the_whole_file_only(tmp_path, monkeypatch):
    """runner._plex_scan with real row shapes: item 1 is whole, item 2 has a second copy that is offloaded, a third file is unknown to Plex."""
    from types import SimpleNamespace as NS
    from offload import ops, state as st
    w = World(tmp_path, monkeypatch)
    db = st.open_db(str(tmp_path / "x.db"))
    now = time.time()
    row = lambda i, p, state: {"id": i, "lib_path": p, "size": 7, "state": state, "imported_ts": now - 86400}  # noqa: E731
    rows = [row("a", "/lib/a.mkv", "whole"), row("b", "/lib/b.mkv", "whole"), row("b2", "/lib/b2.mkv", "offloaded"), row("c", "/lib/c.mkv", "whole")]
    open_ = (True, False)
    w.runner.plexdone = NS(status={(n, 7): open_ for n in ("a.mkv", "b.mkv", "b2.mkv", "c.mkv")}, errors={}, backup_ts=0)
    asked = []
    monkeypatch.setattr(plex_watch, "detect", lambda rk, kinds: asked.append((rk, kinds)))
    monkeypatch.setattr(ops, "mover_running", lambda: "")
    path_rks = {"/lib/a.mkv": ["1"], "/lib/b.mkv": ["2"], "/lib/b2.mkv": ["2"]}
    items = {"1": {"section": "Movies", "files": ["/lib/a.mkv"]}, "2": {"section": "Movies", "files": ["/lib/b.mkv", "/lib/b2.mkv"]}}
    for _ in range(4):
        w.runner._plex_scan(db, rows, now, path_rks, items)
        now += 10000
    assert asked == [("1", ["credits"])]
