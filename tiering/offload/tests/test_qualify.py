import contextlib
import os

import pytest

from fakes_intake import (APIKEY, COLUMNS, FakeAltMount, FakeDav, FakeNewznab, FakeNntp,
                          make_nzb, sha)
from tiering.offload import altmount as am
from tiering.offload import newznab as nz
from tiering.offload import nntp_stat as ns
from tiering.offload import qualify as q

REL = "Movie.2020.1080p.BluRay-GRP"
IDS = [f"s{i}@t" for i in range(40)]
ALT = "Movie.2020.1080p.WEB-DL-ALT"


class World:
    def __init__(self, tmp_path, alt_title=ALT, content=None, alt_live=True, nzb=None, ids=None):
        self.content = content or os.urandom(50_000)
        ids = ids or IDS  # the articles the NZB names, STATed on both providers
        self.nzb = nzb or make_nzb(IDS, seg_bytes=len(self.content) * 21 // 20 // len(IDS) + 1)
        self.dav = FakeDav({f"/movies/{REL}/{REL}.mkv": self.content})
        self.am = FakeAltMount(f"/mnt/am/movies/{REL}", pending_polls=1)
        rels = {"exact": {"title": REL, "nzb": self.nzb}}
        if alt_title:
            rels["alt"] = {"title": alt_title, "nzb": make_nzb([f"alt{i}@t" for i in range(5)])}
        self.nz = FakeNewznab(rels)
        alt_ids = [f"alt{i}@t" for i in range(5)] if alt_live else []
        self.prim, self.sec = FakeNntp(ids + alt_ids), FakeNntp(ids + alt_ids)
        self.lib = tmp_path / "lib.mkv"
        self.lib.write_bytes(self.content)  # L: what is on disk now
        self.row = {"id": "a" * 16, "lib_path": str(self.lib), "release_name": REL,
                    "title": "Movie", "year": 2020}
        self.archive = str(tmp_path / "arch")

    def run(self, row=None, uses_path=lambda p: False, **kw):
        reader = am.WebDavReader(self.dav.url, "u", "p")
        importer = am.ImportClient(self.am.url, APIKEY, reader=reader, mount_path="/mnt/am",
                                   poll_interval=0, sleep=lambda s: None)
        indexers = nz.NewznabClient([nz.Indexer("one", self.nz.url, "nzkey")])
        p, s = ns.Checker(self.prim.cfg()), ns.Checker(self.sec.cfg())
        try:
            return q.qualify(row or self.row, reader=reader, importer=importer, indexers=indexers,
                             stat_primary=p, stat_secondary=s, archive_dir=self.archive, uses_path=uses_path, **kw)
        finally:
            p.close()
            s.close()

    def close(self):
        for x in (self.dav, self.am, self.nz, self.prim, self.sec):
            x.close()


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.close()


def test_perfect_fixture_passes(world):
    r = world.run()
    assert r.ok and r.reasons == []
    f = r.fields
    assert os.path.exists(f["nzb_path"]) and f["nzb_path"].startswith(world.archive)
    assert f["remote_path"] == f"/movies/{REL}/{REL}.mkv"
    assert f["restore_score"] == 1
    assert "best 1080p" in f["restore_note"] and "127.0.0.1" not in f["restore_note"]
    assert f["sha256"] == sha(world.content)
    assert set(f) <= set(COLUMNS)  # only files columns
    assert all(s["ok"] for s in r.steps.values())
    assert set(r.steps) == {"nzb", "import", "hash", "stat_secondary", "stat_primary", "twin",
                            "restore"}
    assert r.steps["twin"]["found"] is False and f["twin_remote_path"] is None
    assert world.sec.stats == 45 and world.prim.stats == 45  # 40 plus the alternative's 5


def test_wrong_hash_simulating_zero_fill_fails_at_hash(world):
    bad = bytearray(world.content)
    bad[20_000:30_000] = b"\0" * 10_000  # what AltMount serves for lost segments, still 206
    world.dav.files[f"/movies/{REL}/{REL}.mkv"] = bytes(bad)
    r = world.run()
    assert not r.ok and r.reasons == ["hash_mismatch"]
    # stopped at the first failure: only the primary's pre-import STAT (40) ran
    assert world.sec.stats == 0 and world.prim.stats == 40
    assert "restore_score" not in r.fields


def test_one_missing_segment_on_secondary(world):
    world.sec.ids.discard("s17@t")
    r = world.run()
    assert not r.ok and r.reasons == ["missing_segments_secondary"]
    assert r.steps["stat_secondary"]["missing"] == 1
    assert world.prim.stats == 40  # the pre-import STAT, reused by step 4 (not asked again)


def test_one_missing_segment_on_primary(world):
    world.prim.ids.discard("s3@t")
    r = world.run()
    # 1 of 40 articles is over the 1% line: struck before AltMount is asked
    assert not r.ok and r.reasons == ["no_exact_nzb"]
    assert r.steps["nzb"]["rejected"] == [{"why": "missing_segments_primary"}]
    assert r.steps["nzb"]["struck_why"] == ["missing_segments_primary"]
    assert world.am.uploads == []


def test_stat_login_refused_is_not_a_pass(world):
    world.sec.refuse_auth = True
    r = world.run()
    assert not r.ok and r.reasons == ["stat_unavailable_secondary"]
    assert r.steps["stat_secondary"]["kind"] == "auth"


def test_no_alternative_release(tmp_path):
    w = World(tmp_path, alt_title=None)
    try:
        r = w.run()
    finally:
        w.close()
    assert not r.ok and r.reasons == ["no_restore_path"]
    assert r.fields["restore_score"] == 0
    assert all(r.steps[k]["ok"] for k in ("hash", "stat_secondary", "stat_primary"))


def test_only_alternative_below_floor(tmp_path):
    w = World(tmp_path, alt_title="Movie.2020.720p.WEB-DL-LOW")
    try:
        r = w.run()
    finally:
        w.close()
    assert not r.ok and r.reasons == ["no_restore_path"]
    assert r.steps["restore"]["below_floor"] == 1
    assert "below-floor" in r.fields["restore_note"]


def test_no_exact_nzb_stops_before_import(world):
    world.nz.releases.pop("exact")
    r = world.run()
    assert not r.ok and r.reasons == ["no_exact_nzb"]
    assert world.am.uploads == []


def test_import_failure(world):
    world.am.fail, world.am.fail_message = True, "no media files found"
    r = world.run()
    # AltMount's word alone strikes nothing: the runner's two-night rule decides
    assert not r.ok and r.reasons == ["altmount_suspect"]
    assert r.steps["import"]["import_fail"] == "no_media" and "struck" not in r.steps["import"]
    assert world.dav.range_requests == 0 and len(world.am.uploads) == 1


def test_existing_archived_nzb_is_reused(world, tmp_path):
    path = nz.archive_nzb(world.nzb, str(tmp_path / "old"), REL)
    world.nz.releases.pop("exact")  # indexer no longer lists it
    r = world.run({**world.row, "nzb_path": path})
    assert r.ok and r.fields["nzb_path"] == path
    assert r.steps["nzb"]["reused"] is True


# restore floor rules, tested directly

def idx(*releases):
    s = FakeNewznab({f"g{i}": {"title": t, "nzb": n} for i, (t, n) in enumerate(releases)})
    return s, nz.NewznabClient([nz.Indexer("one", s.url, "nzkey")])


@pytest.mark.parametrize("src,alt,expect", [
    (2160, "Movie.2020.1080p.WEB-DL-A", 1),  # 1080p: a 4K file's last resort
    (2160, "Movie.2020.2160p.WEB-DL-A", 1),
    (2160, "Movie.2020.720p.WEB-DL-A", 0),
    (1080, "Movie.2020.1080p.WEB-DL-A", 1),
    (1080, "Movie.2020.720p.WEB-DL-A", 0),
    (720, "Movie.2020.720p.WEB-DL-A", 1),
    (720, "Movie.2020.480p.DVDRip-A", 0),
    (480, "Movie.2020.720p.WEB-DL-A", 1),
    (1080, "Movie.2020.WEB-DL-NORES", 0),
    (1080, "Movie.2019.1080p.WEB-DL-A", 0),
    (1080, "Other.Movie.2020.1080p.WEB-DL-A", 0),
])
def test_resolution_floor(src, alt, expect):
    s, ix = idx((alt, make_nzb(["z@t"])))
    try:
        row = {"release_name": f"Movie.2020.{src}p.X-GRP", "title": "Movie", "year": 2020}
        assert q.score_restore(row, ix, frozenset(IDS))["count"] == expect
    finally:
        s.close()


def _saved_world(tmp_path, old):
    """One site that lists our own upload and another one with the ids ``old``; a client per restart."""
    s = FakeNewznab({"own": {"title": SAVED_ROW["release_name"], "nzb": make_nzb(sorted(IDS))},
                     "old": {"title": "Movie.2020.1080p.WEB-DL-A", "nzb": make_nzb(old)}})
    now = [1_700_000_000.0]
    return s, now, lambda: nz.NewznabClient(
        [nz.Indexer("one", s.url, "nzkey")], wall=lambda: now[0], grab_interval=0, min_interval=0,
        state_path=str(tmp_path / "nz.json"))


SAVED_ROW = {"release_name": "Movie.2020.1080p.X-GRP", "title": "Movie", "year": 2020}


@pytest.mark.parametrize("old,news,count,asked", [
    (["a@t"], {}, 1, 1),  # usable: the site is not asked again
    (sorted(IDS), {}, 0, 2),
    (sorted(IDS), {"new": {"title": "Movie.2020.1080p.WEB-DL-B", "nzb": make_nzb(["z@t"])}}, 1, 2)])
def test_a_saved_list_answers_for_days_but_is_no_no_until_the_site_is_asked(tmp_path, old, news, count, asked):
    s, now, client = _saved_world(tmp_path, old)
    with contextlib.closing(s):
        assert q.score_restore(SAVED_ROW, client(), frozenset(IDS))["count"] == (0 if news else count)
        assert len(s.queries) == 1
        now[0] += 5 * 86400
        s.releases.update(news)
        assert q.score_restore(SAVED_ROW, client(), frozenset(IDS))["count"] == count
        assert len(s.queries) == asked
        assert len(s.gets) == len(set(s.gets))  # nothing is downloaded twice


def test_a_saved_list_sends_one_qualify_to_the_site_once(tmp_path):
    s, now, client = _saved_world(tmp_path, sorted(IDS))
    with contextlib.closing(s):
        ident = q.identity(SAVED_ROW)
        q._search(client(), ident)
        now[0] += 5 * 86400
        ix = client()
        found = q._search(ix, ident, q._enough_for(SAVED_ROW, ident))
        assert found.saved and len(s.queries) == 1
        s.releases.clear()  # an empty answer is never kept, so only the flag stops a second round
        asked = []
        for _ in range(2):
            assert q.score_restore(SAVED_ROW, ix, frozenset(IDS), found=found)["count"] == 0
            asked.append(len(s.queries))
        assert asked[0] == asked[1] > 1


class _TwoSites:
    """``search_name`` as the client runs it: the second site is asked only while ``enough`` is false."""

    def __init__(self, one, two, struck=()):
        self.one, self.two, self.struck, self.asked = one, two, struck, 0

    def is_bad(self, rel):
        return rel.guid in self.struck

    def search_name(self, text, enough=None):
        self.asked = 1 if enough(self.one) else 2
        return self.one + self.two * (self.asked - 1)


def _untakeable(size, struck):
    """Site one lists our name in a way the exact step cannot take, and another release; site two has a good one."""
    name = SAVED_ROW["release_name"]
    bad, good = nz.Release(name, "g1", size, "one", 1080), nz.Release(name, "g2", 1040, "two", 1080)
    other = nz.Release("Movie.2020.1080p.WEB-DL-A", "o", 900, "one", 1080)
    return {**SAVED_ROW, "size": 1000}, bad, good, other, _TwoSites([bad, other], [good], struck)


UNTAKEABLE = pytest.mark.parametrize("size,struck", [(620, ()), (1000, ("g1",))])  # the size of another cut; an upload already struck


@UNTAKEABLE
def test_a_listing_of_our_name_that_cannot_be_taken_does_not_end_the_search_by_id_at_the_first_site(size, struck):
    row, bad, good, other, ix = _untakeable(size, struck)
    enough = q._enough_for(row, q.identity(row), ix)
    assert enough([good, other]) and not enough([bad, other])
    assert q._enough_for(row, q.identity(row))([bad, other]), "a search no exact step reads ends as before"


@UNTAKEABLE
def test_a_listing_of_our_name_that_cannot_be_taken_does_not_end_the_search_by_name_at_the_first_site(size, struck):
    row, bad, good, other, ix = _untakeable(size, struck)
    assert good in q._named_listings(ix, row["release_name"], 1000) and ix.asked == 2
    ix.one = [good]
    assert q._named_listings(ix, row["release_name"], 1000) == [good] and ix.asked == 1, "a good one still ends it"


def test_4k_source_tries_every_4k_alternative_before_1080p():
    # the 1080p name differs from ours and the 4K one shares it: resolution still wins
    s, ix = idx(("Movie.2020.1080p.WEB-DL-OTHER", make_nzb(["hd@t"])),
                ("Movie.2020.2160p.X-GRP", make_nzb(["uhd@t"])))
    try:
        row = {"release_name": "Movie.2020.2160p.X-GRP", "title": "Movie", "year": 2020}
        sc = q.score_restore(row, ix, frozenset(IDS), stop_at=1)
        assert sc["candidate"]["title"] == "Movie.2020.2160p.X-GRP"
        assert sc["best"] == 2160 and sc["downgrade"] is False
        assert "last resort" not in sc["note"]
    finally:
        s.close()


def test_4k_source_with_only_1080p_left_is_a_marked_downgrade():
    s, ix = idx(("Movie.2020.1080p.WEB-DL-A", make_nzb(["hd@t"])),
                ("Movie.2020.720p.WEB-DL-B", make_nzb(["sd@t"])))
    try:
        row = {"release_name": "Movie.2020.2160p.X-GRP", "title": "Movie", "year": 2020}
        sc = q.score_restore(row, ix, frozenset(IDS))
        assert sc["count"] == 1 and sc["best"] == 1080 and sc["below_floor"] == 1
        assert sc["downgrade"] is True and "1080p is the last resort" in sc["note"]
    finally:
        s.close()


def test_1080p_source_keeps_a_1080p_restore_path_before_4k():
    # a live rebuild can only cut the same picture size into the file a viewer plays
    s, ix = idx(("Movie.2020.2160p.WEB-DL-B", make_nzb(["uhd@t"])),
                ("Movie.2020.1080p.WEB-DL-A", make_nzb(["hd@t"])))
    try:
        row = {"release_name": "Movie.2020.1080p.X-GRP", "title": "Movie", "year": 2020}
        sc = q.score_restore(row, ix, frozenset(IDS), stop_at=1)
        assert sc["candidate"]["title"] == "Movie.2020.1080p.WEB-DL-A"
        assert sc["best"] == 1080 and sc["downgrade"] is False
    finally:
        s.close()


def test_1080p_source_with_only_4k_left_takes_it_and_is_no_downgrade():
    s, ix = idx(("Movie.2020.2160p.WEB-DL-B", make_nzb(["uhd@t"])),
                ("Movie.2020.720p.WEB-DL-C", make_nzb(["sd@t"])))
    try:
        row = {"release_name": "Movie.2020.1080p.X-GRP", "title": "Movie", "year": 2020}
        sc = q.score_restore(row, ix, frozenset(IDS), stop_at=1)
        assert sc["candidate"]["title"] == "Movie.2020.2160p.WEB-DL-B"
        assert sc["count"] == 1 and sc["downgrade"] is False and sc["below_floor"] == 1
    finally:
        s.close()


def test_nearest_first_order():
    def order(src):
        return sorted([480, 720, 1080, 2160], key=q._nearest_first(src))
    assert order(1080) == [1080, 2160, 720, 480]
    assert order(2160) == [2160, 1080, 720, 480]
    assert order(0) == [2160, 1080, 720, 480]  # an unknown source: highest first


def test_same_release_other_indexer_same_nzb_does_not_count_but_different_nzb_does():
    own = make_nzb(IDS)
    s1, ix1 = idx((REL, own))
    s2, ix2 = idx((REL, own))
    s3, ix3 = idx((REL, make_nzb(["other@t"])))
    try:
        both = nz.NewznabClient(ix1.indexers + ix2.indexers)
        row = {"release_name": REL, "title": "Movie", "year": 2020}
        assert q.score_restore(row, both, frozenset(IDS))["count"] == 0
        both = nz.NewznabClient(ix1.indexers + ix3.indexers)
        assert q.score_restore(row, both, frozenset(IDS))["count"] == 1
    finally:
        for s in (s1, s2, s3):
            s.close()


def test_duplicate_alternatives_on_two_indexers_count_once():
    n = make_nzb(["a@t"])
    s1, ix1 = idx((ALT, n))
    s2, ix2 = idx((ALT, n))
    try:
        both = nz.NewznabClient(ix1.indexers + ix2.indexers)
        row = {"release_name": REL, "title": "Movie", "year": 2020}
        assert q.score_restore(row, both, frozenset(IDS))["count"] == 1
    finally:
        s1.close()
        s2.close()


def test_max_gone_ends_the_tries_and_without_it_every_candidate_is_tried():
    s, ix = idx(*[(f"Movie.2020.1080p.WEB-DL-G{i}", make_nzb([f"g{i}@t"])) for i in range(5)])
    row = {"release_name": REL, "title": "Movie", "year": 2020}
    try:
        got = [q.score_restore(row, ix, frozenset(IDS), stop_at=1, verify=lambda raw: False, max_gone=n)
               for n in (2, None)]
        assert [r["why"]["articles gone"] for r in got] == [2, 5]
        assert not any(r["count"] or r["unsure"] for r in got)
    finally:
        s.close()


def test_tv_matches_episode_only():
    s, ix = idx(("Show.S01E02.1080p.WEB-A", make_nzb(["a@t"])),
                ("Show.S01E03.1080p.WEB-B", make_nzb(["b@t"])),
                ("Show.S01.1080p.WEB.PACK", make_nzb(["c@t"])))
    try:
        row = {"release_name": "Show.S01E02.1080p.BluRay-X", "title": "Show", "season": 1,
               "episode": 2}
        sc = q.score_restore(row, ix, frozenset(IDS))
        assert sc["count"] == 1 and sc["best"] == 1080
    finally:
        s.close()


def test_identity_parses_release_name():
    i = q.identity({"release_name": "The.Big.Movie.2019.1080p.BluRay-X"})
    assert (i["title"], i["year"]) == ("The Big Movie", 2019)
    i = q.identity({"release_name": "Some.Show.S03E11.720p.HDTV-X"})
    assert (i["title"], i["season"], i["episode"]) == ("Some Show", 3, 11)


def test_single_provider_qualifies_on_the_primary_alone(world):
    """TIERING_SINGLE_PROVIDER: stat_secondary is None, every STAT runs on the primary."""
    reader = am.WebDavReader(world.dav.url, "u", "p")
    importer = am.ImportClient(world.am.url, APIKEY, reader=reader, mount_path="/mnt/am",
                               poll_interval=0, sleep=lambda s: None)
    indexers = nz.NewznabClient([nz.Indexer("one", world.nz.url, "nzkey")])
    p = ns.Checker(world.prim.cfg())
    try:
        r = q.qualify(world.row, reader=reader, importer=importer, indexers=indexers,
                      stat_primary=p, stat_secondary=None, archive_dir=world.archive)
    finally:
        p.close()
    assert r.ok and r.reasons == []
    assert "stat_secondary" not in r.steps and r.steps["stat_primary"]["ok"]
    assert r.fields["restore_score"] == 1
    assert world.prim.stats == 45 and world.sec.stats == 0


def test_single_provider_still_fails_on_a_missing_primary_segment(world):
    world.prim.ids.discard(IDS[7])
    reader = am.WebDavReader(world.dav.url, "u", "p")
    importer = am.ImportClient(world.am.url, APIKEY, reader=reader, mount_path="/mnt/am",
                               poll_interval=0, sleep=lambda s: None)
    indexers = nz.NewznabClient([nz.Indexer("one", world.nz.url, "nzkey")])
    p = ns.Checker(world.prim.cfg())
    try:
        r = q.qualify(world.row, reader=reader, importer=importer, indexers=indexers,
                      stat_primary=p, stat_secondary=None, archive_dir=world.archive)
    finally:
        p.close()
    assert not r.ok and r.reasons == ["no_exact_nzb"] and world.am.uploads == []


def test_a_listing_tagged_with_the_movies_own_imdb_id_may_carry_a_nearby_year():
    """12-19 library scan: Terrifier is 2018 in Radarr and 2016 in every release name; Woman of the
    Hour 2024 and 2023. The indexer's imdb attribute says the listing is this movie."""
    ident = {"title": "Terrifier", "year": 2018, "season": None, "episode": None, "imdb_id": "tt4281724"}
    name = "Terrifier.2016.2160p.UHD.BluRay.REMUX.HDR10.HEVC.DTS-HD.MA.5.1-GRP"
    assert q._matches(name, ident, False, 4281724)
    assert not q._matches(name, ident, False, None)  # no id attribute: the year must be the row's
    assert not q._matches(name, ident, False, 1234567)  # another movie's id
    assert not q._matches(name, ident, True, 4281724)  # a listing no id filtered stays strict
    assert not q._matches(name, {**ident, "imdb_id": None}, False, 4281724)


def _bad_hash(world):
    bad = bytearray(world.content)
    bad[20_000:30_000] = b"\0" * 10_000
    world.dav.files[f"/movies/{REL}/{REL}.mkv"] = bytes(bad)


def test_failed_qualify_removes_its_import(world):
    _bad_hash(world)
    r = world.run()
    assert r.reasons == ["hash_mismatch"] and len(world.am.deleted) == 1
    assert world.am.deleted == [next(iter(world.am.jobs))]


def test_passing_qualify_keeps_its_import(world):
    assert world.run().ok and world.am.deleted == []


def test_failed_qualify_keeps_an_import_a_row_uses(world):
    _bad_hash(world)
    seen = []
    r = world.run(uses_path=lambda p: seen.append(p) or True)
    assert not r.ok and seen == [f"/movies/{REL}/{REL}.mkv"] and world.am.deleted == []


def test_audio_alike_counts_source_and_sound_tokens_only():
    from tiering.offload.qualify import audio_alike
    own = "Movie.2019.2160p.BluRay.REMUX.HEVC.TrueHD.Atmos.7.1-A"
    assert audio_alike("Movie 2019 1080p BluRay Remux AVC TrueHD Atmos 7.1-B", own) == 4
    assert audio_alike("Movie.2019.1080p.WEB-DL.DDP5.1.H264-C", own) == 0
    # a bare d, dd or dp inside a name (a group, a word) is no sound tag
    assert audio_alike("Movie d dd dp 2019 AMZN", "Movie 2019 d dd dp NF") == 0
    assert audio_alike("Show S01E01 AMZN WEB-DL DDP5.1", "Show S01E01 AMZN WEB-DL DDP5.1 Atmos") == 3


def test_one_info_line_gives_the_seconds_each_step_took(world, caplog):
    import logging
    with caplog.at_level(logging.INFO, logger="tiering.offload.qualify"):
        assert world.run().ok
        _bad_hash(world)
        assert not world.run().ok
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("qualify ")]
    assert len(lines) == 2
    assert all(f"{w} " in lines[0] for w in ("nzb", "import", "hash", "stat", "restore", "twin")) \
        and lines[0].endswith("s)") and "(ok," in lines[0]
    assert "!hash" in lines[1] and "hash_mismatch" in lines[1]


