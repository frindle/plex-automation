import contextlib
import gzip
import hashlib
import io
import os
import threading
import time

import pytest

from fakes_intake import FakeNewznab, make_nzb
from tiering.offload import newznab as nz


def client(server, key="nzkey"):
    return nz.NewznabClient([nz.Indexer("one", server.url, key)])


def test_search_parses_items_and_params():
    s = FakeNewznab({"g1": {"title": "Movie.2020.2160p.UHD.BluRay-A", "nzb": make_nzb(["a@x"])},
                     "g2": {"title": "Movie.2020.720p.WEB-B", "nzb": make_nzb(["b@x"])}})
    try:
        rels = client(s).search(title="Movie", imdb_id="tt1234567")
    finally:
        s.close()
    assert {r.title: r.resolution for r in rels} == {
        "Movie.2020.2160p.UHD.BluRay-A": 2160, "Movie.2020.720p.WEB-B": 720}
    q = s.queries[0]
    assert q["t"] == "movie" and q["imdbid"] == "1234567"


def test_movie_with_imdb_id_searches_by_imdbid_alone():
    # 0442: q beside imdbid returned 0 where imdbid alone returned 53-85 releases.
    s = FakeNewznab({})
    try:
        client(s).search(title="Movie", imdb_id="tt1234567")
    finally:
        s.close()
    assert "q" not in s.queries[0] and s.queries[0]["imdbid"] == "1234567"


def test_movie_search_falls_back_to_title_when_imdbid_finds_nothing():
    rel = {"g1": {"title": "Movie.2020.1080p.WEB-A", "nzb": make_nzb(["a@x"])}}
    s = FakeNewznab(rel)
    s.match = lambda q: "imdbid" not in q  # the indexer does not know this id
    try:
        c = client(s)
        got = c.search(title="Movie", imdb_id="tt1234567")
        spent = c.searches
    finally:
        s.close()
    assert [r.title for r in got] == ["Movie.2020.1080p.WEB-A"]
    assert "imdbid" in s.queries[0] and "q" not in s.queries[0]
    assert s.queries[1]["q"] == "Movie" and "imdbid" not in s.queries[1] and "offset" not in s.queries[1]
    assert spent == 2


def test_no_fallback_when_imdbid_finds_releases_or_there_is_no_title():
    rel = {"g1": {"title": "Movie.A", "nzb": make_nzb(["a@x"])}}
    s = FakeNewznab(rel)
    try:
        client(s).search(title="Movie", imdb_id="tt1")
        assert len(s.queries) == 1
        s2 = FakeNewznab({})
        try:
            client(s2).search(imdb_id="tt1")
            assert len(s2.queries) == 1  # no title to fall back on
            client(s2).search(title="Show", tvdb_id=5, season=1, episode=1)
            assert len(s2.queries) == 3  # a tv search is retried once by title (see test_loose_candidates)
            client(s2).search(tvdb_id=5, season=1, episode=1)
            assert len(s2.queries) == 4  # but not without a title to ask by
        finally:
            s2.close()
    finally:
        s.close()


def test_search_budget_spent_on_a_later_page_keeps_the_pages_read():
    rel = {f"g{i}": {"title": f"Movie.{i}", "nzb": make_nzb([f"{i}@x"])} for i in range(5)}
    s = FakeNewznab(rel)
    try:
        c = nz.NewznabClient([nz.Indexer("one", s.url, "nzkey")], search_budget=2)
        got = c.search(title="Movie", imdb_id="tt1", limit=2)
        spent = c.searches
    finally:
        s.close()
    assert [r.title for r in got] == [f"Movie.{i}" for i in range(4)]
    assert spent == 2 and not getattr(got, "failed", 0)


def test_a_complete_answer_is_not_asked_again_for_some_hours():
    now = [1000.0]
    s = FakeNewznab({"g1": {"title": "Show.S01.1080p.WEB-A", "nzb": make_nzb(["a@x"])}})
    try:
        c = nz.NewznabClient([nz.Indexer("one", s.url, "nzkey")], clock=lambda: now[0], sleep=lambda _: None)
        first = c.search(tvdb_id=5, season=1)
        first.clear()  # a caller's own list: what is kept does not change with it
        assert [r.title for r in c.search(tvdb_id=5, season=1)] == ["Show.S01.1080p.WEB-A"]
        assert c.searches == len(s.queries) == 1
        c.search(tvdb_id=5, season=2)  # another question
        assert c.searches == 2
        now[0] += nz.SEARCH_KEEP_S
        c.search(tvdb_id=5, season=1)
        assert c.searches == 3
    finally:
        s.close()


def test_an_empty_answer_is_asked_again():
    s = FakeNewznab({})
    try:
        c = nz.NewznabClient([nz.Indexer("one", s.url, "nzkey")], sleep=lambda _: None)
        assert not c.search(tvdb_id=5, season=1)
        s.releases["g1"] = {"title": "Show.S01.1080p.WEB-A", "nzb": make_nzb(["a@x"])}
        assert len(c.search(tvdb_id=5, season=1)) == 1
    finally:
        s.close()


def test_an_answer_cut_short_is_asked_again():
    rel = {f"g{i}": {"title": f"Movie.{i}", "nzb": make_nzb([f"{i}@x"])} for i in range(5)}
    s = FakeNewznab(rel)
    try:
        c = nz.NewznabClient([nz.Indexer("one", s.url, "nzkey")], search_budget=2, sleep=lambda _: None)
        assert len(c.search(title="Movie", imdb_id="tt1", limit=2)) == 4  # the third page had no budget
        c.search_budget = 9
        assert len(c.search(title="Movie", imdb_id="tt1", limit=2)) == 5
    finally:
        s.close()


def test_search_budget_spent_on_the_first_page_still_raises():
    s = FakeNewznab({})
    try:
        c = nz.NewznabClient([nz.Indexer("one", s.url, "nzkey")], search_budget=0)
        with pytest.raises(nz.IndexersUnavailable):
            c.search(title="Movie", imdb_id="tt1")
    finally:
        s.close()


def test_search_reads_the_next_page_when_a_page_is_full():
    # 0442: the exact release sat at result 101-200 and the one-page search never saw it.
    rel = {f"g{i}": {"title": f"Movie.{i}", "nzb": make_nzb([f"{i}@x"])} for i in range(5)}
    s = FakeNewznab(rel)
    try:
        c = client(s)
        got = c.search(title="Movie", imdb_id="tt1", limit=2)
        spent = c.searches
    finally:
        s.close()
    assert [r.title for r in got] == [f"Movie.{i}" for i in range(5)]
    assert spent == 3 and [q.get("offset") for q in s.queries] == [None, "2", "4"]


def test_an_item_that_cannot_be_used_does_not_make_a_full_page_the_last():
    rel = {f"g{i}": {"title": f"Movie.{i}", "nzb": make_nzb([f"{i}@x"])} for i in range(5)}
    rel["g1"]["title"] = ""  # sent, counted by the indexer's paging, not usable
    s = FakeNewznab(rel)
    try:
        c = client(s)
        got = c.search(title="Movie", imdb_id="tt1", limit=2)
        spent = c.searches
    finally:
        s.close()
    assert [r.title for r in got] == ["Movie.0", "Movie.2", "Movie.3", "Movie.4"] and spent == 3


def test_a_complete_season_is_a_pack_of_the_season_it_names_only():
    assert nz.pack_matches("Zorblax.Chronicles.Complete.Series.720p", "Zorblax Chronicles", 5)
    assert nz.pack_matches("Zorblax.Chronicles.Complete.1080p", "Zorblax Chronicles", 5)
    assert nz.pack_matches("Zorblax.Chronicles.Complete.Season.5.1080p", "Zorblax Chronicles", 5)
    assert nz.pack_matches("Zorblax.Chronicles.Complete.S01-S06.1080p", "Zorblax Chronicles", 5)
    assert not nz.pack_matches("Zorblax.Chronicles.Complete.Season.2.1080p", "Zorblax Chronicles", 5)
    assert not nz.pack_matches("Zorblax.Chronicles.Complete.S02.1080p", "Zorblax Chronicles", 5)


@pytest.mark.usefixtures("no_kept_answers")
def test_the_spacing_sleeps_do_not_hold_the_client_lock():
    s = FakeNewznab({"a": {"title": "Movie.2020.1080p-A", "nzb": make_nzb(["a@t"])},
                     "b": {"title": "Movie.2020.1080p-B", "nzb": make_nzb(["b@t"])}})
    sleeps, free, t = [], [], [0.0]

    def other():
        if c._lock.acquire(timeout=0.5):
            c._lock.release()
            free.append(True)
        else:
            free.append(False)

    def sleep(x):
        th = threading.Thread(target=other)  # another thread can take the lock while this one waits
        th.start()
        th.join()
        sleeps.append(x)
        t[0] += x

    try:
        c = nz.NewznabClient([nz.Indexer("one", s.url, "nzkey")], grab_interval=5.0, min_interval=2.0,
                             sleep=sleep, clock=lambda: t[0])
        rels = c.search(title="Movie")
        c.search(title="Movie")
        c.fetch_ids(rels[0])
        c.fetch_ids(rels[1])
    finally:
        s.close()
    assert sleeps == [2.0, 2.0, 5.0] and free == [True] * 3  # the same spacing, none under the lock


def test_a_link_stored_twice_counts_its_bytes_once(monkeypatch):
    raw = make_nzb(["a@t"])
    c = nz.NewznabClient([])
    rel = nz.Release("Movie.A", "g", 1, "one", 1080, "http://x.invalid/get/g")
    calls = []

    def fetch(r):  # a second thread grabs and stores the same link while this one is fetching
        calls.append(r)
        if len(calls) == 1:
            c.fetch_nzb_ids(r)
        return raw
    monkeypatch.setattr(c, "fetch_nzb", fetch)
    c.fetch_nzb_ids(rel)
    assert len(calls) == 2 and len(c._cache) == 1 and c._cache_bytes == len(raw)


def test_tv_search_params():
    s = FakeNewznab({})
    try:
        client(s).search(title="Show", tvdb_id=99, season=2, episode=5)
    finally:
        s.close()
    q = s.queries[0]
    assert (q["t"], q["tvdbid"], q["season"], q["ep"]) == ("tvsearch", "99", "2", "5")


def test_tv_search_sends_tvdbid_not_q_or_imdbid():
    # 0192: the indexer returned no episodes when q and imdbid rode along with tvdbid.
    s = FakeNewznab({})
    try:
        client(s).search(title="Show", imdb_id="tt0001", tvdb_id=99, season=2, episode=5)
    finally:
        s.close()
    q = s.queries[0]
    assert q["t"] == "tvsearch" and q["tvdbid"] == "99" and (q["season"], q["ep"]) == ("2", "5")
    assert "q" not in q and "imdbid" not in q


