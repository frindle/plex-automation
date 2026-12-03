"""Round 2 of the episode-identity work: per-episode pack strikes, a stripped "(2003)" or "(US)"
that the release must not contradict, pack-only shows at the restore gate, rows as the register
makes them, and what the arr says now about an offloaded file. Invented titles throughout."""
import json

import pytest

from fakes_intake import FakeArr, FakeNewznab, FakeState, make_nzb
from test_loose_candidates import run_keeping_strikes
from test_qualify import World
from test_qualify_identity import EP, PACK, ROW, SHOW, PackWorld, ids, pack_nzb
from tiering.offload import newznab as nz
from tiering.offload import plex_watch, redownload as rd, register as rg
from tiering.offload import qualify as q


# ---- a pack that lacks one episode is bad for that episode only

def test_pack_missing_one_episode_stays_usable_for_the_others(tmp_path):
    w = PackWorld(tmp_path)
    try:
        e09 = {**w.row, "episode": 9, "release_name": EP.replace("S01E02", "S01E09")}
        first = run_keeping_strikes(w, tmp_path, row=e09)
        assert not first.ok and first.reasons == ["no_exact_nzb"]
        # the shared listing was not struck: the next row of the season still grabs the pack
        second = run_keeping_strikes(w, tmp_path)
        assert second.ok, (second.reasons, second.steps)
        assert second.steps["nzb"]["via"] == "pack"
    finally:
        w.close()


def test_pack_scope_is_per_episode_and_leaves_the_shared_listing_alone():
    rel = nz.Release("Zorblax.Chronicles.S01.1080p", "g1", 1, "one", 1080, "l")
    a, b = q.pack_scope(rel, "E02"), q.pack_scope(rel, "E03")
    assert a.guid != b.guid and a.guid.startswith("g1#ep:") and rel.guid == "g1"
    struck = []

    class Ix:
        def is_bad(self, r):
            return r.guid in struck

    struck.append(a.guid)
    bad = q.pack_is_bad(Ix(), "E02")
    assert bad(rel) and not q.pack_is_bad(Ix(), "E03")(rel)


# ---- the suffix the arr adds is a constraint, not noise

@pytest.mark.parametrize("title,arr_title,year,ok", [
    ("Gloop.Town.1978.S01E02.1080p", "Gloop Town (2003)", None, False),
    ("Gloop.Town.2003.S01E02.1080p", "Gloop Town (2003)", None, True),
    ("Gloop.Town.S01E02.1080p", "Gloop Town (2003)", None, True),
    ("Gloop.Town.2003.S01E02.1080p", "Gloop Town (2003)", 2003, True),
    ("Plonk.Office.UK.S01E02.720p", "Plonk Office (US)", None, False),
    ("Plonk.Office.US.S01E02.720p", "Plonk Office (US)", None, True),
    ("Plonk.Office.S01E02.720p", "Plonk Office (US)", None, True),
])
def test_stripped_suffix_constrains_the_release(title, arr_title, year, ok):
    assert nz.title_matches(title, arr_title, year, 1, 2) is ok


def test_stripped_suffix_constrains_packs_too():
    assert not nz.pack_matches("Gloop.Town.1978.S01.1080p", "Gloop Town (2003)", 1)
    assert nz.pack_matches("Gloop.Town.2003.S01.1080p", "Gloop Town (2003)", 1)
    assert not nz.pack_matches("Plonk.Office.UK.S01.1080p", "Plonk Office (US)", 1)


@pytest.mark.parametrize("t", ["Zorblax.Chronicles.S01.E02.1080p", "Zorblax.Chronicles.S01.Extras.1080p",
                               "Zorblax.Chronicles.S01.Part.1.1080p", "Zorblax.Chronicles.S01.Bonus.1080p"])
def test_pack_matches_refuses_what_is_not_the_whole_season(t):
    assert not nz.pack_matches(t, SHOW, 1)


def test_release_side_the_is_not_dropped():
    # the arr title carries no "The": a release that adds one is another title
    assert not nz.title_matches("The.Plinth.Show.S01E02.720p", "Plinth Show", None, 1, 2)
    assert nz.title_matches("Plinth.Show.S01E02.720p", "The Plinth Show", None, 1, 2)


