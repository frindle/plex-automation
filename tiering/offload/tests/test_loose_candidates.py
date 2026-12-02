"""Qualify considers a few listings that are not named like the local release, and proves
identity exactly as before. The name is a candidate filter; the byte compare is the proof."""
import os

import pytest

from fakes_intake import APIKEY, FakeNewznab, make_nzb
from test_qualify import REL, World
from tiering.offload import newznab as nz
from tiering.offload import qualify as q

OBF = "a1b2c3d4e5f60718293a4b5c6d7e8f90"  # an obfuscated upload name


def rel_size(w, ratio=1.04):
    return int(len(w.content) * ratio)


def setup_loose(w, title=OBF, ratio=1.04, **extra):
    """The exact listing is gone; a differently named one, near the file's size, remains."""
    w.nz.releases.pop("exact")
    w.nz.releases["loose"] = {"title": title, "nzb": w.nzb, "size": rel_size(w, ratio), **extra}


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.close()


def test_obfuscated_name_with_identical_bytes_now_passes(world):
    setup_loose(world)
    r = world.run()
    assert r.ok, r.reasons
    assert r.steps["nzb"]["via"] == "loose"
    assert world.nz.gets[0] == "loose"


def test_obfuscated_name_fails_before_loose_candidates_exist(world, monkeypatch):
    # the regression: with the loose pass off, this row is no_exact_nzb as it was
    setup_loose(world)
    monkeypatch.setattr(q, "_find_loose", lambda *a, **k: [])
    r = world.run()
    assert not r.ok and r.reasons == ["no_exact_nzb"]
    assert world.am.uploads == []


def test_same_size_different_bytes_is_still_refused(world):
    setup_loose(world)
    bad = bytearray(world.content)
    bad[10_000:10_016] = os.urandom(16)  # same size, other bytes
    world.dav.files[f"/movies/{REL}/{REL}.mkv"] = bytes(bad)
    r = world.run()
    assert not r.ok and r.reasons == ["hash_mismatch"]
    assert r.steps["hash"]["via"] == "loose" and r.steps["hash"]["struck"] is True
    assert "restore_score" not in r.fields
    assert world.sec.stats == 0 and world.prim.stats == 0


def test_other_size_remote_is_still_refused(world):
    setup_loose(world)
    world.dav.files[f"/movies/{REL}/{REL}.mkv"] = world.content + b"x"
    r = world.run()
    assert not r.ok and r.reasons == ["hash_mismatch"]
    assert r.steps["hash"]["kind"] == "size"


def test_exact_listing_wins_and_no_loose_grab(world):
    world.nz.releases["obf"] = {"title": OBF, "nzb": world.nzb, "size": rel_size(world)}
    r = world.run()
    assert r.ok and "via" not in r.steps["nzb"]
    assert world.nz.gets[0] == "exact" and "obf" not in world.nz.gets


def test_apostrophe_and_ampersand_names_match_exactly():
    name = "Dont.Stop.Rock.and.Roll.2020.1080p.BluRay-GRP"
    listed = nz.Release("Don't.Stop.Rock.&.Roll.2020.1080p.BluRay-GRP", "g", 0, "i", 1080, "l")
    assert list(q._find_exact([listed], name)) == [listed]


def rels(*specs):
    return [nz.Release(t, f"g{i}", s, "i", 1080, "l") for i, (t, s) in enumerate(specs)]


IDENT = {"title": "Movie", "year": 2020, "season": None, "episode": None}
LOCAL = 1_000_000


def test_loose_needs_known_sizes():
    found = rels((OBF, 0), (OBF + "9", 1_040_000))
    assert [r.guid for r in q._find_loose(found, REL, IDENT, LOCAL)] == ["g1"]
    assert q._find_loose(found, REL, IDENT, None) == []


def test_loose_size_band():
    found = rels((OBF, 980_000), (OBF + "1", 1_160_000), (OBF + "2", 990_000),
                 (OBF + "3", 1_150_000))
    got = {r.guid for r in q._find_loose(found, REL, IDENT, LOCAL, limit=10)}
    assert got == {"g2", "g3"}


def test_loose_rejects_other_readable_names_and_other_cuts():
    found = rels(("Other.Movie.2020.1080p.WEB-DL-X", 1_040_000),
                 ("Movie.2020.EXTENDED.1080p.BluRay-X", 1_040_000),
                 ("Movie.2020.GERMAN.1080p.BluRay-X", 1_040_000),
                 ("Movie.2019.1080p.BluRay-X", 1_040_000),
                 ("Movie.2020.1080p.WEB-DL-X", 1_040_000))
    assert [r.guid for r in q._find_loose(found, REL, IDENT, LOCAL)] == ["g4"]