def test_tv_search_without_tvdbid_uses_title():
    s = FakeNewznab({})
    try:
        client(s).search(title="Show", imdb_id="tt0001", season=2, episode=5)
    finally:
        s.close()
    q = s.queries[0]
    assert (q["t"], q["q"], q["season"], q["ep"]) == ("tvsearch", "Show", "2", "5")
    assert "imdbid" not in q and "tvdbid" not in q


def test_fetch_nzb_and_bad_body():
    nzb = make_nzb(["a@x"])
    s = FakeNewznab({"g1": {"title": "Movie.2020.1080p-A", "nzb": gzip.compress(nzb)},
                     "g2": {"title": "Movie.2020.1080p-B", "nzb": b"<html>nope</html>"}})
    try:
        c = client(s)
        by = {r.title: r for r in c.search(title="Movie")}
        assert c.fetch_nzb(by["Movie.2020.1080p-A"]) == nzb
        with pytest.raises(nz.NewznabError):
            c.fetch_nzb(by["Movie.2020.1080p-B"])
    finally:
        s.close()


def test_requests_send_own_user_agent_not_pythons():
    # an indexer behind Cloudflare 403s urllib's default "Python-urllib/3.x" on every call
    s = FakeNewznab({"g1": {"title": "Movie.2020.1080p-A", "nzb": make_nzb(["a@x"])}})
    try:
        c = client(s)
        (rel,) = c.search(title="Movie")
        c.fetch_nzb(rel)
    finally:
        s.close()
    assert len(s.agents) == 2 and set(s.agents) == {nz.USER_AGENT}
    assert "python" not in nz.USER_AGENT.lower()


def test_bad_key_and_down_indexer_are_errors_without_leaking():
    s = FakeNewznab({"g1": {"title": "t", "nzb": b"x"}})
    try:
        with pytest.raises(nz.NewznabError) as e:
            client(s, key="secretkey").search(title="t")
        assert "secretkey" not in str(e.value) and "127.0.0.1" not in str(e.value)
        s.fail = True
        with pytest.raises(nz.NewznabError):
            client(s).search(title="t")
    finally:
        s.close()


def test_one_failing_indexer_is_skipped():
    good = FakeNewznab({"g1": {"title": "Movie.2020.1080p-A", "nzb": b"x"}})
    bad = FakeNewznab({})
    bad.fail = True
    try:
        c = nz.NewznabClient([nz.Indexer("bad", bad.url, "nzkey"), nz.Indexer("good", good.url, "nzkey")])
        assert len(c.search(title="Movie")) == 1
    finally:
        good.close()
        bad.close()


def _two(first, second):
    return nz.NewznabClient([nz.Indexer("one", first.url, "nzkey"), nz.Indexer("two", second.url, "nzkey")])


def test_primary_answers_backup_is_never_asked():
    a = FakeNewznab({"g1": {"title": "Movie.2020.1080p-A", "nzb": b"x"}})
    b = FakeNewznab({"g2": {"title": "Movie.2020.1080p-B", "nzb": b"x"}})
    try:
        res = _two(a, b).search(title="Movie")
    finally:
        a.close()
        b.close()
    assert [r.title for r in res] == ["Movie.2020.1080p-A"] and not b.queries
    assert not res.partial and res.failed == 0


def test_primary_fails_backup_is_asked_and_result_is_partial():
    a, b = FakeNewznab({}), FakeNewznab({"g2": {"title": "Movie.2020.1080p-B", "nzb": b"x"}})
    a.fail = True
    try:
        res = _two(a, b).search(title="Movie")
    finally:
        a.close()
        b.close()
    assert [r.title for r in res] == ["Movie.2020.1080p-B"] and res.partial and res.failed == 1


def test_primary_without_what_enough_wants_falls_through_to_backup():
    a = FakeNewznab({"g1": {"title": "Movie.2020.720p-A", "nzb": b"x"}})
    b = FakeNewznab({"g2": {"title": "Movie.2020.2160p-B", "nzb": b"x"}})
    try:
        res = _two(a, b).search(title="Movie", enough=lambda r: any(x.resolution == 2160 for x in r))
    finally:
        a.close()
        b.close()
    assert sorted(r.title for r in res) == ["Movie.2020.2160p-B", "Movie.2020.720p-A"]
    assert not res.partial and b.queries


def test_primary_empty_asks_backup():
    a, b = FakeNewznab({}), FakeNewznab({"g2": {"title": "Movie.2020.1080p-B", "nzb": b"x"}})
    try:
        res = _two(a, b).search(title="Movie")
    finally:
        a.close()
        b.close()
    assert len(res) == 1 and b.queries


def test_every_asked_indexer_failing_still_raises():
    a, b = FakeNewznab({}), FakeNewznab({})
    a.fail = b.fail = True
    try:
        with pytest.raises(nz.NewznabError):
            _two(a, b).search(title="Movie")
    finally:
        a.close()
        b.close()


def test_no_indexers_is_an_error_not_an_empty_list():
    with pytest.raises(nz.NewznabError):
        nz.NewznabClient([]).search(title="x")


def test_non_http_link_refused():
    c = nz.NewznabClient([nz.Indexer("one", "http://127.0.0.1:1", "k")])
    with pytest.raises(nz.NewznabError):
        c.fetch_nzb(nz.Release("t", "g", 1, "one", 1080, "file:///etc/passwd"))


def test_load_indexers_from_env(monkeypatch):
    monkeypatch.setenv("NEWZNAB_INDEXERS", '[{"name":"a","url":"http://h","apikey":"k"}]')
    (ix,) = nz.load_indexers()
    assert ix.name == "a" and "k" not in repr(ix) and "http://h" not in repr(ix)
    monkeypatch.setenv("NEWZNAB_INDEXERS", "not json")
    with pytest.raises(nz.NewznabError):
        nz.load_indexers()


def test_load_indexers_reads_each_indexers_own_daily_caps():
    (a, b) = nz.load_indexers('[{"name":"a","url":"http://h","apikey":"k"},'
                              '{"name":"b","url":"http://i","apikey":"k2","searches_per_day":40,'
                              '"grabs_per_day":"5"}]')
    assert (a.search_budget, a.grab_budget) == (None, None)
    assert (b.search_budget, b.grab_budget) == (40, 5)
    assert "k2" not in repr(b) and "http://i" not in repr(b)


@pytest.mark.parametrize("extra", ['"searches_per_day":-1', '"grabs_per_day":"lots"',
                                   '"searches_per_day":true', '"grabs_per_day":[3]'])
def test_load_indexers_refuses_a_bad_cap_without_showing_the_key(extra):
    with pytest.raises(nz.NewznabError) as ei:
        nz.load_indexers('[{"name":"a","url":"http://h","apikey":"sekrit",' + extra + '}]')
    x = ei.value
    while x is not None:
        assert "sekrit" not in str(x)
        x = x.__cause__ or x.__context__


def test_load_indexers_refuses_two_indexers_of_one_name():
    # budgets, drops and struck releases are kept by name: two of one name would share them
    with pytest.raises(nz.NewznabError):
        nz.load_indexers('[{"name":"a","url":"http://h","apikey":"k"},'
                         '{"name":"a","url":"http://i","apikey":"k2"}]')


@pytest.mark.usefixtures("no_kept_answers")
def test_an_indexers_own_search_cap_skips_only_that_indexer():
    rel = {"g1": {"title": "Movie.2020.1080p-A", "nzb": make_nzb(["a@x"])}}
    s1, s2 = FakeNewznab(rel), FakeNewznab(rel)
    try:
        c = nz.NewznabClient([nz.Indexer("one", s1.url, "nzkey"),
                              nz.Indexer("two", s2.url, "nzkey", search_budget=1)], search_budget=5)
        first = c.search(title="Movie", imdb_id="tt1", enough=lambda r: False)
        second = c.search(title="Movie", imdb_id="tt1", enough=lambda r: False)
    finally:
        s1.close()
        s2.close()
    assert not first.partial and len(s2.queries) == 1
    assert second.partial and second.failed == 1 and len(s1.queries) == 2
    assert [r.indexer for r in second] == ["one"]


@pytest.mark.usefixtures("no_kept_answers")
def test_a_skipped_indexer_is_logged_once_by_its_place_not_its_name(caplog):
    rel = {"g1": {"title": "Movie.2020.1080p-A", "nzb": make_nzb(["a@x"])}}
    s1, s2 = FakeNewznab(rel), FakeNewznab(rel)
    try:
        c = nz.NewznabClient([nz.Indexer("one", s1.url, "nzkey"),
                              nz.Indexer("hidden-name", s2.url, "nzkey", search_budget=1)], search_budget=5)
        with caplog.at_level("WARNING", logger=nz.log.name):
            for _ in range(3):
                c.search(title="Movie", imdb_id="tt1", enough=lambda r: False)
    finally:
        s1.close()
        s2.close()
    said = [r.getMessage() for r in caplog.records if r.name == nz.log.name]
    assert len(said) == 1 and "indexer 2 of 2 skipped: SearchBudgetSpent" in said[0]
    assert "hidden-name" not in caplog.text and s2.url not in caplog.text and "nzkey" not in caplog.text


def test_an_indexers_own_grab_cap_replaces_the_default():
    rel = {f"g{i}": {"title": f"Movie.2020.1080p-{i}", "nzb": make_nzb([f"{i}@x"])} for i in range(3)}
    s = FakeNewznab(rel)
    try:
        c = nz.NewznabClient([nz.Indexer("one", s.url, "nzkey", grab_budget=1)], grab_budget=10,
                             grab_interval=0)
        rels = sorted(c.search(title="Movie", imdb_id="tt1"), key=lambda r: r.title)
        c.fetch_nzb(rels[0])
        with pytest.raises(nz.GrabBudgetSpent):
            c.fetch_nzb(rels[1])
        c2 = nz.NewznabClient([nz.Indexer("one", s.url, "nzkey", grab_budget=0)], grab_budget=10)
        with pytest.raises(nz.GrabBudgetSpent):  # 0 is a cap of its own, not "use the default"
            c2.fetch_nzb(rels[2])
    finally:
        s.close()


