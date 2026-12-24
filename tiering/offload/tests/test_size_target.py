"""Soft size target of an offloaded 4K movie (50 GB; 30 GB for documentaries and comedies): it only
changes the ORDER of the candidates and of the stored backups, nothing is dropped for its size."""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pytest  # noqa: E402
from fakes_intake import FakeNewznab, make_nzb  # noqa: E402
from test_substitute import _forget_lazy_imports, world  # noqa: E402,F401

from tiering.offload import newznab as nz  # noqa: E402
from tiering.offload import qualify as q  # noqa: E402

GB = 1_000_000_000
IDS = frozenset(f"s{i}@t" for i in range(40))
UHD = {"kind": "movie", "is4k": 1, "release_name": "Movie.2020.2160p.WEB-DL.H264-GRP", "title": "Movie",
       "year": 2020, "size": 18 * GB}


@pytest.mark.parametrize("row,limit", [
    ({**UHD}, 50 * GB),  # genres unknown
    ({**UHD, "genres": json.dumps(["Drama"])}, 50 * GB),
    ({**UHD, "genres": ["Documentary", "Action"]}, 30 * GB),
    ({**UHD, "genres": json.dumps(["Comedy", "Drama"])}, 30 * GB),
    ({**UHD, "genres": json.dumps(["Comedy", "Fantasy"])}, 50 * GB),
    ({**UHD, "genres": json.dumps(["Comedy", "Thriller"])}, 50 * GB),
    ({**UHD, "genres": "not json"}, 50 * GB),
    ({**UHD, "kind": "episode"}, None),
    ({**UHD, "is4k": 0, "release_name": "Movie.2020.1080p.BluRay-GRP"}, None),
])
def test_size_limit(row, limit):
    assert q.size_limit(row) == limit


def pick(row, *releases):
    s = FakeNewznab({f"g{i}": {"title": t, "nzb": make_nzb([f"m{i}@t"]), "size": n}
                     for i, (t, n) in enumerate(releases)})
    try:
        return q.score_restore(row, nz.NewznabClient([nz.Indexer("one", s.url, "nzkey")]), IDS,
                               stop_at=1)["candidate"]["title"]
    finally:
        s.close()


def test_a_release_over_the_limit_comes_after_one_under_it():
    assert pick(UHD, ("Movie.2020.2160p.REMUX-AAA", 80 * GB),
                ("Movie.2020.2160p.WEB-DL.H264-ZZZ", 19 * GB)) == "Movie.2020.2160p.WEB-DL.H264-ZZZ"


def test_only_releases_over_the_limit_take_the_smallest():
    assert pick(UHD, ("Movie.2020.2160p.REMUX-AAA", 80 * GB),
                ("Movie.2020.2160p.REMUX-BBB", 60 * GB)) == "Movie.2020.2160p.REMUX-BBB"


def test_an_unknown_size_counts_as_under_the_limit():
    assert pick(UHD, ("Movie.2020.2160p.WEB-DL.H264-AAA", 0),
                ("Movie.2020.2160p.WEB-DL.H264-ZZZ", 19 * GB)) == "Movie.2020.2160p.WEB-DL.H264-AAA"


def test_the_comedy_limit_is_30_gb():
    row = {**UHD, "genres": json.dumps(["Comedy"])}
    assert pick(row, ("Movie.2020.2160p.WEB-DL.H264-AAA", 40 * GB),
                ("Movie.2020.2160p.WEB-DL.H264-ZZZ", 25 * GB)) == "Movie.2020.2160p.WEB-DL.H264-ZZZ"


def test_a_1080p_movie_and_an_episode_keep_the_order():
    big, small = ("Movie.2020.1080p.WEB-DL.H264-AAA", 80 * GB), ("Movie.2020.1080p.WEB-DL.H264-ZZZ", 4 * GB)
    row = {**UHD, "is4k": 0, "release_name": "Movie.2020.1080p.BluRay.H264-GRP"}
    assert pick(row, big, small) == big[0]
    assert pick({**row, "kind": "episode"}, big, small) == big[0]


# the stored backups of a row (the harness of test_substitute: planned = plan.nzb)
def over_world(tmp_path, monkeypatch, bytes_=80 * GB, idle=True, found=b"n1,n2"):
    w = world(tmp_path, monkeypatch, found=found)
    w.row = {**w.row, "is4k": 1}
    w.st.kv_set(w.db, "backups:aaaaaaaaaaaaaaaa", {"list": [
        {"nzb": "plan.nzb", "hash": None, "seen": None, "proven": None,
         "diff": {"bytes": bytes_, "title": "Movie.2160p.Stored.Remux"}}]})
    w.deps.plex_idle = (lambda: True) if idle else None
    return w


def test_a_stored_pick_over_the_limit_loses_to_a_search_result(tmp_path, monkeypatch):
    w = over_world(tmp_path, monkeypatch)
    res = w.sub.choose(w.db, w.row, w.deps)
    assert res["ok"] and res["source"] == "unplanned" and len(w.scored) == 1
    assert {"p1", "p2"} <= w.scored[0]  # the search does not find the stored one again


def test_a_stored_pick_over_the_limit_is_used_when_the_search_finds_nothing(tmp_path, monkeypatch):
    w = over_world(tmp_path, monkeypatch, found=None)
    res = w.sub.choose(w.db, w.row, w.deps)
    assert res["ok"] and res["source"] == "planned" and res["name"] == "Movie.2160p.Stored.Remux"


def test_a_stored_pick_under_the_limit_wins_without_a_search(tmp_path, monkeypatch):
    w = over_world(tmp_path, monkeypatch, bytes_=19 * GB)
    assert w.sub.choose(w.db, w.row, w.deps)["source"] == "planned" and w.scored == []


def test_a_waiting_viewer_keeps_the_stored_order(tmp_path, monkeypatch):
    w = over_world(tmp_path, monkeypatch, idle=False)  # no plex_idle: a live rebuild or a page-open swap
    assert w.sub.choose(w.db, w.row, w.deps)["source"] == "planned" and w.scored == []


def test_the_pick_event_names_the_new_release(tmp_path, monkeypatch):
    w = over_world(tmp_path, monkeypatch, bytes_=19 * GB)
    w.sub.substitute_release(w.db, w.row, w.deps)
    (ev,) = [e for e in w.st.events(w.db, "aaaaaaaaaaaaaaaa") if e["kind"] == "substitute_pick"]
    assert ev["detail"]["title"] == "Movie.2160p.Stored.Remux"


def test_the_pick_event_falls_back_to_the_nzbs_own_name(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, planned=b'<nzb><head><meta type="name">Movie.2160p.Own.Name</meta></head></nzb>')
    w.deps.ids_of = lambda raw: frozenset({"p1"}) if raw.startswith(b"<") else frozenset(raw.decode().split(","))
    w.sub.substitute_release(w.db, w.row, w.deps)
    (ev,) = [e for e in w.st.events(w.db, "aaaaaaaaaaaaaaaa") if e["kind"] == "substitute_pick"]
    assert ev["detail"]["title"] == "Movie.2160p.Own.Name"
