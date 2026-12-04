"""Episode identity in qualify: season packs, alternate titles and scene names, specials, daily
and anime series, and an episode the arr has renumbered. Invented titles throughout."""
import os

import pytest

from fakes_intake import FakeNewznab, make_nzb
from test_qualify import World
from tiering.offload import newznab as nz
from tiering.offload import plex_watch
from tiering.offload import qualify as q

SHOW = "Zorblax Chronicles"
EP = "Zorblax.Chronicles.S01E02.1080p.WEB.h264-GRP"
PACK = "Zorblax.Chronicles.S01.1080p.WEB.h264-GRP"
ROW = {"title": SHOW, "year": 2019, "tvdb_id": 4242, "season": 1, "episode": 2,
       "release_name": EP}


# ---- title matching (C27)

@pytest.mark.parametrize("title,arr_title,alts", [
    ("Zorblax.Chronicles.S01E02.1080p.WEB-GRP", "Zorblax Chronicles (2019)", ()),  # year suffix
    ("Zorblax.Chronicles.2019.S01E02.1080p", "Zorblax Chronicles (2019)", ()),
    ("Zorblax.Saga.S01E02.1080p.WEB-GRP", "Zorblax Chronicles", ("Zorblax Saga",)),  # alternate
    ("Plinth.Show.S01E02.720p", "The Plinth Show", ()),  # scene drops "The"
    ("Q.R.S.T.S01E02.720p", "QRST", ()),  # dotted initials
    ("Frobnitz.US.S01E02.720p", "Frobnitz (US)", ()),
    ("Marvelous.Dwellers.S01E02", "Marvelous Dwellers", ()),
])
def test_episode_release_names_match(title, arr_title, alts):
    assert nz.title_matches(title, arr_title, None, 1, 2, alt_titles=alts)


@pytest.mark.parametrize("title", [
    "Zorblax.Chronicles.Reborn.S01E02.1080p", "Zorblax.Chronicles.S01E03.1080p",
    "Zorblax.Chronicles.S02E02.1080p"])
def test_other_shows_and_episodes_still_do_not_match(title):
    assert not nz.title_matches(title, "Zorblax Chronicles (2019)", None, 1, 2)


def test_special_season_zero_matches():
    assert nz.title_matches("Zorblax.Chronicles.S00E03.1080p", SHOW, None, 0, 3)
    assert not nz.title_matches("Zorblax.Chronicles.S01E03.1080p", SHOW, None, 0, 3)
    assert nz.pack_matches("Zorblax.Chronicles.S00.Specials.1080p", SHOW, 0)


def test_daily_and_anime_names_match():
    assert nz.title_matches("Zorblax.Nightly.2024.05.12.1080p", "Zorblax Nightly", None, 2024, 133,
                            air_date="2024-05-12")
    assert not nz.title_matches("Zorblax.Nightly.2024.05.13.1080p", "Zorblax Nightly", None, 2024,
                                133, air_date="2024-05-12")
    assert nz.title_matches("[Grp] Zorblax Anime - 123 [1080p]", "Zorblax Anime", None, 5, 3,
                            absolute=123)
    assert not nz.title_matches("[Grp] Zorblax Anime - 124 [1080p]", "Zorblax Anime", None, 5, 3,
                                absolute=123)


def test_pack_matching():
    for t in (PACK, "Zorblax.Chronicles.Season.1.1080p", "Zorblax.Chronicles.S01-S04.1080p",
              "Zorblax.Chronicles.Complete.Series.720p"):
        assert nz.pack_matches(t, SHOW, 1), t
    for t in (EP, "Zorblax.Chronicles.S02.1080p", "Zorblax.Chronicles.Reborn.S01.1080p"):
        assert not nz.pack_matches(t, SHOW, 1), t


# ---- the episode inside a pack NZB (C26)

def pack_nzb(parts) -> bytes:
    files = ""
    for subject, ids, seg in parts:
        segs = "".join(f'<segment bytes="{seg}" number="{i + 1}">{m}</segment>'
                       for i, m in enumerate(ids))
        files += f'<file subject="&quot;{subject}&quot; yEnc (1/{len(ids)})"><segments>{segs}</segments></file>'
    return ('<?xml version="1.0" encoding="UTF-8"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">'
            f"{files}</nzb>").encode()


def ids(tag, n=10):
    return [f"{tag}{i}@t" for i in range(n)]