@pytest.mark.parametrize("title,res", [
    ("Movie.2020.2160p.WEB-DL", 2160), ("Movie 2020 4K UHD", 2160), ("Movie.2020.1080p.BluRay", 1080),
    ("Show.S01E02.720p.HDTV", 720), ("Movie.2020.DVDRip", 0), ("Movie.1080i.x", 1080),
    ("Movie.2019.UHD.BluRay.1080p.HDR", 1080), ("Movie.2019.1080p.UHD.BluRay.HDR", 1080), ("Movie.2019.UHD.BluRay.x265", 2160),
    ("Movie.2019.UHD.BluRay.1080p10bit.HDR", 1080), ("Movie.2019.2160p10bit.UHD", 2160), ("Movie.4K.Remastered.1080p", 1080),
    ("Movie.2020.x264-GRP", 0)])
def test_parse_resolution(title, res):
    assert nz.parse_resolution(title) == res


def test_title_matches():
    m = nz.title_matches
    assert m("The.Thing.1982.1080p.BluRay", "The Thing", 1982)
    assert not m("The.Thing.2011.1080p.BluRay", "The Thing", 1982)
    assert not m("The.Thing.From.Another.World.1951.1080p", "The Thing", 1951)
    assert m("Show.2019.S01E01.1080p", "Show", None, 1, 1)
    assert not m("Show.Name.S01E01.1080p", "Show", None, 1, 1)
    assert not m("Other.Movie.2020.1080p", "Movie", 2020)
    assert m("Show.S02E05.1080p.WEB", "Show", None, 2, 5)
    assert not m("Show.S02E06.1080p.WEB", "Show", None, 2, 5)
    assert not m("Show.S02E055.1080p.WEB", "Show", None, 2, 5)
    assert m("Greys.Anatomy.S03E04.1080p", "Grey's Anatomy", None, 3, 4)
    assert m("Bobs.Burgers.S01E01.720p", "Bob’s Burgers", None, 1, 1)
    assert m("Law.and.Order.S01E02.1080p", "Law & Order", None, 1, 2)
    assert not m("Greys.S03E04.1080p", "Grey's Anatomy", None, 3, 4)


def test_archive_nzb_gzip_sha_in_name_and_idempotent(tmp_path):
    raw = make_nzb(["a@x", "b@x"])
    p = nz.archive_nzb(raw, str(tmp_path / "arch"), "Movie 2020/odd:name")
    assert p.endswith(f".{hashlib.sha256(raw).hexdigest()}.nzb.gz")
    assert "/odd" not in p.split("arch/")[1]
    assert gzip.decompress(open(p, "rb").read()) == raw
    assert nz.read_archived(p) == raw
    assert nz.archive_nzb(raw, str(tmp_path / "arch"), "Movie 2020/odd:name") == p
    assert nz.nzb_segment_ids(raw) == frozenset({"a@x", "b@x"})


# what an indexer says a listing is, and what only the title fallback found (PR 175 review)

def test_listing_attributes_are_kept_when_the_indexer_sends_them():
    s = FakeNewznab({
        "a": {"title": "Show.S02E05.1080p.WEB-A", "nzb": make_nzb(["a@x"]),
              "attrs": {"tvdbid": "99", "season": "S02", "episode": "E05"}},
        "b": {"title": "Show.S02E05.1080p.WEB-B", "nzb": make_nzb(["b@x"]),
              "attrs": {"tvdbid": "0", "season": "2", "episode": "05/12"}},
        "c": {"title": "Show.S02E05.1080p.WEB-C", "nzb": make_nzb(["c@x"])}})
    try:
        got = {r.guid: (r.tvdbid, r.season, r.episode, r.fallback)
               for r in client(s).search(title="Show", tvdb_id=99, season=2, episode=5)}
    finally:
        s.close()
    # "0" and a daily show's "05/12" say nothing; a listing without attributes says nothing
    assert got == {"a": (99, 2, 5, False), "b": (None, 2, None, False),
                   "c": (None, None, None, False)}


def test_episode_title_fallback_finds_are_marked():
    s = FakeNewznab({"a": {"title": "Show.S02E05.1080p.WEB-A", "nzb": make_nzb(["a@x"])}})
    s.match = lambda q: "tvdbid" not in q  # the indexer does not know the tvdbid
    try:
        got = client(s).search(title="Show", tvdb_id=99, season=2, episode=5)
        s.match = None
        direct = client(s).search(title="Show", tvdb_id=99, season=2, episode=5)
    finally:
        s.close()
    assert [(r.guid, r.fallback) for r in got] == [("a", True)]
    assert [(r.guid, r.fallback) for r in direct] == [("a", False)]
    assert got == direct  # the mark is not part of the listing's identity


def test_movie_imdbid_title_fallback_is_not_marked():
    s = FakeNewznab({"a": {"title": "Movie.2020.1080p.WEB-A", "nzb": make_nzb(["a@x"])}})
    s.match = lambda q: "imdbid" not in q
    try:
        got = client(s).search(title="Movie", imdb_id="tt1234567")
    finally:
        s.close()
    assert [r.fallback for r in got] == [False]


def test_a_longer_strike_is_kept_in_the_state_file_and_not_cut_short(tmp_path):
    wall = [1_700_000_000.0]
    state = str(tmp_path / "nz.json")

    def mk():
        return nz.NewznabClient([nz.Indexer("one", "http://127.0.0.1:9", "nzkey")],
                                state_path=state, wall=lambda: wall[0])

    long_ttl = 30 * 86400.0
    rel = nz.Release("Movie.2020.1080p.WEB-A", "g1", 0, "one", 1080, "l")
    short = nz.Release("Movie.2020.1080p.WEB-B", "g2", 0, "one", 1080, "l")
    c = mk()
    c.strike(rel, ttl=long_ttl)
    c.strike(short)
    wall[0] += 3600
    c.strike(rel)  # a plain strike of a live longer mark keeps the longer lifetime
    wall[0] += nz.BAD_TTL_S + 86400
    c2 = mk()  # a new process reads the state file
    assert c2.is_bad(rel) and not c2.is_bad(short)
    wall[0] += long_ttl
    assert not mk().is_bad(rel)


def _nzb_of(names, head=None):
    meta = f'<head><meta type="name">{head}</meta></head>' if head else ""
    files = "".join(f'<file subject="&quot;{n}&quot; yEnc (1/9)"><segments><segment number="1">a@b</segment>'
                    f'</segments></file>' for n in names)
    return f'<?xml version="1.0"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">{meta}{files}</nzb>'.encode()


@pytest.mark.parametrize("names,head,res", [
    (["Show.S01E02.2160p.WEB.mkv", "Show.S01E02.2160p.WEB.par2"], None, 2160),
    (["Show.S01E02.1080p.WEB.mkv"], "Show.S01E02.1080p.WEB", 1080),
    (["a8f3c9d0e1.mkv", "a8f3c9d0e1.vol01+02.par2"], None, 0),  # obfuscated: says nothing
    (["a8f3c9d0e1.mkv"], "Show.S01E02.720p.WEB", 720),  # the head names it
    (["Show.S01E02.1080p.mkv"], "Show.S01E02.2160p", 0),  # they disagree: nothing
    (["Show.S01E02.1080p.mkv", "Show.S01E02.720p.sample.mkv"], None, 1080),  # a sample says nothing
])
def test_nzb_named_resolution(names, head, res):
    assert nz.nzb_named_resolution(_nzb_of(names, head)) == res


def test_nzb_named_resolution_of_no_nzb_is_zero():
    assert nz.nzb_named_resolution(b"not xml") == 0


def test_accented_titles_match_plain_release_names():
    """Release names are ASCII: "The Protégé" is "The.Protege", "Pokémon" is "Pokemon" (12-19: the
    library scan found nothing for "The Protégé (2021)" while its releases were listed)."""
    assert nz.title_matches("The.Protege.2021.1080p.BluRay.x264-GRP", "The Protégé", 2021)
    assert nz.title_matches("Pokemon.Detective.Pikachu.2019.2160p.WEB-DL", "Pokémon Detective Pikachu", 2019)
    assert nz.title_matches("Amelie.2001.1080p.BluRay", "Amélie", 2001)
    assert nz.title_matches("Les.Miserables.2012.1080p", "Les Misérables", 2012)
    assert nz.title_matches("Shogun.2024.S01E01.2160p.WEB", "Shōgun (2024)", None, 1, 1)
    assert nz.title_matches("Aeon.Flux.2005.1080p", "Æon Flux", 2005)
    assert not nz.title_matches("The.Protege.Returns.2021.1080p", "The Protégé", 2021)


def test_a_listing_keeps_its_imdb_attribute():
    ix = nz.Indexer("x", "http://x", "k")
    raw = ('<?xml version="1.0"?><rss xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/"><channel>'
           '<item><title>Terrifier.2016.2160p.UHD.BluRay.REMUX-GRP</title><guid>g1</guid>'
           '<newznab:attr name="size" value="5"/><newznab:attr name="imdb" value="4281724"/></item>'
           '<item><title>Terrifier.2016.1080p</title><guid>g2</guid><newznab:attr name="imdb" value="tt0004281"/></item>'
           '<item><title>Other.2016.1080p</title><guid>g3</guid><newznab:attr name="imdb" value="0000000"/></item>'
           '</channel></rss>').encode()
    rels = nz.NewznabClient([ix])._parse(ix, raw)
    assert [r.imdb for r in rels] == [4281724, 4281, None]


def test_a_year_off_by_up_to_the_slack_matches_only_with_it():
    assert not nz.title_matches("Terrifier.2016.2160p.UHD.BluRay.REMUX-GRP", "Terrifier", 2018)
    assert nz.title_matches("Terrifier.2016.2160p.UHD.BluRay.REMUX-GRP", "Terrifier", 2018, year_slack=2)
    assert not nz.title_matches("Terrifier.2015.2160p.UHD.BluRay.REMUX-GRP", "Terrifier", 2018, year_slack=2)
    assert not nz.title_matches("Terrifier.2.2016.2160p", "Terrifier", 2018, year_slack=2)
    assert not nz.title_matches("Terrifier.2160p.UHD.BluRay", "Terrifier", 2018, year_slack=2)


def _kept(tmp_path, s, **kw):
    return nz.NewznabClient([nz.Indexer("ix", s.url, "nzkey")], grab_interval=0, min_interval=0,
                            grab_budget=50, state_path=str(tmp_path / "newznab_state.json"), **kw)


def _rel(s, guid="g1"):
    return nz.Release("T", guid, 1, "ix", 1080, f"{s.url}/get/{guid}?apikey=nzkey")


def test_an_nzb_is_downloaded_once_even_after_a_restart(tmp_path):
    raw = make_nzb(["a@x"])
    with contextlib.closing(FakeNewznab({"g1": {"title": "T", "nzb": raw}})) as s:
        first = _kept(tmp_path, s)
        assert first.fetch_nzb(_rel(s)) == first.fetch_nzb(_rel(s)) == raw
        again = _kept(tmp_path, s)
        assert again.fetch_nzb(_rel(s)) == again.fetch_nzb_ids(_rel(s))[1] == raw
        assert len(s.gets) == 1 and (first.grabs, again.grabs) == (1, 0)
    files = [p.name for p in (tmp_path / "nzb-cache").iterdir()]
    assert not any("nzkey" in f or "g1" in f for f in files)