def test_loose_ranks_same_title_before_obfuscated_then_by_size():
    found = rels((OBF, 1_030_000), ("Movie.2020.1080p.WEB-DL-X", 1_100_000),
                 ("Movie.2020.1080p.WEB-DL-Y", 1_035_000), (OBF + "1", 1_029_000))
    got = [r.guid for r in q._find_loose(found, REL, IDENT, LOCAL, limit=10)]
    assert got == ["g2", "g1", "g0", "g3"]


def test_loose_is_capped():
    found = rels(*[(f"{OBF}{i:02d}", 1_030_000 + i) for i in range(20)])
    assert len(q._find_loose(found, REL, IDENT, LOCAL)) == q.LOOSE_GRABS == 2


def run_keeping_strikes(w, tmp_path):
    from tiering.offload import altmount as am
    from tiering.offload import nntp_stat as ns
    reader = am.WebDavReader(w.dav.url, "u", "p")
    importer = am.ImportClient(w.am.url, APIKEY, reader=reader, mount_path="/mnt/am",
                               poll_interval=0, sleep=lambda s: None)
    ix = nz.NewznabClient([nz.Indexer("one", w.nz.url, "nzkey")],
                          state_path=str(tmp_path / "nz-state.json"))
    p, sc = ns.Checker(w.prim.cfg()), ns.Checker(w.sec.cfg())
    try:
        return q.qualify(w.row, reader=reader, importer=importer, indexers=ix,
                         stat_primary=p, stat_secondary=sc, archive_dir=w.archive)
    finally:
        p.close()
        sc.close()


def test_grabs_never_exceed_cap_when_all_candidates_are_wrong(tmp_path):
    w = World(tmp_path)
    try:
        w.nz.releases.pop("exact")
        for i in range(6):
            w.nz.releases[f"o{i}"] = {"title": f"{OBF}{i}", "nzb": make_nzb([f"zz{i}@t"], seg_bytes=60_000),
                                      "size": rel_size(w) + i}
        bad = bytearray(w.content)
        bad[5] ^= 0xFF
        w.dav.files[f"/movies/{REL}/{REL}.mkv"] = bytes(bad)
        r = run_keeping_strikes(w, tmp_path)
        assert not r.ok and r.reasons == ["hash_mismatch"]
        assert len(w.nz.gets) == 1  # one wrong grab tonight
        r = run_keeping_strikes(w, tmp_path)  # tomorrow: the struck one is skipped
        assert len(w.nz.gets) == 2 and r.reasons == ["hash_mismatch"]
        r = run_keeping_strikes(w, tmp_path)  # then the cap is spent: no more grabs
        assert len(w.nz.gets) == 2
        assert not r.ok and r.reasons == ["nzb_unsure"]
    finally:
        w.close()


def test_unknown_size_listing_is_not_a_loose_candidate(world):
    setup_loose(world)
    world.nz.releases["loose"]["size"] = 0
    r = world.run()
    assert not r.ok and r.reasons == ["no_exact_nzb"]
    assert world.nz.gets == []


# episode search fallback

def client(server):
    return nz.NewznabClient([nz.Indexer("one", server.url, "nzkey")])


def test_episode_search_falls_back_to_title_when_tvdbid_finds_nothing():
    s = FakeNewznab({"g1": {"title": "Show.S02E05.1080p.WEB-X", "nzb": make_nzb(["a@x"])}})
    s.match = lambda qq: "tvdbid" not in qq
    try:
        got = client(s).search(title="Show", tvdb_id=99, season=2, episode=5)
    finally:
        s.close()
    assert [r.title for r in got] == ["Show.S02E05.1080p.WEB-X"]
    assert len(s.queries) == 2 and "q" not in s.queries[0]
    assert s.queries[1]["q"] == "Show" and "tvdbid" not in s.queries[1]
    assert (s.queries[1]["season"], s.queries[1]["ep"]) == ("2", "5")


def test_episode_search_does_not_repeat_when_tvdbid_finds_releases():
    s = FakeNewznab({"g1": {"title": "Show.S02E05.1080p.WEB-X", "nzb": make_nzb(["a@x"])}})
    try:
        client(s).search(title="Show", tvdb_id=99, season=2, episode=5)
    finally:
        s.close()
    assert len(s.queries) == 1


def test_episode_search_without_title_or_episode_has_no_fallback():
    s = FakeNewznab({})
    try:
        client(s).search(tvdb_id=99, season=2, episode=5)
        client(s).search(title="Show", tvdb_id=99)
    finally:
        s.close()
    assert len(s.queries) == 2