def test_stat_busy_is_not_tonight_and_not_an_outage(world, monkeypatch):
    monkeypatch.setattr(ns, "STAT_WAIT_S", 0.1)
    cfg = world.sec.cfg()
    held = [ns.take(cfg, priority=True) for _ in range(cfg.conns)]  # the whole budget is out
    try:
        r = world.run()
    finally:
        for c in held:
            ns.give(cfg, c, ok=False, priority=True)
    assert not r.ok and r.reasons == ["stat_unsure"]  # "_unsure": the runner retries it, no event or strike
    assert r.steps["stat_secondary"]["kind"] == "busy"


class _Has:
    """A provider for `stat_sample`: has every id but `gone`, remembers what it was asked."""

    def __init__(self, gone=()):
        self.gone, self.asked = set(gone), []

    def check_ids(self, ids):
        self.asked.append(list(ids))
        return {"total": len(ids), "missing": len(self.gone & set(ids))}


@pytest.mark.parametrize("total", [30, 50, 55, 99])  # 1.5 to 5 ids per sampled one
def test_stat_sample_reaches_the_end_of_the_file(tmp_path, total):
    """The first n ids only (30), or every 2nd up to the n-th (50): a candidate with its end gone
    read "ok" and was picked to rebuild from while a viewer waited."""
    ids = [f"e{i}@t" for i in range(total)]
    run = -(-total // 20)  # len/n rounded up: a run this long is always hit
    for _ in range(40):  # the start is random
        p = _Has(gone=ids[-run:])
        assert q.stat_sample(make_nzb(ids), [("primary", p)], str(tmp_path), n=20) == "missing"
        assert len(p.asked[0]) == 20 and len(set(p.asked[0])) == 20
    assert q.stat_sample(make_nzb(ids), [("primary", _Has())], str(tmp_path), n=20) == "ok"
    assert q.stat_sample(make_nzb(ids[:20]), [("primary", _Has(gone=ids[19:20]))], str(tmp_path), n=20) == "missing"
    assert os.listdir(tmp_path) == []


def test_stat_sample_disk_fault_is_unchecked(tmp_path):
    (tmp_path / "f").write_bytes(b"")  # a temp directory that cannot be made
    assert q.stat_sample(make_nzb(IDS), [("primary", _Has())], str(tmp_path / "f" / "x")) == "unchecked"


def test_stat_sample_asks_a_refused_provider_again(tmp_path):
    """One 502 at a login (the stream held the account's connections) silenced the provider for the
    whole promote: every later pick was "unchecked" and no release was found to rebuild from."""
    class Full(_Has):
        def check_ids(self, ids):
            if not self.asked:
                self.asked.append(None)
                raise ns.NntpUnavailable("auth", "greeting 502")
            return super().check_ids(ids)

    p, dead = Full(), {}
    assert q.stat_sample(make_nzb(IDS), [("primary", p)], str(tmp_path), dead) == "unchecked"
    assert q.stat_sample(make_nzb(IDS), [("primary", p)], str(tmp_path), dead) == "ok"


def test_an_nzb_taken_during_the_qualify_is_written_again(world, monkeypatch):
    """A qualify of over an hour outlives the stamp of its archived NZB, and the orphan cleanup of
    another row of the same upload removed the file the row was about to name."""
    score = q.score_with_packs

    def cleanup(*a, **k):
        for f in os.listdir(world.archive):
            if sha(world.nzb) in f:
                os.unlink(os.path.join(world.archive, f))
        return score(*a, **k)
    monkeypatch.setattr(q, "score_with_packs", cleanup)
    r = world.run()
    assert r.ok and os.path.exists(r.fields["nzb_path"])
    assert nz.read_archived(r.fields["nzb_path"]) == world.nzb


# the restore search runs beside the read of our own file (only where a PAR2 plan makes the read start)
def _beside_read(world, monkeypatch, read=None, plan=True):
    """Fake a PAR2 plan and our own read; `seen` tells whether the restore grab happened before the read ended."""
    import threading
    grabbed, seen = threading.Event(), {}
    real = nz.NewznabClient.fetch_nzb_ids

    def spy(self, rel):
        if rel.title == ALT:
            grabbed.set()
        return real(self, rel)
    monkeypatch.setattr(nz.NewznabClient, "fetch_nzb_ids", spy)
    monkeypatch.setattr(q, "par2_plan", lambda *a: {"kind": "par2"} if plan else (_ for _ in ()).throw(q.Par2Skip("none")))

    def hash_local(path, size, p, stop=None):
        seen["early"] = grabbed.wait(5)
        return read(stop) if read else (sha(world.content), "ok")
    monkeypatch.setattr(q, "hash_local_par2", hash_local)
    return seen


def test_a_failing_prescan_opener_does_not_change_the_verdict_and_is_called_once(world, monkeypatch):
    _beside_read(world, monkeypatch)
    calls = []
    r = world.run(row={**world.row, "prescan": lambda: calls.append(1) or 1 / 0})
    assert r.ok and calls == [1]


def test_restore_search_starts_before_the_own_read_ends(world, monkeypatch):
    seen = _beside_read(world, monkeypatch)
    r = world.run()
    assert r.ok and seen["early"] and r.fields["nzb_path2"] and r.steps["restore"]["count"] == 1


@pytest.mark.parametrize("extra,want", [({"season_wait": 1}, True), ({}, False)])
def test_a_demotes_early_restore_search_leaves_the_reserve_too(world, monkeypatch, extra, want):
    """The search beside the read runs in its own thread: a demote's carries the background flag there, a restore's never does."""
    import threading
    on, real = [], nz.NewznabClient.fetch_nzb_ids

    def spy(self, rel):
        if threading.current_thread().name == "restore-early":
            on.append(bool(getattr(self._bg, "on", False)))
        return real(self, rel)
    monkeypatch.setattr(nz.NewznabClient, "fetch_nzb_ids", spy)
    _beside_read(world, monkeypatch)
    assert world.run(row={**world.row, **extra}).ok
    assert on and set(on) == {want}


def test_hash_mismatch_with_an_early_search_leaves_no_restore_fields(world, monkeypatch):
    seen = _beside_read(world, monkeypatch, read=lambda stop: ("0" * 64, "mismatch"))
    r = world.run(full_read=False)
    assert seen["early"] and r.reasons == ["par2_unproven"] and "restore" not in r.steps
    assert not any(k in r.fields for k in ("restore_score", "restore_note", "nzb_path2"))
    assert len(os.listdir(world.archive)) == 1  # the primary's NZB only, no archived candidate


def test_indexer_error_in_the_early_search_is_restore_check_unsure(world, monkeypatch):
    _beside_read(world, monkeypatch)
    monkeypatch.setattr(q, "score_with_packs", lambda *a, **k: (_ for _ in ()).throw(nz.NewznabError("x")))
    r = world.run()
    assert r.reasons == ["restore_check_unsure"] and r.steps["restore"]["why"] == "indexers failed"


@pytest.mark.parametrize("early", ["error", "unsure"])
def test_a_search_that_failed_beside_the_read_is_asked_again_after_it(world, monkeypatch, early):
    _beside_read(world, monkeypatch)
    monkeypatch.setattr(q, "hash_local_par2", lambda path, size, p, stop=None: (sha(world.content), "ok"))
    real, calls = q.score_with_packs, []

    def score(*a, **k):
        calls.append(1)
        if len(calls) > 1:
            return real(*a, **k)
        if early == "error":
            raise nz.NewznabError("x")
        return {**real(*a, **{**k, "verify": lambda raw: None}), "count": 0, "unsure": True}
    monkeypatch.setattr(q, "score_with_packs", score)
    r = world.run()
    assert r.ok and len(calls) == 2 and r.fields["nzb_path2"]


def test_stop_during_the_read_leaves_no_thread(world, monkeypatch):
    import threading

    def read(stop):
        raise q.Stopping()
    _beside_read(world, monkeypatch, read=read)
    r = world.run(stop=lambda: False)
    assert r.reasons == ["stopped"] and not [t for t in threading.enumerate() if t.name == "restore-early"]


def test_a_row_without_a_par2_plan_does_not_search_early(world, monkeypatch):
    seen = _beside_read(world, monkeypatch, plan=False)
    monkeypatch.setattr(q, "hash_local_par2", lambda *a, **k: pytest.fail("no plan: no PAR2 read"))
    r = world.run()  # the full read; the restore step runs after it, as before
    assert r.ok and not seen


def test_the_search_beside_the_read_ends_before_the_torrent_is_asked(world, monkeypatch):
    import threading
    quit_ev, alive = threading.Event(), []
    t = threading.Thread(target=quit_ev.wait, args=(10,), daemon=True)

    def refused(*a, bg, **k):
        t.start()
        bg[:] = [t, quit_ev]
        return q.QualifyResult(False, ["no_exact_nzb"])

    def torrent_only(row, res, *a, **k):
        alive.append(t.is_alive())
        return res
    monkeypatch.setattr(q, "_qualify", refused)
    monkeypatch.setattr(q, "_torrent_only", torrent_only)
    assert world.run().reasons == ["no_exact_nzb"] and alive == [False]


def test_a_restore_search_that_runs_long_sends_the_row_back_not_the_worker_waiting(world, monkeypatch):
    """The search is a safety condition (no restore path, no offload) but the disk's worker waits for it only so long."""
    import threading
    import time as _t
    _beside_read(world, monkeypatch)
    monkeypatch.setattr(q, "RESTORE_WAIT_S", 0.3)
    monkeypatch.setattr(q, "hash_local_par2", lambda path, size, p, stop=None: (sha(world.content), "ok"))
    release = threading.Event()
    threading.Timer(4, release.set).start()
    monkeypatch.setattr(q, "score_with_packs", lambda *a, **k: release.wait(4) and None)
    t0 = _t.monotonic()
    r = world.run()
    assert _t.monotonic() - t0 < 2.5
    assert not r.ok and r.reasons == ["restore_check_unsure"] and r.steps["restore"]["why"] == "restore search slow"
    assert "restore_score" not in r.fields
    release.set()


@pytest.fixture
def kept(monkeypatch):
    store = {}
    monkeypatch.setattr(nz.NewznabClient, "kept_json", lambda self, k: store.get(k))
    monkeypatch.setattr(nz.NewznabClient, "keep_json", lambda self, k, v: store.__setitem__(k, v))
    return store


def _alt_checks(world, monkeypatch, store, mark=None):
    """How often the restore candidate's articles were asked for, with its kept mark set as `mark` says."""
    import time as _t
    alt = world.nz.releases["alt"]["nzb"]
    asked, real = [], q._stat_ok
    monkeypatch.setattr(q, "_stat_ok", lambda raw, *a, **k: asked.append(raw) or real(raw, *a, **k))
    key = q._stat_mark(alt, ns.Checker(world.prim.cfg()))
    if mark is not None:
        store[key] = {"t": _t.time() - mark[0], "total": mark[1]}
    r = world.run()
    return r, [a for a in asked if a == alt], store.get(key)


@pytest.mark.parametrize("age,total,asked", [(3600, 5, 0), (q.RESTORE_REUSE_S + 3600, 5, 1), (3600, 0, 1)])
def test_a_fresh_mark_of_a_restore_candidate_spares_its_full_check(world, monkeypatch, kept, age, total, asked):
    """Fresh: not asked again. Older than a mark counts elsewhere, or voided (total 0): asked."""
    r, calls, mark = _alt_checks(world, monkeypatch, kept, (age, total))
    assert r.ok and len(calls) >= asked and (asked == 0) == (len(calls) == 0)


def test_a_candidate_whose_full_check_finished_is_marked_for_the_next_night(world, monkeypatch, kept):
    r, calls, mark = _alt_checks(world, monkeypatch, kept)
    assert r.ok and calls and mark and mark["total"] == 5


def test_the_stat_rounds_of_a_qualify_carry_a_time_limit_scaled_by_articles(world, monkeypatch):
    seen, real = [], ns.check_ids
    monkeypatch.setattr(ns, "check_ids", lambda ids, pool, keep=100: seen.append(ns._LIM.__dict__.get("lim")) or real(ids, pool, keep))
    assert world.run().ok
    assert seen and all(x is not None and x.floor == q.STAT_ROUND_S and x.rate == q.STAT_RATE for x in seen)


def test_a_row_cut_three_times_is_named_in_the_log_once(world, monkeypatch, kept, caplog):
    import threading
    _beside_read(world, monkeypatch)
    monkeypatch.setattr(q, "RESTORE_WAIT_S", 0.2)
    monkeypatch.setattr(q, "STAT_RATE", 1e9)
    monkeypatch.setattr(q, "hash_local_par2", lambda path, size, p, stop=None: (sha(world.content), "ok"))
    release = threading.Event()
    threading.Timer(3, release.set).start()
    monkeypatch.setattr(q, "score_with_packs", lambda *a, **k: release.wait(3) and None)
    with caplog.at_level("WARNING"):
        for _ in range(4):
            assert world.run().reasons == ["restore_check_unsure"]
    msgs = [m for m in caplog.messages if "cut 3 times" in m]
    assert len(msgs) == 1 and "aaaaaaaa" in msgs[0]
    release.set()


def test_a_mark_older_than_six_hours_does_not_carry_a_dead_release(tmp_path, monkeypatch, kept):
    """The release was there 7 h ago; now its articles are gone. Nothing asks again after the row passes, so no pass on the mark."""
    import time as _t
    w = World(tmp_path, alt_live=False)
    try:
        alt = w.nz.releases["alt"]["nzb"]
        kept[q._stat_mark(alt, ns.Checker(w.prim.cfg()))] = {"t": _t.time() - 7 * 3600, "total": 5}
        r = w.run()
        assert not r.ok and r.reasons == ["no_restore_path"]
    finally:
        w.close()


def _slow_big_candidate(world, monkeypatch, seconds):
    """The restore candidate names 5000 articles and its full check takes `seconds`; the wait floor is 0.2 s, 2500 articles a second."""
    import time as _t
    alt = world.nz.releases["alt"]["nzb"]
    real_ids = q.nzb_segment_ids
    monkeypatch.setattr(q, "nzb_segment_ids", lambda raw: frozenset(f"big{i}@t" for i in range(5000)) if raw == alt else real_ids(raw))
    monkeypatch.setattr(q, "RESTORE_WAIT_S", 0.2)
    monkeypatch.setattr(q, "STAT_RATE", 2500.0)
    done = []

    def slow(raw, *a, **k):
        _t.sleep(seconds)
        done.append(ns._LIM.__dict__.get("stop"))
        return True
    monkeypatch.setattr(q, "_stat_ok", slow)
    return done


def test_the_wait_for_the_restore_search_scales_with_the_candidate_being_checked(world, monkeypatch, kept):
    _beside_read(world, monkeypatch)
    monkeypatch.setattr(q, "hash_local_par2", lambda path, size, p, stop=None: (sha(world.content), "ok"))
    done = _slow_big_candidate(world, monkeypatch, 1.0)  # 5000 articles / 2500 = 2 s of wait, not 0.2
    r = world.run()
    assert r.ok and done


def test_a_cut_search_ends_by_itself_and_keeps_its_mark_while_the_worker_goes_on(world, monkeypatch, kept):
    import threading
    import time as _t
    _beside_read(world, monkeypatch)
    monkeypatch.setattr(q, "hash_local_par2", lambda path, size, p, stop=None: (sha(world.content), "ok"))
    done = _slow_big_candidate(world, monkeypatch, 3.0)  # more than the 2 s of wait
    t0 = _t.monotonic()
    r = world.run()
    assert _t.monotonic() - t0 < 2.8 and r.reasons == ["restore_check_unsure"]  # the worker is free at once
    assert not kept or all(not (isinstance(v, dict) and v.get("total") == 5000) for v in kept.values())  # not yet
    end = _t.monotonic() + 6
    while _t.monotonic() < end and not done:
        _t.sleep(0.05)
    while _t.monotonic() < end and not any(isinstance(v, dict) and v.get("total") == 5000 for v in kept.values()):
        _t.sleep(0.05)
    assert done == [None]  # nothing told the running check to stop
    assert any(isinstance(v, dict) and v.get("total") == 5000 for v in kept.values())  # finished by itself, mark written
    assert not [t for t in threading.enumerate() if t.name == "restore-early"]


def test_the_retry_after_a_cut_search_passes_from_the_mark_without_a_second_full_round(world, monkeypatch, kept):
    import time as _t
    _beside_read(world, monkeypatch)
    monkeypatch.setattr(q, "hash_local_par2", lambda path, size, p, stop=None: (sha(world.content), "ok"))
    done = _slow_big_candidate(world, monkeypatch, 3.0)
    first = world.run()
    assert first.reasons == ["restore_check_unsure"]
    end = _t.monotonic() + 8
    while _t.monotonic() < end and not any(isinstance(v, dict) and v.get("total") == 5000 for v in kept.values()):
        _t.sleep(0.05)  # the cut check ends by itself
    second = world.run()
    assert second.ok and len(done) == 1  # the candidate's full check ran once in all