def test_threads_that_want_the_same_nzb_download_it_once(tmp_path):
    with contextlib.closing(FakeNewznab({"g1": {"title": "T", "nzb": make_nzb(["a@x"])}})) as s:
        cs = [_kept(tmp_path, s) for _ in range(4)]
        ts = [threading.Thread(target=c.fetch_nzb, args=(_rel(s),)) for c in cs]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert len(s.gets) == 1


def test_a_swap_reuses_the_nzb_the_service_downloaded(tmp_path, monkeypatch):
    from tiering.offload import born_batch
    raw = make_nzb(["a@x"])
    monkeypatch.setenv("TIERING_DB", str(tmp_path / "tiering.db"))
    monkeypatch.delenv("TIERING_NEWZNAB_STATE", raising=False)
    with contextlib.closing(FakeNewznab({"g1": {"title": "T", "nzb": raw}})) as s:
        _kept(tmp_path, s).fetch_nzb(_rel(s))
        assert born_batch._fetch(_rel(s).link + "&other=1", "g1") == raw
        assert len(s.gets) == 1


@pytest.mark.parametrize("bad", [b"", b"no gzip"])
def test_a_broken_kept_file_is_never_downloaded_again(tmp_path, bad):
    raw = make_nzb(["a@x"])
    with contextlib.closing(FakeNewznab({"g1": {"title": "T", "nzb": raw}})) as s:
        c = _kept(tmp_path, s)
        c.fetch_nzb(_rel(s))
        [f] = (tmp_path / "nzb-cache").glob("*.gz")
        f.write_bytes(bad)
        for _ in range(2):  # on the list and not in the store: the release is unusable, the site is not asked
            with pytest.raises(nz.BadRelease):
                c.fetch_nzb(_rel(s))
        assert len(s.gets) == 1


def test_a_kept_nzb_is_read_without_the_lock_or_the_right_to_touch_it(tmp_path, monkeypatch):
    store = nz.NzbStore(str(tmp_path / "s.json"))
    raw = make_nzb(["a@x"])
    store.fetch("http://h/1", "g", lambda: raw)

    def no(*a, **k):
        raise PermissionError
    monkeypatch.setattr(nz.os, "utime", no)
    monkeypatch.setattr(store, "_alone", no)
    assert store.fetch("http://h/1", "g", no) == raw


def test_a_url_guid_is_one_nzb_through_any_proxy(tmp_path):
    store = nz.NzbStore(str(tmp_path / "s.json"))
    raw = make_nzb(["a@x"])
    store.fetch("http://site/1", "https://site/details/7", lambda: raw)
    assert store.fetch("http://proxy/9", "https://site/details/7", lambda: b"") == raw


def test_a_complete_answer_without_the_end_tag_is_one_download_and_final(tmp_path):
    store = nz.NzbStore(str(tmp_path / "s.json"))
    raw = make_nzb(["a@x"])
    assert store.fetch("http://h/1", "g", lambda: raw[:-6]) == raw[:-6]  # not kept
    with pytest.raises(nz.BadRelease):  # the site counted it: never again
        store.fetch("http://h/1", "g", lambda: raw)


def test_guids_of_two_sites_are_kept_apart(tmp_path):
    store = nz.NzbStore(str(tmp_path / "s.json"))
    a, b = make_nzb(["a@x"]), make_nzb(["b@x"])
    assert store.fetch("http://one/1", "7", lambda: a) == a
    assert store.fetch("http://two/1", "7", lambda: b) == b


def test_the_store_drops_what_is_old_or_too_much(tmp_path, monkeypatch):
    store = nz.NzbStore(str(tmp_path / "s.json"))
    raw = make_nzb(["a@x"])
    kept = lambda: {p.name for p in (tmp_path / "nzb-cache").glob("*.gz")}  # noqa: E731
    store.fetch("http://h/old", None, lambda: raw)
    [old] = (tmp_path / "nzb-cache").glob("*.gz")
    os.utime(old, (0, 0))
    store.fetch("http://h/new", None, lambda: raw)
    assert len(kept()) == 2 and old.name in kept()  # an NZB is never purged by age: its list line would make it unusable
    monkeypatch.setattr(nz, "NZB_STORE_MAX", old.stat().st_size * 2)
    store.fetch("http://h/third", None, lambda: raw)
    assert len(kept()) == 2 and old.name not in kept()  # over the size: the longest unused goes


def test_without_a_place_to_keep_it_the_nzb_still_comes(tmp_path):
    (tmp_path / "nzb-cache").write_text("in the way")
    raw = make_nzb(["a@x"])
    assert nz.NzbStore(str(tmp_path / "s.json")).fetch("http://h/1", "g", lambda: raw) == raw


# ---- search answers saved on disk

def _site():
    return FakeNewznab({"g1": {"title": "Movie.2020.1080p-A", "nzb": make_nzb(["a@x"])}})


def _ask(c, **kw):
    return c.search(title="Movie", imdb_id="tt1234567", **kw)


def _saved_files(tmp_path):
    return list(tmp_path.glob("nzb-cache/*" + nz._SEARCH_END))


def test_a_saved_search_answer_is_used_for_days_without_asking(tmp_path):
    now = [1_700_000_000.0]
    with contextlib.closing(_site()) as s:
        first = _ask(_kept(tmp_path, s, wall=lambda: now[0]))
        now[0] += 5 * 86400
        later = _kept(tmp_path, s, wall=lambda: now[0])
        got = _ask(later)
        assert list(got) == list(first) and got.saved and not first.saved
        assert len(s.queries) == 1 and later.searches == 0
        assert later.fetch_nzb(got[0]) == make_nzb(["a@x"])  # the key is back in the link
        (kept,) = _saved_files(tmp_path)
        assert b"nzkey" not in gzip.decompress(kept.read_bytes())
        assert not _ask(later, fresh=True).saved and len(s.queries) == 2


def test_a_saved_answer_that_does_not_settle_it_or_is_too_old_is_asked_again(tmp_path):
    now = [1_700_000_000.0]
    with contextlib.closing(_site()) as s:
        _ask(_kept(tmp_path, s, wall=lambda: now[0]))
        now[0] += nz.SEARCH_KEEP_S
        got = _ask(_kept(tmp_path, s, wall=lambda: now[0]), enough=lambda rels: len(rels) > 1)
        assert len(s.queries) == 2 and len(got) == 1 and not got.saved
        now[0] += nz.SEARCH_SAVED_S
        _ask(_kept(tmp_path, s, wall=lambda: now[0]))
        assert len(s.queries) == 3


def test_an_answer_with_a_link_that_lacks_our_key_is_not_saved(tmp_path):
    with contextlib.closing(_site()) as s:
        s.extra_items = ('<item><title>Movie.2020.1080p-B</title><guid>g2</guid>'
                         '<enclosure url="http://127.0.0.1:1/get/g2?token=other" length="5"/></item>')
        assert len(_ask(_kept(tmp_path, s))) == 2
        assert not _saved_files(tmp_path)


def test_a_broken_saved_answer_is_asked_again(tmp_path):
    with contextlib.closing(_site()) as s:
        _ask(_kept(tmp_path, s))
        (kept,) = _saved_files(tmp_path)
        kept.write_bytes(gzip.compress(b"not json"))
        assert len(_ask(_kept(tmp_path, s))) == 1 and len(s.queries) == 2


def test_a_saved_answer_goes_after_days_an_nzb_stays(tmp_path):
    with contextlib.closing(_site()) as s:
        c = _kept(tmp_path, s)
        c.fetch_nzb(_ask(c)[0])
        old = time.time() - nz.SEARCH_SAVED_S - 60
        files = [f for f in (tmp_path / "nzb-cache").iterdir() if not f.name.startswith("lock-")]
        assert len(files) == 2
        for f in files:
            os.utime(f, (old, old))
        c._store._trim()
        assert [f for f in files if f.exists()] == [f for f in files if not f.name.endswith(nz._SEARCH_END)]


# ---- one season search for the waiting episodes of a season

def _season_site(titles, attrs=None):
    return FakeNewznab({f"g{i}": {"title": t, "nzb": make_nzb([f"{i}@x"]),
                                  **({"attrs": attrs[i]} if attrs and attrs.get(i) else {})}
                        for i, t in enumerate(titles)})


def _ep(c, n, **kw):
    return c.search(title="Show", tvdb_id=5, season=1, episode=n, by_season=5, **kw)


def test_one_season_search_answers_every_episode_by_attributes_and_by_name(tmp_path):
    with contextlib.closing(_season_site(
            ["Show.S01E01.1080p-A", "Show.S01E01.720p-B", "Show.S01E02.1080p-A", "odd name"],
            attrs={3: {"season": "1", "episode": "3"}})) as s:
        c = _kept(tmp_path, s)
        got = {n: [r.title for r in _ep(c, n)] for n in (1, 2, 3)}
        assert got == {1: ["Show.S01E01.1080p-A", "Show.S01E01.720p-B"], 2: ["Show.S01E02.1080p-A"],
                       3: ["odd name"]}
        assert len(s.queries) == 1 and "ep" not in s.queries[0] and s.queries[0]["season"] == "1"
        assert c.searches == 1


def test_a_season_of_one_category_is_read_to_its_end_and_later_from_the_saved_answer(tmp_path):
    with contextlib.closing(_season_site([f"Show.S01E01.2160p-G{n}" for n in range(9)])) as s:
        ask = lambda c, **kw: c.search_indexer(c.indexers[0], tvdb_id=5, season=1, cat=5045, limit=2, **kw)  # noqa: E731
        assert len(ask(_kept(tmp_path, s))) == 9 and len(s.queries) == 5
        assert s.queries[0]["cat"] == "5045" and s.queries[0]["season"] == "1" and "ep" not in s.queries[0]
        assert len(ask(_kept(tmp_path, s), ages=[])) == 9 and len(s.queries) == 5


def test_a_double_episode_listing_answers_both_its_episodes(tmp_path):
    with contextlib.closing(_season_site(["Show.S01E01E02.1080p-A", "Show.S01E03.1080p-A"])) as s:
        c = _kept(tmp_path, s)
        assert [[r.title for r in _ep(c, n)] for n in (1, 2, 3)] == [
            ["Show.S01E01E02.1080p-A"], ["Show.S01E01E02.1080p-A"], ["Show.S01E03.1080p-A"]]
        assert len(s.queries) == 1