def test_a_date_in_a_movie_name_is_not_an_air_date():
    ident = q.identity({"kind": "movie", "title": "Zorblax", "year": 2020,
                        "release_name": "Zorblax.2020.05.12.Cut.1080p.BluRay-GRP"})
    assert ident["air_date"] is None and ident["absolute"] is None
    ep = q.identity({"kind": "episode", "title": "Zorblax Nightly", "season": 2024, "episode": 133,
                     "release_name": "Zorblax.Nightly.2024.05.12.1080p.WEB-GRP"})
    assert ep["air_date"] == "2024-05-12" and ep["series_type"] == "daily"


# ---- episode_nzb picks files by their names, not by their counters

def test_episode_nzb_ignores_yenc_counters_numeric_extensions_and_samples():
    raw = pack_nzb([("Zorblax.Chronicles.S01E02.1080p.WEB.h264-GRP.sample.mkv", ids("m", 2), 10),
                    ("Zorblax.Chronicles.S01E02.1080p.WEB.h264-GRP.part01.rar", ids("r", 5), 100),
                    ("Zorblax.Chronicles.S01E02.1080p.WEB.h264-GRP.r00", ids("q", 5), 100),
                    ("Zorblax.Chronicles.S01E12.1080p.WEB.h264-GRP.mkv", ids("t", 5), 100)])
    sub = nz.episode_nzb(raw, 1, 2)
    assert nz.nzb_segment_ids(sub) == frozenset(ids("r", 5) + ids("q", 5))  # no sample, no E12
    only_sample = pack_nzb([("Zorblax.Chronicles.S01E02.sample.mkv", ids("m", 2), 10)])
    assert nz.episode_nzb(only_sample, 1, 2) is None


def test_episode_nzb_finds_a_daily_and_an_anime_file():
    raw = pack_nzb([("Zorblax.Nightly.2024.05.12.1080p.WEB-GRP.mkv", ids("d"), 100),
                    ("Zorblax.Nightly.2024.05.13.1080p.WEB-GRP.mkv", ids("e"), 100)])
    got = nz.episode_nzb(raw, 2024, 133, air_date="2024-05-12")
    assert nz.nzb_segment_ids(got) == frozenset(ids("d"))
    anime = pack_nzb([("[Grp] Zorblax Anime - 122 [1080p].mkv", ids("a"), 100),
                      ("[Grp] Zorblax Anime - 123 [1080p].mkv", ids("b"), 100)])
    assert nz.nzb_segment_ids(nz.episode_nzb(anime, 5, 3, absolute=123)) == frozenset(ids("b"))


# ---- a pack-only show at the restore gate (2b) and the restore step

def two_pack_world(tmp_path, fail_packs=False):
    """A show kept as season packs: the episode search (by tvdb id) finds nothing and only a
    same-titled listing turns up through the title fallback. Two packs hold the episode."""
    w = PackWorld(tmp_path, with_alt=False)
    seg = len(w.content) * 21 // 20 // 40 + 1
    p1 = w.nz.releases["pack"]
    p2 = {"title": PACK.replace("GRP", "ALT"), "size": p1["size"],
          "nzb": pack_nzb([(EP.replace("GRP", "ALT") + ".mkv", ids("x", 40), seg),
                           (EP.replace("E02", "E03").replace("GRP", "ALT") + ".mkv", ids("y", 40), seg)])}
    w.nz.close()
    w.nz = FakeNewznab({"pack": p1, "pack2": p2})
    w.prim.ids |= set(ids("x", 40)) | set(ids("y", 40))
    w.sec.ids |= set(ids("x", 40)) | set(ids("y", 40))

    def match(qq):
        if "tvdbid" in qq and "ep" not in qq:  # the season search
            if fail_packs:
                raise RuntimeError("indexer down")
            return True
        return False

    w.nz.match = match
    return w, p1


def stored_row(w, tmp_path):
    """The row has the episode's NZB archived already (step 1 searches nothing)."""
    raw = nz.episode_nzb(w.nz.releases["pack"]["nzb"], 1, 2)
    path = nz.archive_nzb(raw, str(tmp_path / "old"), EP)
    return {**w.row, "nzb_path": path}


