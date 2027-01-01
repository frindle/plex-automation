import json
import logging
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

import plex_digest
from tiering.offload import daystatus as ds, state as st

GB = 10**9
NOON = datetime(2026, 11, 20, 12).timestamp()  # the day reported
NOW = datetime(2026, 11, 21, 0, 4).timestamp()
DAY = 86400


class Radarr:
    def __init__(self, *back):
        self.back, self.asked, self.down = back, 0, False

    def get(self, path):
        assert path == "/api/v3/movie"
        self.asked += 1
        if self.down:
            raise OSError("http://secret")
        return [{"tmdbId": i, "hasFile": True} for i in self.back] + [{"tmdbId": 9, "hasFile": False}]


@pytest.fixture
def env(tmp_path):
    db = st.open_db(tmp_path / "tiering.db")
    sent, radarrs = [], [Radarr(1, 2, 77), Radarr(2, 3)]
    r = SimpleNamespace(
        cfg=SimpleNamespace(db=str(tmp_path / "tiering.db"), alerts=str(tmp_path / "alerts.jsonl")), stop=threading.Event(),
        deps=SimpleNamespace(arrs=lambda: SimpleNamespace(radarrs=radarrs)),
        _alert=lambda kind, id, **d: sent.append((kind, id, d["reason"])))

    def row(id, kind="movie", state="offloaded", event="offloaded", ts=NOON, lib=True, **kw):
        st.upsert(db, {"id": id, "kind": kind, "lib_path": f"/lib/{id}" if lib else None, "size": 100 * GB, "head_len": 10 * GB,
                       "tail_len": 10 * GB, "state": state, **kw})
        note(id, event, ts)

    def note(id, kind, ts=NOON):
        with db:
            db.execute("INSERT INTO events (id, ts, kind, detail) VALUES (?, ?, ?, '{}')", (id, ts, kind))

    def lists(**named):
        (tmp_path / "backfill").mkdir(exist_ok=True)
        for name, text in named.items():
            (tmp_path / "backfill" / f"{name}.json").write_text(text if isinstance(text, str) else json.dumps(text))

    return SimpleNamespace(r=r, db=db, sent=sent, radarrs=radarrs, row=row, note=note, lists=lists, tmp=tmp_path,
                           run=lambda now=NOW: ds.run_once(r, db, now))


MISSING = {"label": "Missing movies", "tmdb": [1, 2, 3, 4, 9], "done_before": 0}


def test_the_counts_of_a_day_reach_the_mail(env):
    env.row("a")
    env.row("b", punch_lo=10 * GB, punch_hi=80 * GB)
    env.row("c", kind="episode")
    env.note("c", "offloaded")  # twice in a day is one file
    env.row("old", ts=NOON - DAY)
    env.row("today", ts=NOW - 60)
    env.row("restored", state="whole")
    env.row("building", lib=False)
    env.row("born", event="born")
    env.row("s1", event="substituted")
    env.row("s2", event="substituted", ts=NOON - DAY)
    env.row("s3", event="substituted")
    env.note("s3", "substitute_undone")
    env.row("s4", event="substituted", kind="episode")
    st.kv_set(env.db, "swap_bytes", [[NOW - 60, 62 * GB], [NOW - 90, 300_000_000], [NOW - 2 * DAY, 5 * GB]])
    env.tmp.joinpath("alerts.jsonl").write_text("".join(json.dumps(x) + "\n" for x in (
        {"kind": "demote_failed", "id": "x", "ts": NOON}, {"kind": "demote_failed", "id": "x", "ts": NOON + 1},
        {"kind": "demote_failed", "id": "y", "ts": NOON - DAY}, {"kind": "bad_chunk", "id": "z", "ts": NOON})) + '{"demote_failed"')
    env.lists(missing=MISSING)
    env.run()
    (kind, id, reason), = env.sent
    # a b c old today s1-s4: nine files on disk before; b's own cut is 70 GB, the others 80
    assert (kind, id, reason) == ("digest_status", "2026-11-20", "movies=2 episodes=1 gb=230 failed=1 files=9 freed_gb=710 "
                                  "swaps=1 swaps_total=2 new_gb=62 Missing_movies=/3/5 back_files=0 back_gb=0")
    entry = {"category": "tiering-alert", "summary": f"{kind} id={id} ({reason[:200]})"}  # as arr-webhook writes it
    assert plex_digest.status_lines([entry], "2026-11-20") == [
        "Offloaded: 2 movies and 1 episodes, 230 GB yesterday, 1 failed (total 9 files, 710 GB freed)",
        "Missing movies: 3 of 5 are back", "Movie upgrades: 1 yesterday, 2 in all, 62 GB of new copies"]


def test_once_a_day_also_after_a_restart_and_only_yesterday_after_a_gap(env):
    env.lists(missing=MISSING)
    env.run()
    env.db = st.open_db(env.tmp / "tiering.db")
    ds.run_once(env.r, env.db, NOW + 3600)
    assert [s[1] for s in env.sent] == ["2026-11-20"] and env.radarrs[0].asked == 1
    env.radarrs[0].back = (1, 2, 4)
    env.run(NOW + 3 * DAY)
    assert [s[1] for s in env.sent] == ["2026-11-20", "2026-11-23"]
    assert env.sent[1][2].endswith(" Missing_movies=1/4/5 back_files=0 back_gb=0")


def test_a_radarr_that_is_down_is_one_log_line_and_a_later_try(env, caplog, monkeypatch):
    env.lists(missing=MISSING)
    env.radarrs[1].down = True
    monkeypatch.setattr(ds.time, "time", lambda: NOW)
    looks = iter([False, True, False, True])
    env.r.stop = SimpleNamespace(wait=lambda s: next(looks))
    with caplog.at_level(logging.WARNING):
        ds.forever(env.r)
    assert env.sent == [] and [x.getMessage() for x in caplog.records] == ["daily status not sent, tried again: OSError"]
    env.radarrs[1].down = False
    ds.forever(env.r)
    assert len(env.sent) == 1


def test_no_list_or_a_broken_one_leaves_its_line_out(env):
    env.run()
    env.lists(bad="{", noids={"label": "X", "tmdb": []}, title={"label": "Movie (2001)", "tmdb": [1]}, shape="[]")
    env.run(NOW + DAY)
    assert len(env.sent) == 2 and all(s[2].endswith("new_gb=0 back_files=0 back_gb=0") for s in env.sent) and env.radarrs[0].asked == 0


def test_the_service_starts_it():
    import inspect

    from tiering.offload import runner
    assert "daystatus.forever" in inspect.getsource(runner.Runner.run_forever)


def test_files_put_back_for_watching_are_counted_apart_from_new_copies(env):
    env.row("w1", state="whole", event="promoted", size=40 * GB)
    env.row("w2", state="whole", event="promoted", size=10 * GB)
    env.run()
    assert env.sent[-1][2].endswith("new_gb=0 back_files=2 back_gb=50")
    kind, id, reason = env.sent[-1]
    lines = plex_digest.status_lines([{"category": "tiering-alert", "summary": f"{kind} id={id} ({reason})"}], "2026-11-20")
    assert lines[-1].endswith("of new copies; 2 files (50 GB) put back for watching")  # the mail shows them, apart from new copies