def test_a_complete_season_answer_without_the_episode_goes_to_the_title_search(tmp_path):
    with contextlib.closing(_season_site(["Show.S01E01.1080p-A"])) as s:
        s.match = lambda q: "q" not in q  # the title search finds nothing either
        c = _kept(tmp_path, s)
        assert [r.title for r in _ep(c, 4)] == []
        assert len(s.queries) == 2 and "ep" not in s.queries[0]  # not the tvdb episode search
        assert s.queries[1]["q"] == "Show" and "tvdbid" not in s.queries[1]


def test_an_incomplete_season_answer_never_decides_for_an_episode(tmp_path):
    with contextlib.closing(_season_site([f"Show.S01E0{n}.1080p-A" for n in range(1, 8)])) as s:
        s.match = lambda q: "ep" not in q or q["ep"] == "7"
        c = _kept(tmp_path, s)
        assert c.search(title="Show", tvdb_id=5, season=1, episode=7, by_season=3, limit=2)
        assert [q.get("ep") for q in s.queries] == [None, None, None, "7", "7", "7"]  # three season pages, then the episode's own


def test_a_season_answer_is_kept_across_a_restart(tmp_path):
    with contextlib.closing(_season_site(["Show.S01E01.1080p-A", "Show.S01E02.1080p-A"])) as s:
        _ep(_kept(tmp_path, s), 1)
        later = _kept(tmp_path, s)
        assert [r.title for r in _ep(later, 2)] == ["Show.S01E02.1080p-A"]
        assert len(s.queries) == 1 and later.searches == 0
        # the saved answer is read as complete: an episode it lacks goes to the title search
        _ep(later, 9)
        assert [("tvdbid" in q, "q" in q) for q in s.queries] == [(True, False), (False, True)]


def test_a_second_site_that_is_down_is_a_failure_not_a_missing_episode(tmp_path):
    with contextlib.closing(_season_site(["Show.S01E01.1080p-A"])) as a, contextlib.closing(_season_site([])) as b:
        b.fail = True
        c = nz.NewznabClient([nz.Indexer("one", a.url, "nzkey"), nz.Indexer("two", b.url, "nzkey")],
                             grab_interval=0, min_interval=0, state_path=str(tmp_path / "st.json"))
        got = c.search(title="Show", tvdb_id=5, season=1, episode=1, by_season=5, enough=lambda r: False)
        assert [r.title for r in got] == ["Show.S01E01.1080p-A"] and got.failed == 1 and got.partial


def test_without_the_hint_or_with_fresh_the_episode_is_asked_on_its_own(tmp_path):
    with contextlib.closing(_season_site(["Show.S01E01.1080p-A"])) as s:
        c = _kept(tmp_path, s)
        c.search(title="Show", tvdb_id=5, season=1, episode=1)
        c = _kept(tmp_path / "other", s)
        c.search(title="Show", tvdb_id=5, season=1, episode=1, fresh=True)
        assert [q.get("ep") for q in s.queries] == ["1", "1"]


def test_qualify_asks_by_season_only_from_six_waiting_not_fresh():
    from tiering.offload import qualify as ql

    class Ix:
        def search(self, **kw):
            self.kw = kw
    ident = {"title": "Show", "imdb_id": None, "tvdb_id": 5, "season": 1, "episode": 1}
    for wait, fresh, want in ((6, False, True), (5, False, False), (9, True, False)):
        ix = Ix()
        ql._search(ix, ident, fresh=fresh, season_wait=wait)
        assert ("by_season" in ix.kw) is want


def test_a_season_is_read_to_as_many_pages_as_it_has_waiting_files_up_to_ten(tmp_path):
    with contextlib.closing(_season_site([f"Show.S01E{n:02d}.1080p-A" for n in range(1, 10)])) as s:
        s.match = lambda q: "ep" not in q
        c = _kept(tmp_path, s)
        got = c.search(title="Show", tvdb_id=5, season=1, episode=9, by_season=5, limit=2)
        assert [r.title for r in got] == ["Show.S01E09.1080p-A"] and c.searches == 5  # 5 pages of 2: 9 listings, last short


def test_an_answer_incomplete_at_the_limit_is_not_paid_for_again_by_the_other_episodes(tmp_path):
    with contextlib.closing(_season_site([f"Show.S01E{n:02d}.1080p-A" for n in range(1, 10)])) as s:
        s.match = lambda q: "ep" not in q
        c = _kept(tmp_path, s)
        for n in (1, 2):
            c.search(title="Show", tvdb_id=5, season=1, episode=n, by_season=3, limit=2)
        later = _kept(tmp_path, s)  # and after a restart
        later.search(title="Show", tvdb_id=5, season=1, episode=3, by_season=3, limit=2)
        seasons = [q for q in s.queries if "q" not in q and "tvdbid" in q and "ep" not in q]
        assert len(seasons) == 3  # one read of 3 pages, then nothing more


def test_an_answer_read_with_fewer_pages_is_asked_again_once_for_a_season_question(tmp_path):
    with contextlib.closing(_season_site([f"Show.S01E{n:02d}.1080p-A" for n in range(1, 10)])) as s:
        s.match = lambda q: "ep" not in q
        c = _kept(tmp_path, s)
        c.search(tvdb_id=5, season=1, limit=2)  # the pack search: 3 pages, incomplete
        assert len(s.queries) == 3
        c.search(title="Show", tvdb_id=5, season=1, episode=9, by_season=5, limit=2)
        assert len(s.queries) == 8  # asked again, to its 5 pages
        c.search(title="Show", tvdb_id=5, season=1, episode=8, by_season=5, limit=2)
        assert len(s.queries) == 8


def _seasonq(s):
    return [q for q in s.queries if "tvdbid" in q and "ep" not in q]


def test_a_site_that_caps_its_pages_below_the_limit_is_not_complete(tmp_path):
    with contextlib.closing(_season_site([f"Show.S01E{n:02d}.1080p-A" for n in range(1, 10)])) as s:
        s.send_total, s.page_cap = True, 2
        s.match = lambda q: "ep" not in q or q["ep"] == "9"
        c = _kept(tmp_path, s)
        assert c.search(title="Show", tvdb_id=5, season=1, episode=9, by_season=6, limit=5)
        assert [q.get("ep") for q in s.queries] == [None, "9"]  # the short page did not end the season


def test_the_total_ends_the_read_without_one_more_page(tmp_path):
    with contextlib.closing(_season_site([f"Show.S01E{n:02d}.1080p-A" for n in range(1, 5)])) as s:
        s.send_total = True
        c = _kept(tmp_path, s)
        assert [r.title for r in c.search(title="Show", tvdb_id=5, season=1, episode=4, by_season=6, limit=2)] \
            == ["Show.S01E04.1080p-A"]
        assert len(s.queries) == 2  # 4 listings, 2 pages: no empty third


def test_a_season_too_big_for_its_waiting_episodes_is_read_once_and_remembered(tmp_path):
    with contextlib.closing(_season_site([f"Show.S01E{n:02d}.1080p-A" for n in range(1, 10)])) as s:
        s.send_total = True  # 9 listings, 5 pages of 2, but 4 episodes wait
        s.match = lambda q: "ep" not in q or q["ep"] in ("1", "2")
        c = _kept(tmp_path, s)
        for n in (1, 2):
            c.search(title="Show", tvdb_id=5, season=1, episode=n, by_season=4, limit=2)
        assert len(_seasonq(s)) == 1 and s.queries[0].get("offset") is None  # page 1 of 5, never more


def test_a_complete_empty_season_answer_is_remembered(tmp_path):
    with contextlib.closing(_season_site([])) as s:
        s.send_total = True
        c = _kept(tmp_path, s)
        for n in (1, 2):
            assert not c.search(title="Show", tvdb_id=5, season=1, episode=n, by_season=3)
        assert len(_seasonq(s)) == 1 and sum("q" in q for q in s.queries) == 2