def test_pack_only_show_is_not_cut_off_at_the_restore_gate(tmp_path):
    w, _ = two_pack_world(tmp_path)
    fbs = FakeNewznab({"fb": {"title": EP.replace("GRP", "FBK"), "nzb": make_nzb(ids("fb", 5))}})
    try:
        fbs.match = lambda qq: "tvdbid" not in qq and "ep" in qq
        ixs = [nz.Indexer("fb", fbs.url, "nzkey"), nz.Indexer("one", w.nz.url, "nzkey")]
        r = run_keeping_strikes(w, tmp_path, row=stored_row(w, tmp_path), indexers=ixs)
        assert r.ok, (r.reasons, r.steps)
        assert r.fields["restore_score"] == 1
        assert nz.nzb_segment_ids(nz.read_archived(r.fields["nzb_path2"])) == frozenset(ids("x", 40))
    finally:
        fbs.close()
        w.close()


def test_pack_search_error_at_the_gate_is_unsure_not_a_no(tmp_path):
    w, _ = two_pack_world(tmp_path, fail_packs=True)
    fbs = FakeNewznab({"fb": {"title": EP.replace("GRP", "FBK"), "nzb": make_nzb(ids("fb", 5))}})
    try:
        fbs.match = lambda qq: "tvdbid" not in qq and "ep" in qq
        ixs = [nz.Indexer("fb", fbs.url, "nzkey"), nz.Indexer("one", w.nz.url, "nzkey")]
        r = run_keeping_strikes(w, tmp_path, row=stored_row(w, tmp_path), indexers=ixs)
        assert not r.ok and r.reasons == ["restore_check_unsure"], (r.reasons, r.steps)
    finally:
        fbs.close()
        w.close()


def test_score_with_packs_raises_what_the_pack_search_raises():
    class Ix:
        def search(self, **kw):
            if kw.get("episode") is None:
                raise nz.NewznabError("down")
            return []

    row = {**ROW}
    with pytest.raises(nz.NewznabError):
        q.score_with_packs(row, Ix(), frozenset())


def test_weekly_restore_score_looks_in_season_packs(tmp_path):
    """A pack-only episode: the weekly restore check finds its restore path in the pack."""
    from test_weekly import Env
    e = Env(tmp_path, ["Alpha"], alts=[])
    try:
        e.prim.ids |= set(ids("pk", 12)) | set(ids("px", 12))
        e.sec.ids |= set(ids("pk", 12)) | set(ids("px", 12))
        pack = pack_nzb([(EP.replace("GRP", "ALT") + ".mkv", ids("pk", 12), 100),
                         (EP.replace("E02", "E03").replace("GRP", "ALT") + ".mkv", ids("px", 12), 100)])
        e.nz.close()
        e.nz = FakeNewznab({"pack": {"title": PACK, "nzb": pack, "size": len(pack) * 50}})
        e.indexers = nz.NewznabClient([nz.Indexer("one", e.nz.url, "nzkey")])
        row = e.state.rows[f"{0:016x}"]
        row.update({"kind": "episode", "title": SHOW, "season": 1, "episode": 2, "release_name": EP,
                    "restore_score": 0, "nzb_path": row["nzb_path"]})
        e.prim.ids |= set(ids_of(row))
        e.sec.ids |= set(ids_of(row))
        promote = e.run()
        assert not [r for r in promote if "no_restore_path" in r["promote_reasons"]], promote
        assert e.state.rows[f"{0:016x}"]["restore_score"] >= 1
    finally:
        e.close()


def ids_of(row):
    return nz.nzb_segment_ids(nz.read_archived(row["nzb_path"]))


def test_pack_nzb_is_fetched_once_for_the_season(tmp_path):
    w = PackWorld(tmp_path, with_alt=False)
    try:
        run_keeping_strikes(w, tmp_path)
        assert w.nz.gets.count("pack") == 1
    finally:
        w.close()


# ---- rows as the register makes them go through qualify

def registered(tmp_path, series, episodes, content, scene):
    lib = tmp_path / "lib"
    lib.mkdir(exist_ok=True)
    (lib / "e.mkv").write_bytes(content)
    a = FakeArr(series=[series], episodes={series["id"]: episodes})
    st = FakeState()
    try:
        rg.register(None, True, state=st, radarrs=[], sonarrs=[rg.ArrClient(a.url, a.key)],
                    arr_map=f"/data={lib}")
    finally:
        a.close()
    (row,) = st.rows.values()
    return row