def test_episode_nzb_keeps_only_that_episode_and_its_par2():
    raw = pack_nzb([("Zorblax.Chronicles.S01E01.1080p.WEB.h264-GRP.mkv", ids("a"), 100),
                    ("Zorblax.Chronicles.S01E02.1080p.WEB.h264-GRP.mkv", ids("b"), 100),
                    ("Zorblax.Chronicles.S01E02.1080p.WEB.h264-GRP.par2", ids("p", 2), 10),
                    ("Zorblax.Chronicles.S01E03.1080p.WEB.h264-GRP.mkv", ids("c"), 100)])
    sub = nz.episode_nzb(raw, 1, 2)
    assert nz.nzb_segment_ids(sub) == frozenset(ids("b") + ids("p", 2))
    assert nz.episode_nzb(raw, 1, 9) is None
    # the local file's own name wins over a number
    sub = nz.episode_nzb(raw, 1, 3, local_name="Zorblax.Chronicles.S01E01.1080p.WEB.h264-GRP")
    assert nz.nzb_segment_ids(sub) == frozenset(ids("a"))


def test_episode_nzb_special_and_ten_vs_one():
    raw = pack_nzb([("Zorblax.Chronicles.S00E01.Pilot.mkv", ids("s"), 100),
                    ("Zorblax.Chronicles.S01E10.mkv", ids("t"), 100),
                    ("Zorblax.Chronicles.S01E01.mkv", ids("u"), 100)])
    assert nz.nzb_segment_ids(nz.episode_nzb(raw, 0, 1)) == frozenset(ids("s"))
    assert nz.nzb_segment_ids(nz.episode_nzb(raw, 1, 1)) == frozenset(ids("u"))


class PackWorld(World):
    """The row's episode is a file of a season pack; the pack is the only listing of it."""

    def __init__(self, tmp_path, with_alt=True, season=1, episode=2, name=EP, pack_name=PACK):
        super().__init__(tmp_path, alt_title=None)
        self.nz.close()
        seg = len(self.content) * 21 // 20 // 40 + 1
        tag = f"S{season:02d}E{episode:02d}"
        other = f"S{season:02d}E{episode + 1:02d}"
        raw = pack_nzb([(name.replace(tag, other) + ".mkv", ids("o", 40), seg),
                        (name + ".mkv", [f"s{i}@t" for i in range(40)], seg),
                        (name + ".par2", ids("pp", 3), 50)])
        rels = {"pack": {"title": pack_name, "nzb": raw, "size": len(raw) * 50}}
        if with_alt:
            rels["alt"] = {"title": name.replace("GRP", "ALT"),
                           "nzb": make_nzb(ids("alt", 5)), "size": 0}
        self.nz = FakeNewznab(rels)
        self.prim.ids |= set(ids("o", 40)) | set(ids("pp", 3))
        self.sec.ids |= set(ids("o", 40)) | set(ids("pp", 3))
        self.row = {**self.row, **ROW, "release_name": name, "season": season,
                    "episode": episode, "title": SHOW}
        self.prim.ids |= set(ids("alt", 5))
        self.sec.ids |= set(ids("alt", 5))


@pytest.fixture
def pw(tmp_path):
    w = PackWorld(tmp_path)
    yield w
    w.close()


def test_episode_from_a_season_pack_qualifies(pw):
    r = pw.run()
    assert r.ok, (r.reasons, r.steps)
    assert r.steps["nzb"]["via"] == "pack"
    got = nz.nzb_segment_ids(nz.read_archived(r.fields["nzb_path"]))
    assert got == frozenset([f"s{i}@t" for i in range(40)] + ids("pp", 3))  # only the episode
    assert nz.nzb_segment_ids(pw.am.uploads[0][1]) == got
    assert r.fields["restore_score"] == 1


def test_pack_with_other_bytes_is_refused_and_struck(tmp_path):
    w = PackWorld(tmp_path)
    try:
        bad = bytearray(w.content)
        bad[100:116] = os.urandom(16)
        w.dav.files[f"/movies/{os.path.basename(str(w.row['lib_path']))}"] = b""
        w.dav.files = {k: bytes(bad) for k in w.dav.files}
        r = w.run()
        assert not r.ok and r.reasons == ["no_exact_nzb"]
        assert r.steps["hash"]["via"] == "pack" and r.steps["hash"]["struck"] is True
    finally:
        w.close()


def test_pack_without_the_episode_is_struck_not_imported(tmp_path):
    w = PackWorld(tmp_path, with_alt=False)
    try:
        w.row = {**w.row, "episode": 9, "release_name": EP.replace("S01E02", "S01E09")}
        r = w.run()
        assert not r.ok and r.reasons == ["no_exact_nzb"]
        assert w.am.uploads == []
    finally:
        w.close()


def test_special_from_a_pack_qualifies(tmp_path):
    name = "Zorblax.Chronicles.S00E01.Pilot.1080p.WEB.h264-GRP"
    w = PackWorld(tmp_path, season=0, episode=1, name=name,
                  pack_name="Zorblax.Chronicles.S00.Specials.1080p.WEB.h264-GRP")
    try:
        r = w.run()
        assert r.ok, (r.reasons, r.steps)
        assert r.steps["nzb"]["via"] == "pack"
    finally:
        w.close()