def test_two_threads_asking_one_season_wait_for_one_answer(tmp_path):
    with contextlib.closing(_season_site(["Show.S01E01.1080p-A", "Show.S01E02.1080p-A"])) as s:
        s.match = lambda q: (time.sleep(0.3), True)[1]
        c = _kept(tmp_path, s)
        ts = [threading.Thread(target=_ep, args=(c, n)) for n in (1, 2)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert len(s.queries) == 1


def test_a_total_equal_to_one_full_page_may_be_the_page_size(tmp_path):
    with contextlib.closing(_season_site([f"Show.S01E{n:02d}.1080p-A" for n in range(1, 4)])) as s:
        s.send_total = True
        c = _kept(tmp_path, s)
        c.search(title="Show", tvdb_id=5, season=1, episode=3, by_season=6, limit=3)
        assert len(_seasonq(s)) == 2  # page 2 asked; it was empty, which completes the answer
        c.search(title="Show", tvdb_id=5, season=1, episode=1, by_season=6, limit=3)
        assert len(_seasonq(s)) == 2


def test_an_empty_season_answer_without_a_total_is_not_remembered(tmp_path):
    with contextlib.closing(_season_site([])) as s:
        c = _kept(tmp_path, s)
        for n in (1, 2):
            c.search(title="Show", tvdb_id=5, season=1, episode=n, by_season=6)
        assert len(_seasonq(s)) == 2


def _two_sites(tmp_path, a, b, budget_b):
    return nz.NewznabClient([nz.Indexer("one", a.url, "nzkey"), nz.Indexer("two", b.url, "nzkey", search_budget=budget_b)],
                            grab_interval=0, min_interval=0, state_path=str(tmp_path / "st.json"))


def test_background_work_leaves_the_last_15_percent_and_a_restore_may_use_it(tmp_path):
    with contextlib.closing(_season_site(["Show.S01E01.1080p-A"])) as a, contextlib.closing(_season_site(["Show.S01E01.720p-B"])) as b:
        c = _two_sites(tmp_path, a, b, 1)  # background: int(0.85 * 1) = 0 searches on site two
        with c.background():
            got = c.search(title="Show", tvdb_id=5, season=1, episode=1, enough=lambda r: False)
        assert got.partial and got.failed == 1 and not b.queries and len(got) == 1
        got = c.search(title="Show", tvdb_id=5, season=1, episode=1, enough=lambda r: False, fresh=True)
        assert not got.partial and len(b.queries) >= 1  # no flag: the whole budget


def test_the_background_flag_stays_on_its_thread_and_ends_with_an_exception(tmp_path):
    c = nz.NewznabClient([nz.Indexer("one", "http://x.invalid", "k")], state_path=str(tmp_path / "st.json"))
    seen = []
    with c.background():
        t = threading.Thread(target=lambda: seen.append(getattr(c._bg, "on", False)))
        t.start()
        t.join()
        assert getattr(c._bg, "on", False) and seen == [False]
    with pytest.raises(ValueError), c.background():
        raise ValueError
    assert not getattr(c._bg, "on", False)


def test_has_room_while_one_site_has_more_than_15_percent(tmp_path):
    with contextlib.closing(_season_site([])) as a, contextlib.closing(_season_site([])) as b:
        c = _two_sites(tmp_path, a, b, 10)
        for _ in range(9):
            c._take("search", "two", 10, nz.SearchBudgetSpent)
        assert c.has_room()  # site two has 10 %, site one all of its budget
        for _ in range(c._budget("search", "one") - 1):
            c._take("search", "one", 10**9, nz.SearchBudgetSpent)
        assert not c.has_room()


def _two_pages(tmp_path):
    s = _season_site([f"Show.S01E{n:02d}.1080p-A" for n in range(1, 4)])
    c = nz.NewznabClient([nz.Indexer("one", s.url, "nzkey", search_budget=2)], grab_interval=0, min_interval=0,
                         state_path=str(tmp_path / "st.json"))
    return s, c


def test_a_restore_still_gets_page_one_when_the_next_page_is_refused(tmp_path):
    s, c = _two_pages(tmp_path)
    with contextlib.closing(s):
        c._take("search", "one", 2, nz.SearchBudgetSpent)  # one search left of two
        got = c.search(title="Show", tvdb_id=5, season=1, episode=1, limit=2)  # 3 listings: page 2 is refused
        assert len(got) == 2 and not got.partial


def test_background_work_never_takes_page_one_for_the_whole_answer(tmp_path):
    s, c = _two_pages(tmp_path)
    with contextlib.closing(s):
        with c.background():  # int(0.85 * 2) = 1 search: page 1 is read, page 2 refused
            with pytest.raises(nz.IndexersUnavailable):
                c.search(title="Show", tvdb_id=5, season=1, episode=1, limit=2)
        assert not c._answers and not _saved_files(tmp_path)  # page 1 was not kept as an answer


def test_background_tells_a_spent_budget_from_other_trouble(tmp_path):
    with contextlib.closing(_season_site(["Show.S01E01.1080p-A"])) as a, contextlib.closing(_season_site([])) as b:
        c = _two_sites(tmp_path, a, b, 1)
        with c.background() as seen:
            c.search(title="Show", tvdb_id=5, season=1, episode=1, enough=lambda r: False)
        assert seen == {"budget"}
        b.fail, b.fail_code = True, 500
        c2 = _two_sites(tmp_path / "y", a, b, 5) if (tmp_path / "y").mkdir() is None else None
        with c2.background() as seen:
            c2.search(title="Show", tvdb_id=5, season=1, episode=2, enough=lambda r: False)
        assert seen == {"other"}
        assert not getattr(c._bg, "on", False)


def test_a_429_keeps_what_the_site_says_about_its_limit_and_nothing_else():
    def said(body):
        return nz._limit_words(io.BytesIO(body))
    assert said(b'<?xml version="1.0"?><error code="429" description="Request limit reached (100 per hour) key=abc123def456 at https://site.example/api?apikey=S3 from 10.1.2.3 or 2001:db8::7"/>') == \
        ": 429 Request limit reached 100 per hour"
    assert said(b"<html><style>a{width:100px}</style><h1>Too many requests</h1> site.example") == ": Too many requests"
    assert said(b"") == ""


# ---- no NZB is downloaded twice from a site

def _calls():
    box = []

    def dl(raw):
        def f():
            box.append(1)
            return raw
        return f
    return box, dl


def test_the_start_line_is_on_disk_before_the_request_goes_out(tmp_path):
    store = nz.NzbStore(str(tmp_path / "s.json"))
    seen = []

    def dl():
        seen.append((tmp_path / "nzb-grabbed.log").read_text().splitlines()[-1].split("\t")[3])
        return make_nzb(["a@x"])
    store.fetch("http://h/1", "g", dl)
    assert seen == ["start"]
    assert (tmp_path / "nzb-grabbed.log").read_text().count("\tok\n") == 1


def test_a_download_is_counted_as_it_is_requested_and_can_be_refused_while_kept_nzbs_still_come(tmp_path):
    site = FakeNewznab({k: {"title": f"A.2020.1080p-{k}", "nzb": make_nzb([f"{k}@x"])} for k in "abc"})
    try:
        c = nz.NewznabClient([nz.Indexer("one", site.url, "nzkey")], state_path=str(tmp_path / "s.json"), grab_interval=0)
        a, b, d = sorted(c.search(title="A", imdb_id=None, tvdb_id=None, season=None, episode=None), key=lambda r: r.title)
        calls, full = [], [False]

        def count(sent):
            calls.append((sent, (tmp_path / "nzb-grabbed.log").read_text().count("\tstart") if sent else c.grabs))
            if full[0]:
                raise nz.GrabBudgetSpent("used")
        with c.counted(count):
            c.fetch_nzb(a)
            full[0] = True
            with pytest.raises(nz.GrabBudgetSpent):
                c.fetch_nzb(b)
            assert c.fetch_nzb(a) == make_nzb(["a@x"]) and c.kept(a) and not c.kept(b)
        assert calls == [(False, 0), (True, 1), (False, 1)] and c.grabs == 1  # the refused one took nothing of the site's budget
        c.fetch_nzb(d)
        assert len(calls) == 3  # nobody else's downloads
    finally:
        site.close()


def test_a_request_that_failed_is_tried_once_more_a_day_later_and_no_more(tmp_path, monkeypatch):
    store = nz.NzbStore(str(tmp_path / "s.json"))
    box, _ = _calls()

    def boom():
        box.append(1)
        raise OSError("reset")
    with pytest.raises(OSError):
        store.fetch("http://h/1", "g", boom)
    with pytest.raises(nz.NzbWait) as w:  # unsure, not dead: callers take it as "not checked"
        store.fetch("http://h/1", "g", boom)
    assert isinstance(w.value, nz.GrabBudgetSpent) and not isinstance(w.value, nz.BadRelease)
    assert len(box) == 1
    monkeypatch.setattr(nz, "NZB_RETRY_S", 0.0)
    with pytest.raises(OSError):
        store.fetch("http://h/1", "g", boom)
    with pytest.raises(nz.NzbWait):
        store.fetch("http://h/1", "g", boom)
    assert len(box) == 2


def test_the_list_survives_a_restart_and_is_never_purged(tmp_path):
    raw = make_nzb(["a@x"])
    nz.NzbStore(str(tmp_path / "s.json")).fetch("http://h/1", "g", lambda: raw)
    for f in (tmp_path / "nzb-cache").glob("*.gz"):
        f.unlink()
    again = nz.NzbStore(str(tmp_path / "s.json"))  # a new process: it reads the list
    with pytest.raises(nz.BadRelease):
        again.fetch("http://h/1", "g", lambda: raw)
    os.utime(tmp_path / "nzb-grabbed.log", (0, 0))
    again._trim()
    assert (tmp_path / "nzb-grabbed.log").exists()


def test_a_link_without_a_guid_is_one_nzb_whatever_its_key_or_scheme(tmp_path):
    store = nz.NzbStore(str(tmp_path / "s.json"))
    raw = make_nzb(["a@x"])
    store.fetch("https://h/api?t=get&id=77&apikey=AAA", None, lambda: raw)
    for f in (tmp_path / "nzb-cache").glob("*.gz"):
        f.unlink()
    with pytest.raises(nz.BadRelease):  # another key, another scheme: the same NZB, not fetched again
        store.fetch("http://h/api?apikey=BBB&id=77&t=get", None, lambda: raw)


def test_an_unwritable_list_means_no_download(tmp_path):
    (tmp_path / "nzb-grabbed.log").mkdir()  # cannot be opened as a file
    box, dl = _calls()
    with pytest.raises(nz.NzbRefused):
        nz.NzbStore(str(tmp_path / "s.json")).fetch("http://h/1", "g", dl(make_nzb(["a@x"])))
    assert box == []


def test_a_repeat_seen_anyway_stops_every_download_from_that_site(tmp_path):
    store = nz.NzbStore(str(tmp_path / "s.json"))
    raw = make_nzb(["a@x"])
    store.fetch("http://h/1", "g", lambda: raw)
    key, site = store._tl.pend[:2]
    store._tl.sent = True  # a second success for the same NZB, as a process without the list would make
    store._outcome("ok")
    assert (tmp_path / "nzb-brake").read_text().startswith(site)
    box, dl = _calls()
    with pytest.raises(nz.NzbRefused):
        store.fetch("http://h/2", "other", dl(raw))
    assert box == []
    assert nz.NzbStore(str(tmp_path / "s.json")).fetch("http://elsewhere/2", "o", dl(raw)) == raw  # another site goes on
    (tmp_path / "nzb-brake").unlink()  # a person clears it
    assert store.fetch("http://h/3", "third", dl(raw)) == raw


_CHILD = """
import sys, time
sys.path.insert(0, {root!r})
from tiering.offload import newznab as nz
def dl():
    open({marks!r}, "a").write("x"); time.sleep(0.3); return {raw!r}
try:
    nz.NzbStore({state!r}).fetch("http://h/1", "g", dl)
except Exception as e:
    open({marks!r}, "a").write("refused")
"""


def test_two_processes_asking_together_download_once(tmp_path):
    import subprocess
    import sys
    raw = make_nzb(["a@x"])
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    code = _CHILD.format(root=root, marks=str(tmp_path / "marks"), raw=raw, state=str(tmp_path / "s.json"))
    assert subprocess.run([sys.executable, "-c", code], timeout=60).returncode == 0
    for f in (tmp_path / "nzb-cache").glob("*.gz"):
        f.unlink()  # the kept copy is gone (purged, a full disk): two processes now ask for it at once
    ps = [subprocess.Popen([sys.executable, "-c", code]) for _ in range(2)]
    assert [p.wait(60) for p in ps] == [0, 0]
    assert (tmp_path / "marks").read_text().count("x") == 1 and (tmp_path / "marks").read_text().count("refused") == 2
    assert (tmp_path / "nzb-grabbed.log").read_text().count("\tstart\n") == 1
    assert not (tmp_path / "nzb-brake").exists()


def test_nzbs_kept_before_the_list_existed_are_put_on_it_at_the_first_start(tmp_path):
    raw = make_nzb(["a@x"])
    old = nz.NzbStore(str(tmp_path / "s.json"))
    old.fetch("http://h/1", "https://site/details/7", lambda: raw)
    (tmp_path / "nzb-grabbed.log").unlink()  # the store of the time had no list
    (tmp_path / "nzb-grabbed.log.born").unlink()
    store = nz.NzbStore(str(tmp_path / "s.json"))
    assert store.fetch("http://h/9", "other", lambda: raw) == raw  # the first start seeds the list
    for f in (tmp_path / "nzb-cache").glob("*.gz"):
        f.unlink()
    with pytest.raises(nz.BadRelease):  # purged since: still not fetched again
        store.fetch("http://proxy/1", "https://site/details/7", lambda: raw)


def test_what_radarr_or_sonarr_took_from_the_site_counts_as_downloaded(tmp_path):
    store = nz.NzbStore(str(tmp_path / "s.json"))
    store.arr_taken = lambda: {"https://site/details/7"}
    box, dl = _calls()
    with pytest.raises(nz.NzbTaken) as t:  # unsure, never dead
        store.fetch("http://h/1", "https://site/details/7", dl(make_nzb(["a@x"])))
    assert not isinstance(t.value, nz.BadRelease) and isinstance(t.value, nz.GrabBudgetSpent)
    assert store.taken_count(0, time.time() + 5) == 1
    with pytest.raises(nz.NzbTaken):
        store.fetch("http://h/1", "https://site/details/7", dl(make_nzb(["a@x"])))
    assert box == [] and store.taken_count(0, time.time() + 5) == 1  # counted once
    assert store.fetch("http://h/2", "https://site/details/8", dl(make_nzb(["a@x"])))  # another one goes on
    store.arr_taken = lambda: 1 / 0  # no answer = go on
    assert store.fetch("http://h/3", "g3", dl(make_nzb(["a@x"])))


def test_the_arr_history_is_read_at_most_once_an_hour(monkeypatch):
    from tiering.offload import arrgrabs
    calls = []

    class C:
        def get(self, path, **kw):
            calls.append(kw["eventType"])
            return {"records": [{"data": {"guid": "G1"}}, {"data": {}}]}
    monkeypatch.setattr(arrgrabs.register, "clients_from_env", lambda e, timeout: ([C()], [C()]))
    monkeypatch.setitem(arrgrabs._seen, "t", None)
    assert arrgrabs.taken({}, clock=lambda: 100.0) == {"G1"}  # the first good read
    assert arrgrabs.taken({}, clock=lambda: 200.0) == {"G1"} and calls == [1, 1]
    arrgrabs.taken({}, clock=lambda: 100.0 + arrgrabs.EVERY_S + 1)
    assert len(calls) == 4


def test_a_stopped_site_is_alerted_once_until_the_file_is_cleared(tmp_path):
    from types import SimpleNamespace
    from tiering.offload import runner
    (tmp_path / "nzb-brake").write_text("abcd1234\t1\tkey\n")
    sent = []
    me = SimpleNamespace(_nzb_state=lambda: str(tmp_path / "newznab_state.json"), _once=lambda kind, id, **d: sent.append((kind, id)))
    runner.Runner._nzb_brake(me)
    assert sent == [("nzb_repeat_stopped", "abcd1234:1")]
    (tmp_path / "nzb-brake").write_text("abcd1234\t1\tkey\nabcd1234\t900\tkey\n")  # stopped again later: a new alert
    sent.clear()
    runner.Runner._nzb_brake(me)
    assert [i for _, i in sent] == ["abcd1234:1", "abcd1234:900"]
    (tmp_path / "nzb-brake").unlink()
    sent.clear()
    runner.Runner._nzb_brake(me)
    assert sent == []


def _client_with(opener_open):
    c = nz.NewznabClient([], state_path=None)
    c._opener = type("O", (), {"open": staticmethod(opener_open)})()
    return c


def test_a_429_a_5xx_and_a_refused_connection_are_no_download_a_broken_body_is(tmp_path, monkeypatch):
    import http.client
    import urllib.error
    store = nz.NzbStore(str(tmp_path / "s.json"))
    raw = make_nzb(["a@x"])
    monkeypatch.setattr(nz, "VOID_WAIT_S", 0.0)
    for n, exc in enumerate((urllib.error.HTTPError("http://h/1", 429, "slow", {}, None),
                             urllib.error.HTTPError("http://h/1", 503, "down", {}, None),
                             urllib.error.URLError(ConnectionRefusedError()))):
        for _ in range(2):  # not a try however often (an hour's wait and the 3-in-a-row day are tested apart)
            with pytest.raises(type(exc)):
                store.fetch("http://h/1", f"g{n}", lambda exc=exc: (_ for _ in ()).throw(exc))
        assert store.fetch("http://h/1", f"g{n}", lambda: raw) == raw
    with pytest.raises(http.client.IncompleteRead):
        store.fetch("http://h/2", "gb", lambda: (_ for _ in ()).throw(http.client.IncompleteRead(b"x", 5)))
    with pytest.raises(nz.NzbWait):
        store.fetch("http://h/2", "gb", lambda: raw)


def test_the_client_tells_a_refused_connection_from_a_body_that_broke_off():
    def refused(url, timeout):
        raise ConnectionRefusedError()

    def broke(url, timeout):
        class R:
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n):
                raise TimeoutError()
        return R()
    with pytest.raises(nz.NewznabError) as a:
        _client_with(refused)._fetch("https://h/x", 100, item=True)
    with pytest.raises(nz.NewznabError) as b:
        _client_with(broke)._fetch("https://h/x", 100, item=True)
    assert nz._counted(a.value) is False and nz._counted(b.value) is True