def test_register_fills_the_identity_fields(tmp_path):
    row = registered(tmp_path, {"id": 1, "title": "Zorblax Nightly", "year": 2020, "tvdbId": 7,
                                "seriesType": "daily",
                                "alternateTitles": [{"title": "Zorblax Late"}, {"title": "Zorblax Late"}]},
                     [{"seasonNumber": 2024, "episodeNumber": 133, "airDate": "2024-05-12",
                       "absoluteEpisodeNumber": 900,
                       "episodeFile": {"id": 77, "path": "/data/e.mkv", "size": 10,
                                       "sceneName": "Zorblax.Nightly.2024.05.12.1080p.WEB-GRP"}}],
                     b"x" * 10, "")
    assert (row["arr_file_id"], row["series_type"], row["air_date"], row["absolute"]) == \
        (77, "daily", "2024-05-12", 900)
    assert json.loads(row["alt_titles"]) == ["Zorblax Late"]


def test_register_row_of_a_daily_show_qualifies(tmp_path):
    scene = "Zorblax.Nightly.2024.05.12.1080p.WEB-GRP"
    w = World(tmp_path, alt_title="Zorblax.Nightly.2024.05.12.1080p.WEB-ALT")
    try:
        w.nz.releases["exact"]["title"] = scene
        row = registered(tmp_path, {"id": 1, "title": "Zorblax Nightly", "year": 2020, "tvdbId": 7,
                                    "seriesType": "daily"},
                         [{"seasonNumber": 2024, "episodeNumber": 133, "airDate": "2024-05-12",
                           "episodeFile": {"id": 77, "path": "/data/e.mkv", "size": len(w.content),
                                           "sceneName": scene}}], w.content, scene)
        assert row["series_type"] == "daily"
        r = w.run({**w.row, **row, "lib_path": str(w.lib)})
        assert r.ok, (r.reasons, r.steps)
        assert r.fields["restore_score"] == 1
        assert (w.nz.queries[0]["season"], w.nz.queries[0]["ep"]) == ("2024", "05/12")
    finally:
        w.close()


def test_register_row_of_an_anime_qualifies_and_is_not_a_fallback(tmp_path):
    scene = "[Grp] Zorblax Anime - 123 [1080p]"
    w = World(tmp_path, alt_title="[Grp2] Zorblax Anime - 123 [1080p]")
    try:
        w.nz.releases["exact"]["title"] = scene
        w.nz.match = lambda qq: qq.get("t") == "search"  # tvsearch finds nothing
        row = registered(tmp_path, {"id": 1, "title": "Zorblax Anime", "year": 2020, "tvdbId": 8,
                                    "seriesType": "anime"},
                         [{"seasonNumber": 5, "episodeNumber": 3, "absoluteEpisodeNumber": 123,
                           "episodeFile": {"id": 78, "path": "/data/e.mkv", "size": len(w.content),
                                           "sceneName": scene}}], w.content, scene)
        assert row["absolute"] == 123
        r = w.run({**w.row, **row, "lib_path": str(w.lib), "nzb_path": None})
        assert r.ok, (r.reasons, r.steps)
        assert r.fields["restore_score"] == 1
    finally:
        w.close()


def test_register_refreshes_an_offloaded_rows_identity_after_a_renumber(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "e.mkv").write_bytes(b"x" * 100)
    st = FakeState([{"id": "a" * 16, "lib_path": str(lib / "e.mkv"), "state": "offloaded",
                     "size": 100, "mtime_ns": 5, "sha256": "b" * 64, "kind": "episode", "title": "Zorblax Chronicles",
                     "tvdb_id": 4242, "season": 1, "episode": 2, "arr_file_id": 5}])

    def go(size):
        a = FakeArr(series=[{"id": 1, "title": "Zorblax Chronicles", "year": 2019, "tvdbId": 4242}],
                    episodes={1: [{"seasonNumber": 3, "episodeNumber": 1,
                                   "episodeFile": {"id": 5, "path": "/data/e.mkv", "size": size}}]})
        try:
            return rg.register(None, True, state=st, radarrs=[], sonarrs=[rg.ArrClient(a.url, a.key)],
                               arr_map=f"/data={lib}")
        finally:
            a.close()

    (lib / "e.mkv").write_bytes(b"x" * 50)
    go(50)  # another size on disk: a replaced file, not this row's
    assert (st.rows["a" * 16]["season"], st.rows["a" * 16]["episode"]) == (1, 2)
    (lib / "e.mkv").write_bytes(b"x" * 100)
    out = go(100)
    row = st.rows["a" * 16]
    assert (row["season"], row["episode"]) == (3, 1) and row["state"] == "offloaded"
    assert row["sha256"] == "b" * 64 and out.get("identity_refreshed") == 1


# ---- the arr's file id outlives a renumber (U14)