def test_restore_path_from_another_pack(tmp_path):
    """The episode's own listing is the file; the only other upload of it is inside a pack."""
    w = World(tmp_path, alt_title=None)
    try:
        w.nz.close()
        seg = len(w.content) * 21 // 20 // 40 + 1
        raw = pack_nzb([(EP + ".mkv", ids("x", 40), seg), (EP.replace("E02", "E03") + ".mkv",
                                                            ids("y", 40), seg)])
        w.nz = FakeNewznab({"exact": {"title": EP, "nzb": w.nzb},
                            "pack": {"title": "Zorblax.Chronicles.S01.1080p.WEB.h264-ALT",
                                     "nzb": raw, "size": len(raw) * 50}})
        w.prim.ids |= set(ids("x", 40))
        w.sec.ids |= set(ids("x", 40))
        r = w.run({**w.row, **ROW})
        assert r.ok, (r.reasons, r.steps)
        assert r.fields["restore_score"] == 1
        assert nz.nzb_segment_ids(nz.read_archived(r.fields["nzb_path2"])) == frozenset(ids("x", 40))
    finally:
        w.close()


# ---- alternate titles through the whole qualify (C27)

def test_alt_title_and_year_suffix_row_qualifies(tmp_path):
    w = World(tmp_path, alt_title="Zorblax.Saga.S01E02.1080p.WEB-ALT")
    try:
        w.nz.releases["exact"]["title"] = EP
        row = {**w.row, **ROW, "title": "Zorblax Chronicles (2019)", "alt_titles": ["Zorblax Saga"]}
        r = w.run(row)
        assert r.ok, (r.reasons, r.steps)
        assert r.fields["restore_score"] == 1
        sent = w.nz.queries[0]
        assert "(2019)" not in sent.get("q", "")
    finally:
        w.close()


def test_alt_titles_json_string_is_read():
    ident = q.identity({**ROW, "alt_titles": '["Zorblax Saga"]'})
    assert ident["alt_titles"] == ["Zorblax Saga"]


# ---- daily, anime (U12)

def test_daily_series_is_searched_by_air_date():
    s = FakeNewznab({})
    try:
        c = nz.NewznabClient([nz.Indexer("i", s.url, "nzkey")])
        row = {"title": "Zorblax Nightly", "tvdb_id": 7, "season": 2024, "episode": 133,
               "series_type": "daily", "release_name": "Zorblax.Nightly.2024.05.12.1080p.WEB-GRP"}
        q._search(c, q.identity(row))
        first = s.queries[0]
        assert (first["season"], first["ep"], first["tvdbid"]) == ("2024", "05/12", "7")
        assert q.identity(row)["air_date"] == "2024-05-12"
    finally:
        s.close()


def test_anime_is_searched_by_absolute_number_when_the_episode_search_is_empty():
    s = FakeNewznab({})
    try:
        s.match = lambda qq: qq.get("t") == "search"
        c = nz.NewznabClient([nz.Indexer("i", s.url, "nzkey")])
        row = {"title": "Zorblax Anime", "tvdb_id": 8, "season": 5, "episode": 3,
               "series_type": "anime", "release_name": "[Grp] Zorblax Anime - 123 [1080p]"}
        ident = q.identity(row)
        assert ident["absolute"] == 123
        s.releases["a"] = {"title": "[Grp] Zorblax Anime - 123 [1080p]", "nzb": b"x", "size": 5}
        got = q._search(c, ident)
        assert [r.title for r in got] == ["[Grp] Zorblax Anime - 123 [1080p]"]
        assert s.queries[-1]["q"] == "Zorblax Anime 123"
    finally:
        s.close()


# ---- a renumbered episode (U14)

def test_renumbered_episode_still_matches_by_the_name_it_was_released_under():
    row = {**ROW, "season": 3, "episode": 1}  # the arr's numbering now; the file says S01E02
    ident = q.identity(row)
    assert ident["alt_numbers"] == [(1, 2)]
    assert q._matches("Zorblax.Chronicles.S01E02.1080p.WEB-ALT", ident)
    assert q._matches("Zorblax.Chronicles.S03E01.1080p.WEB-ALT", ident)
    rel = nz.Release("Zorblax.Chronicles.S01E02.1080p.WEB-ALT", "g", 1, "i", 1080, "l",
                     tvdbid=4242, season=1, episode=2)
    assert q._same_show(rel, ident)
    assert not q._same_show(nz.Release("x", "g", 1, "i", 1080, "l", season=2, episode=2), ident)


# ---- U9: the Media of the library file

def test_plex_item_resolution_is_the_library_files_not_an_optimized_copy():
    row = {"ratingKey": 1, "type": "movie", "Media": [
        {"videoResolution": "720", "bitrate": 1500,
         "Part": [{"file": "/data/Plex Versions/Optimized for TV/a.mkv"}]},
        {"videoResolution": "4k", "bitrate": 40000, "Part": [{"file": "/m/a.mkv"}]}]}
    n = plex_watch._norm(row)
    assert n["videoResolution"] == "4k" and n["bitrate"] == 40000