def test_an_answer_that_is_too_large_is_final_not_tried_again_a_day_later(tmp_path):
    def big(url, timeout):
        class R:
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n):
                return b"x" * n
        return R()
    store = nz.NzbStore(str(tmp_path / "s.json"))

    def dl():
        return _client_with(big)._fetch("https://h/x", 100, item=True)
    with pytest.raises(nz.NewznabError) as e:
        store.fetch("http://h/1", "g", dl)
    assert e.value.final
    with pytest.raises(nz.BadRelease):
        store.fetch("http://h/1", "g", dl)


def test_a_refusal_is_not_a_dead_release_for_the_callers():
    assert issubclass(nz.NzbWait, nz.GrabBudgetSpent) and issubclass(nz.NzbRefused, nz.GrabBudgetSpent)
    assert not issubclass(nz.NzbWait, nz.BadRelease)


def test_a_list_that_is_gone_or_emptied_is_never_made_anew(tmp_path):
    store = nz.NzbStore(str(tmp_path / "s.json"))
    raw = make_nzb(["a@x"])
    store.fetch("http://h/1", "g", lambda: raw)
    log_ = tmp_path / "nzb-grabbed.log"
    log_.unlink()
    box, dl = _calls()
    with pytest.raises(nz.NzbRefused):
        nz.NzbStore(str(tmp_path / "s.json")).fetch("http://h/2", "g2", dl(raw))
    assert box == [] and not log_.exists()
    log_.write_text("")
    with pytest.raises(nz.NzbRefused):
        nz.NzbStore(str(tmp_path / "s.json")).fetch("http://h/2", "g2", dl(raw))
    assert box == []


def test_a_fetch_for_the_born_batch_needs_a_state_file(monkeypatch):
    from tiering.offload import born_batch
    monkeypatch.delenv("TIERING_NEWZNAB_STATE", raising=False)
    monkeypatch.delenv("TIERING_DB", raising=False)
    with pytest.raises(nz.NzbRefused):
        born_batch._fetch("http://h/1", "g")


def test_one_nzb_has_one_identity_over_http_and_https_and_the_name_of_before(tmp_path):
    store = nz.NzbStore(str(tmp_path / "s.json"))
    raw = make_nzb(["a@x"])
    assert store.fetch("https://h/api?t=get&id=5&apikey=A", None, lambda: raw) == raw
    assert store.fetch("http://h/api?apikey=B&id=5&t=get", None, lambda: b"") == raw  # a kept copy, no second request
    # a copy kept under the name of before is found
    legacy = hashlib.sha256(b"h|http://h/old?x=1").hexdigest()
    (tmp_path / "nzb-cache" / (legacy + ".gz")).write_bytes(gzip.compress(raw))
    assert store.fetch("http://h/old?x=1", None, lambda: b"") == raw


def test_a_broken_line_or_a_short_write_does_not_swallow_the_next_line(tmp_path, monkeypatch):
    store = nz.NzbStore(str(tmp_path / "s.json"))
    raw = make_nzb(["a@x"])
    store.fetch("http://h/1", "g", lambda: raw)
    with open(tmp_path / "nzb-grabbed.log", "a") as f:
        f.write("abc\tsite\t12")  # a write that was cut: no newline
    real = os.write
    monkeypatch.setattr(nz.os, "write", lambda fd, b: real(fd, b[:3]))  # and every write is short
    store.fetch("http://h/2", "g2", lambda: raw)
    fresh = nz.NzbStore(str(tmp_path / "s.json"))
    for f in (tmp_path / "nzb-cache").glob("*.gz"):
        f.unlink()
    for g in ("g", "g2"):
        with pytest.raises(nz.BadRelease):  # both downloads were read back from their own lines
            fresh.fetch(f"http://h/{g}", g, lambda: raw)


def test_a_request_the_site_did_not_answer_waits_an_hour_and_three_in_a_row_a_day(tmp_path, monkeypatch):
    import urllib.error
    store = nz.NzbStore(str(tmp_path / "s.json"))
    raw = make_nzb(["a@x"])
    box, dl = _calls()

    def down():
        box.append(1)
        raise urllib.error.HTTPError("http://h/1", 524, "timeout", {}, None)
    clock = [1000.0]
    monkeypatch.setattr(nz.time, "time", lambda: clock[0])
    for _ in range(2):
        with pytest.raises(urllib.error.HTTPError):
            store.fetch("http://h/1", "g", down)
        with pytest.raises(nz.NzbWait):  # an hour, not a try
            store.fetch("http://h/1", "g", dl(raw))
        clock[0] += nz.VOID_WAIT_S + 1
    with pytest.raises(urllib.error.HTTPError):
        store.fetch("http://h/1", "g", down)
    clock[0] += nz.VOID_WAIT_S + 1  # the third in a row: a day
    with pytest.raises(nz.NzbWait):
        store.fetch("http://h/1", "g", dl(raw))
    clock[0] += nz.NZB_RETRY_S
    assert store.fetch("http://h/1", "g", dl(raw)) == raw and len(box) == 4


def test_a_timeout_after_the_request_went_out_counts_and_a_limit_answer_in_a_200_does_not(tmp_path):
    import socket

    def slow(url, timeout):
        raise socket.timeout()
    with pytest.raises(nz.NewznabError) as t:
        _client_with(slow)._fetch("https://h/x", 100, item=True)
    assert nz._counted(t.value) is True
    err = nz._not_nzb(b'<error code="500" description="Request limit reached"/>')
    assert isinstance(err, nz.RateLimited) and nz._counted(err) is False