def test_locate_finds_the_episode_by_its_file_id_after_a_renumber():
    ep = {"id": 9, "seasonNumber": 3, "episodeNumber": 1, "hasFile": True,
          "episodeFile": {"id": 5, "path": "/share/TV/Zorblax/e.mkv"}}
    a = FakeArr(series=[{"id": 1, "title": "Zorblax Chronicles", "tvdbId": 4242}], episodes={1: [ep]})
    arrs = rd.Arrs([], [rg.ArrClient(a.url, a.key)])
    try:
        row = {"kind": "episode", "tvdb_id": 4242, "season": 1, "episode": 2, "arr_file_id": 5}
        assert arrs.locate(row)["paths"] == ["/share/TV/Zorblax/e.mkv"]
        assert arrs.locate({**row, "arr_file_id": None})["paths"] == []  # by the old numbers: lost
    finally:
        a.close()


def test_identity_mismatch_trusts_the_file_id_over_the_numbers():
    item = {"kind": "sonarr", "tvdb": 4242, "episodes": [(3, 1)], "file_id": 5}
    row = {"tvdb_id": 4242, "season": 1, "episode": 2, "arr_file_id": 5}
    assert rd.Arrs.identity_mismatch(item, row) == ""
    assert rd.Arrs.identity_mismatch(item, {**row, "arr_file_id": 6}) == "season or episode differs"
    assert rd.Arrs.identity_mismatch({**item, "tvdb": 1}, row) == "tvdb id differs"


# ---- U9: an item is told by its library files' Media, never an optimized copy

def test_item_with_a_1080p_and_a_4k_file_is_a_4k_item():
    row = {"ratingKey": 1, "type": "movie", "Media": [
        {"videoResolution": "1080", "bitrate": 9000, "Part": [{"file": "/m/a.1080p.mkv"}]},
        {"videoResolution": "4k", "bitrate": 40000, "Part": [{"file": "/m/a.2160p.mkv"}]},
        {"videoResolution": "720", "bitrate": 1500,
         "Part": [{"file": "/data/Plex Versions/Optimized for TV/a.mkv"}]}]}
    n = plex_watch._norm(row)
    assert n["videoResolution"] == "4k" and n["bitrate"] == 40000


# ---- fix round 1

@pytest.mark.parametrize("rel,absolute,ok", [
    ("[Alt] Zorb Anime - 01-12 [1080p] [Batch]", 1, False),
    ("[Alt] Zorb Anime - 13-24 [1080p] [Batch]", 13, False),
    ("[Alt] Zorb Anime - 01 ~ 12 [1080p]", 1, False),
    ("[Alt] Zorb Anime - 01 to 12 [1080p]", 1, False),
    ("[Alt] Zorb Anime - 01-12 Japanese [1080p]", 1, False),
    ("[Alt] Zorb Anime - 01 - 12 Eng Subs", 1, False),
    ("Zorb.Anime.01-12.Japanese.1080p", 1, False),
    ("[Alt] Zorb Anime - 01~12 Extra Words", 1, False),
    ("[Alt] Zorb Anime - 01 - 12 English Dub [1080p]", 1, False),
    ("[Alt] Zorb Anime - 01 - 12 END", 1, False),
    ("[Alt] Zorb Anime - 01 [1080p]", 1, True),
    ("[Alt] Zorb Anime - 1999 [1080p]", 1999, True),
])
def test_a_batch_is_not_an_absolute_episode(rel, absolute, ok):
    assert nz.title_matches(rel, "Zorb Anime", None, absolute=absolute) is ok


def test_a_multi_episode_range_is_not_the_first_episode():
    assert not nz.title_matches("Zorb.S01E01-E12.1080p", "Zorb", None, 1, 1)
    assert nz.title_matches("Zorb.S01E01.1080p", "Zorb", None, 1, 1)


def test_standard_show_ignores_absolute_and_nxnn():
    ident = q.identity({"kind": "episode", "title": "Zorb", "season": 1, "episode": 1,
                        "absolute": 1, "series_type": "standard", "release_name": "Zorb.S01E01.720p-GRP"})
    assert ident["absolute"] is None
    assert not q._matches("Zorb.1x05.HDTV", ident)
    anime = q.identity({"kind": "episode", "title": "Zorb", "season": 1, "episode": 1, "absolute": 1,
                        "series_type": "anime", "release_name": "[G] Zorb - 01 [720p]"})
    assert anime["absolute"] == 1 and not nz.title_matches("Zorb.1x05.HDTV", "Zorb", None, absolute=1)


def test_daily_show_with_a_year_in_its_title_matches_its_air_date():
    assert nz.title_matches("Zorb.Nightly.2024.05.12.1080p", "Zorb Nightly (2015)", None, 2024, 133,
                            air_date="2024-05-12")
    assert nz.title_matches("Zorb.Nightly.2024.05.12.1080p", "Zorb Nightly (2015)", 2015, None, None,
                            air_date="2024-05-12")
    assert not nz.title_matches("Zorb.Nightly.2024.05.13.1080p", "Zorb Nightly (2015)", None,
                                air_date="2024-05-12")


def test_alternate_title_that_extends_the_title_matches():
    assert nz.title_matches("Zorb.Nights.S01E02.720p", "Zorb", None, 1, 2, alt_titles=["Zorb Nights"])
    assert nz.title_matches("[Grp] Zorb Kun - 05 [720p]", "Zorb", None, absolute=5, alt_titles=["Zorb Kun"])
    assert nz.pack_matches("Zorb.Nights.S01.1080p", "Zorb", 1, ["Zorb Nights"])
    assert not nz.title_matches("Zorb.Nights.S01E02.720p", "Zorb", None, 1, 2)


def test_pack_listing_with_episode_zero_is_the_same_show():
    ident = q.identity({**ROW, "season": 1, "episode": 2, "release_name": EP})
    assert q._same_show(nz.Release(PACK, "g", 1, "i", 1080, season=1, episode=0), ident, as_pack=True)
    assert not q._same_show(nz.Release(PACK, "g", 1, "i", 1080, season=2, episode=0), ident, as_pack=True)
    assert not q._same_show(nz.Release(PACK, "g", 1, "i", 1080, season=1, episode=0), ident)
    found = [nz.Release(PACK, "g", 10**9, "i", 1080, season=1, episode=0)]
    assert q._find_pack(found, EP, ident, 10**6)


def test_partial_pack_search_is_unsure_not_no_exact_nzb(tmp_path):
    class Partial(list):
        partial = True

    w = PackWorld(tmp_path, with_alt=False)
    try:
        real = q._search_packs
        q._search_packs = lambda ix, ident: Partial()
        try:
            r = run_keeping_strikes(w, tmp_path)
        finally:
            q._search_packs = real
        assert not r.ok and r.reasons == ["nzb_unsure"], (r.reasons, r.steps)
    finally:
        w.close()


# ---- fix round 2

def test_anime_year_must_agree_with_the_rows_title():
    assert not nz.title_matches("[NewGrp] Zorb Anime (2019) - 05 [1080p]", "Zorb Anime", None, absolute=5)
    assert not nz.title_matches("[OldGrp] Zorb Anime - 05 [1080p]", "Zorb Anime (2019)", None, absolute=5)
    assert nz.title_matches("[NewGrp] Zorb Anime (2019) - 05 [1080p]", "Zorb Anime (2019)", None, absolute=5)
    assert nz.title_matches("[OldGrp] Zorb Anime - 05 [1080p]", "Zorb Anime", None, absolute=5)


@pytest.mark.parametrize("rel,season,ep,absolute,ok", [
    ("Zorb - S01E02 - 100 Days - 1080p", 1, 2, None, True),
    ("[Grp] Zorb Anime - 05 - 12 Days [1080p]", 1, 5, 5, True),
    ("Zorb.S01E02-04.1080p", 1, 2, None, False),
    ("Zorb.S01E02-E04.1080p", 1, 2, None, False),
    ("Zorb.S01E02-04.Complete.1080p", 1, 2, None, False),
    ("Zorb.S01E02-04.WEB.1080p", 1, 2, None, False),
])
def test_a_number_starting_an_episode_title_is_not_a_range(rel, season, ep, absolute, ok):
    title = "Zorb Anime" if absolute else "Zorb"
    assert nz.title_matches(rel, title, None, season, ep, absolute=absolute) is ok


def test_nonanime_name_does_not_give_an_absolute_number():
    ident = q.identity({"kind": "episode", "title": "Zorb", "series_type": "standard",
                        "release_name": "Zorb Show - 105 [720p]"})
    assert ident["absolute"] is None