def test_a_failed_seed_leaves_no_born_file_and_the_next_start_seeds_again(tmp_path, monkeypatch):
    raw = make_nzb(["a@x"])
    nz.NzbStore(str(tmp_path / "s.json")).fetch("http://h/1", "https://site/1", lambda: raw)
    for f in ("nzb-grabbed.log", "nzb-grabbed.log.born"):
        (tmp_path / f).unlink()
    real = nz.os.fsync
    monkeypatch.setattr(nz.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(5, "io")))
    box, dl = _calls()
    with pytest.raises(nz.NzbRefused):
        nz.NzbStore(str(tmp_path / "s.json")).fetch("http://h/2", "g2", dl(raw))
    assert not (tmp_path / "nzb-grabbed.log.born").exists() and box == []
    monkeypatch.setattr(nz.os, "fsync", real)
    assert nz.NzbStore(str(tmp_path / "s.json")).fetch("http://h/2", "g2", dl(raw)) == raw
    assert (tmp_path / "nzb-grabbed.log.born").exists()


def test_the_list_problem_is_named_for_the_alert(tmp_path):
    store = nz.NzbStore(str(tmp_path / "s.json"))
    assert store.list_problem() == ""
    store.fetch("http://h/1", "g", lambda: make_nzb(["a@x"]))
    assert store.list_problem() == ""
    (tmp_path / "nzb-grabbed.log").write_text("")
    assert store.list_problem() == "empty"
    (tmp_path / "nzb-grabbed.log").unlink()
    assert store.list_problem() == "gone"


def test_an_nzb_an_older_version_kept_is_put_on_the_list_at_the_next_start(tmp_path):
    raw = make_nzb(["a@x"])
    nz.NzbStore(str(tmp_path / "s.json")).fetch("http://h/1", "https://site/1", lambda: raw)
    import gzip as gz
    (tmp_path / "nzb-cache" / ("ab" * 32 + ".gz")).write_bytes(gz.compress(raw))  # kept by a version without the list
    fresh = nz.NzbStore(str(tmp_path / "s.json"))
    fresh.fetch("http://h/3", "https://site/3", lambda: raw)
    assert ("ab" * 32 + "\tseed") in (tmp_path / "nzb-grabbed.log").read_text()


def test_the_arr_history_is_asked_again_in_five_minutes_after_a_failed_read(monkeypatch):
    from tiering.offload import arrgrabs
    calls = []

    def boom(e, timeout):
        calls.append(1)
        raise OSError("down")
    monkeypatch.setattr(arrgrabs.register, "clients_from_env", boom)
    monkeypatch.setitem(arrgrabs._seen, "t", None)
    arrgrabs.taken({}, clock=lambda: 100.0)
    arrgrabs.taken({}, clock=lambda: 200.0)
    assert len(calls) == 1
    arrgrabs.taken({}, clock=lambda: 100.0 + arrgrabs.RETRY_S + 1)
    assert len(calls) == 2


def test_a_waiting_nzb_is_not_a_spent_budget_for_the_look_ahead(tmp_path):
    with contextlib.closing(FakeNewznab({"g1": {"title": "T", "nzb": make_nzb(["a@x"])}})) as s:
        c = _kept(tmp_path, s)
        rel = _rel(s)
        c._store.arr_taken = lambda: {rel.guid}
        with c.background() as seen:
            with pytest.raises(nz.NzbWait):
                c.fetch_nzb(rel)
        assert "budget" in seen and len(s.gets) == 0


def test_an_nzb_once_refused_as_taken_stays_refused_when_the_arrs_no_longer_say_so(tmp_path):
    store = nz.NzbStore(str(tmp_path / "s.json"))
    store.arr_taken = lambda: {"https://site/1"}
    box, dl = _calls()
    with pytest.raises(nz.NzbTaken):
        store.fetch("http://h/1", "https://site/1", dl(make_nzb(["a@x"])))
    store.arr_taken = lambda: set()  # older than their newest 1000, or they do not answer
    with pytest.raises(nz.NzbTaken):
        store.fetch("http://h/1", "https://site/1", dl(make_nzb(["a@x"])))
    assert box == []


def test_until_the_arrs_were_read_once_the_downloads_wait_and_are_not_dead(tmp_path):
    store = nz.NzbStore(str(tmp_path / "s.json"))
    store.arr_taken = lambda: None
    box, dl = _calls()
    with pytest.raises(nz.NzbWait) as w:
        store.fetch("http://h/1", "g", dl(make_nzb(["a@x"])))
    assert not isinstance(w.value, nz.BadRelease) and box == []


def test_the_arr_history_is_read_once_by_threads_that_ask_together_and_not_taken_for_empty(monkeypatch, caplog):
    from tiering.offload import arrgrabs
    calls, gate = [], threading.Event()

    class C:
        def get(self, path, **kw):
            calls.append(1)
            gate.wait(5)
            return {"records": [{"data": {"guid": "G1"}}]}
    monkeypatch.setattr(arrgrabs.register, "clients_from_env", lambda e, timeout: ([C()], []))
    for k, v in (("t", None), ("good", False), ("first", None), ("said", False), ("guids", frozenset())):
        monkeypatch.setitem(arrgrabs._seen, k, v)
    got = []
    ts = [threading.Thread(target=lambda: got.append(arrgrabs.taken({}, clock=lambda: 100.0))) for _ in range(3)]
    [t.start() for t in ts]
    time.sleep(0.3)
    gate.set()
    [t.join(10) for t in ts]
    assert got == [{"G1"}] * 3 and len(calls) == 1  # nobody saw an empty set


def test_arrs_that_never_answer_make_the_downloads_wait_an_hour_then_go_on_with_a_log_line(monkeypatch, caplog):
    from tiering.offload import arrgrabs
    monkeypatch.setattr(arrgrabs.register, "clients_from_env", lambda e, timeout: (_ for _ in ()).throw(OSError("down")))
    for k, v in (("t", None), ("good", False), ("first", None), ("said", False), ("guids", frozenset())):
        monkeypatch.setitem(arrgrabs._seen, k, v)
    assert arrgrabs.taken({}, clock=lambda: 100.0) is None
    assert arrgrabs.taken({}, clock=lambda: 200.0) is None
    with caplog.at_level("WARNING"):
        assert arrgrabs.taken({}, clock=lambda: 100.0 + arrgrabs.EVERY_S + 1) == frozenset()
        arrgrabs.taken({}, clock=lambda: 100.0 + arrgrabs.EVERY_S + 400)
    assert sum("unreadable" in r.message or "not readable" in r.message for r in caplog.records) == 1


def test_after_ten_voids_on_one_nzb_only_one_try_a_week(tmp_path, monkeypatch):
    import urllib.error
    store = nz.NzbStore(str(tmp_path / "s.json"))
    box, dl = _calls()
    clock = [1000.0]
    monkeypatch.setattr(nz.time, "time", lambda: clock[0])

    def down():
        box.append(1)
        raise urllib.error.HTTPError("http://h/1", 502, "proxy", {}, None)
    for _ in range(10):
        clock[0] += 7 * nz.NZB_RETRY_S  # past every wait
        with pytest.raises(urllib.error.HTTPError):
            store.fetch("http://h/1", "g", down)
    clock[0] += 2 * nz.NZB_RETRY_S  # a day and more: still waiting
    with pytest.raises(nz.NzbWait):
        store.fetch("http://h/1", "g", dl(make_nzb(["a@x"])))
    clock[0] += 6 * nz.NZB_RETRY_S
    assert store.fetch("http://h/1", "g", dl(make_nzb(["a@x"])))


def test_a_seed_that_broke_off_is_logged_and_named_by_the_list_problem(tmp_path, monkeypatch, caplog):
    raw = make_nzb(["a@x"])
    nz.NzbStore(str(tmp_path / "s.json")).fetch("http://h/1", "https://site/1", lambda: raw)
    (tmp_path / "nzb-grabbed.log.born").unlink()  # a seed that never completed
    os.utime(tmp_path / "nzb-grabbed.log", (0, 0))
    assert nz.NzbStore(str(tmp_path / "s.json")).list_problem() == "not seeded"
    monkeypatch.setattr(nz.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(5, "io")))
    with caplog.at_level("ERROR"), pytest.raises(nz.NzbRefused):
        nz.NzbStore(str(tmp_path / "s.json")).fetch("http://h/2", "g2", lambda: raw)
    assert any("seed broke off" in r.message for r in caplog.records)


def test_no_such_item_and_a_page_that_is_no_nzb_are_no_download_and_the_clock_is_the_clients(tmp_path, monkeypatch):
    t = [1000.0]
    store = nz.NzbStore(str(tmp_path / "s.json"), wall=lambda: t[0])
    raw = make_nzb(["a@x"])
    for exc in (nz.ItemFailed("no such item"), nz.NotNzb("not an nzb")):
        for _ in range(2):  # two nights: neither is a try, neither blocks the second night for a day
            with pytest.raises(type(exc)):
                store.fetch("http://h/1", f"g{type(exc).__name__}", lambda exc=exc: (_ for _ in ()).throw(exc))
            t[0] += 2 * 3600  # past the hour a void waits
        assert store.fetch("http://h/1", f"g{type(exc).__name__}", lambda: raw) == raw


def test_an_nzb_behind_a_long_comment_or_zipped_is_one_download_and_final(tmp_path):
    raw = make_nzb(["a@x"])
    with contextlib.closing(FakeNewznab({"g1": {"title": "T", "nzb": b"<!--" + b"x" * 5000 + b"-->" + raw}})) as s:
        c = _kept(tmp_path, s)
        rel = _rel(s)
        with pytest.raises(nz.NewznabError):
            c.fetch_nzb(rel)
        assert (tmp_path / "nzb-grabbed.log").read_text().splitlines()[-1].endswith("\tok")  # it arrived: one download, final
        with pytest.raises(nz.BadRelease):  # the second ask is refused, not sent, and it is not a wait
            c.fetch_nzb(rel)
        assert len(s.gets) == 1


def test_somebody_waiting_for_a_picture_goes_on_when_the_arrs_did_not_answer(tmp_path):
    store = nz.NzbStore(str(tmp_path / "s.json"))
    store.arr_taken = lambda: None
    raw = make_nzb(["a@x"])
    with pytest.raises(nz.NzbWait):
        store.fetch("http://h/1", "g", lambda: raw)
    assert store.fetch("http://h/1", "g", lambda: raw, urgent=True) == raw