def test_partial_pack_search_with_a_pack_lacking_the_episode_is_unsure(tmp_path):
    class Partial(list):
        partial = True

    w = PackWorld(tmp_path, with_alt=False)
    try:
        real = q._search_packs
        q._search_packs = lambda ix, ident: Partial([nz.Release(PACK, "g", 10**9, "i", 1080, season=1, episode=0)])
        try:
            r = run_keeping_strikes(w, tmp_path)
        finally:
            q._search_packs = real
        assert not r.ok and r.reasons == ["nzb_unsure"], (r.reasons, r.steps)
    finally:
        w.close()


# ---- fix round 3

@pytest.mark.parametrize("rel,title,absolute,ok", [
    ("[Grp2] Zorb Anime GT - 123 [1080p]", "Zorb Anime", 123, False),
    ("[Grp2] Zorb Anime II - 123 [1080p]", "Zorb Anime", 123, False),
    ("[Grp2] Zorb Anime Kai - 123 [1080p]", "Zorb Anime", 123, False),
    ("[Grp2] Zorb Anime - 123 [1080p]", "Zorb Anime", 123, True),
    ("[Grp2] Zorb Anime US - 123 [1080p]", "Zorb Anime (US)", 123, True),
    ("[Grp2] Zorb Anime UK - 123 [1080p]", "Zorb Anime (US)", 123, False),
    ("[Grp2] Zorb Anime - 123 [1080p]", "Zorb Anime (US)", 123, True),
    ("[Grp] Zorb Anime Ep 05 [1080p]", "Zorb Anime", 5, True),
    ("Zorb.Anime.E05.1080p", "Zorb Anime", 5, True),
])
def test_a_word_between_an_anime_title_and_its_number_is_another_show(rel, title, absolute, ok):
    assert nz.title_matches(rel, title, None, absolute=absolute) is ok


@pytest.mark.parametrize("rel,ok", [
    ("[Grp] Zorb Anime - 05.5 [1080p]", False),
    ("Zorb.Anime.05.5.1080p", False),
    ("[Grp] Zorb Anime - E05.5 [1080p]", False),
    ("[Grp] Zorb Anime - 05 [DDP 5.1]", True),
    ("Zorb.Anime.05.1080p", True),
])
def test_an_anime_recap_is_not_the_episode_before_it(rel, ok):
    assert nz.title_matches(rel, "Zorb Anime", None, absolute=5) is ok


@pytest.mark.parametrize("word", ["GT", "II"])
def test_register_row_of_an_anime_has_no_restore_path_in_a_sequel(tmp_path, word):
    scene = "[Grp] Zorblax Anime - 123 [1080p]"
    w = World(tmp_path, alt_title=f"[Grp2] Zorblax Anime {word} - 123 [1080p]")
    try:
        w.nz.releases["exact"]["title"] = scene
        w.nz.match = lambda qq: qq.get("t") == "search"  # tvsearch finds nothing
        row = registered(tmp_path, {"id": 1, "title": "Zorblax Anime", "year": 2020, "tvdbId": 8,
                                    "seriesType": "anime"},
                         [{"seasonNumber": 5, "episodeNumber": 3, "absoluteEpisodeNumber": 123,
                           "episodeFile": {"id": 78, "path": "/data/e.mkv", "size": len(w.content),
                                           "sceneName": scene}}], w.content, scene)
        r = w.run({**w.row, **row, "lib_path": str(w.lib), "nzb_path": None})
        assert not r.ok and "no_restore_path" in r.reasons, (r.reasons, r.steps)
        assert not r.fields.get("nzb_path2") and not r.fields.get("restore_score")
    finally:
        w.close()


def test_episode_nzb_does_not_take_the_recap_with_the_episode():
    raw = pack_nzb([("[Grp] Zorblax Anime - 05 [1080p].mkv", ids("a"), 100),
                    ("[Grp] Zorblax Anime - 05.5 [1080p].mkv", ids("b"), 100),
                    ("[Grp] Zorblax Anime - 06 [1080p].mkv", ids("c"), 100)])
    assert nz.nzb_segment_ids(nz.episode_nzb(raw, 1, 5, absolute=5)) == frozenset(ids("a"))
    dotted = pack_nzb([("Zorblax.Anime.E05.1080p.mkv", ids("d"), 100),
                       ("Zorblax.Anime.E05.5.1080p.mkv", ids("e"), 100)])
    assert nz.nzb_segment_ids(nz.episode_nzb(dotted, 1, 5, absolute=5)) == frozenset(ids("d"))
