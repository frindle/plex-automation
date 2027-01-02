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
    # refused; the only guess, so the row is the no-exact-NZB miss it was without guesses
    assert not r.ok and r.reasons == ["no_exact_nzb"]
    assert r.steps["hash"]["refuted"] == "hash_mismatch"
    assert r.steps["hash"]["via"] == "loose" and r.steps["hash"]["struck"] is True
    assert "restore_score" not in r.fields
    assert world.sec.stats == 0 and world.prim.stats == 40  # only the pre-import STAT ran


def test_other_size_remote_is_still_refused(world):
    setup_loose(world)
    world.dav.files[f"/movies/{REL}/{REL}.mkv"] = world.content + b"x"
    r = world.run()
    assert not r.ok and r.reasons == ["no_exact_nzb"]
    assert r.steps["hash"]["kind"] == "size" and r.steps["hash"]["refuted"] == "hash_mismatch"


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
    found = rels(("Other.Movie.2020.1080p.WEB-DL-GRP", 1_040_000),
                 ("Movie.2020.EXTENDED.1080p.BluRay-GRP", 1_040_000),
                 ("Movie.2020.GERMAN.1080p.BluRay-GRP", 1_040_000),
                 ("Movie.2019.1080p.BluRay-GRP", 1_040_000),
                 ("Movie.2020.1080p.BluRay.x264-GRP", 1_040_000))
    assert [r.guid for r in q._find_loose(found, REL, IDENT, LOCAL)] == ["g4"]


def test_loose_ranks_same_title_before_obfuscated_then_by_size():
    found = rels((OBF, 1_030_000), ("Movie.2020.1080p.BluRay.x264-GRP", 1_100_000),
                 ("Movie.2020.1080p.BluRay-GRP-Obfuscated", 1_035_000), (OBF + "1", 1_029_000))
    got = [r.guid for r in q._find_loose(found, REL, IDENT, LOCAL, limit=10)]
    # g2 is the release's own name plus a re-poster's tag: the exact path takes it, not the loose
    assert got == ["g1", "g0", "g3"]


def test_loose_is_capped():
    found = rels(*[(f"{OBF}{i:02d}", 1_030_000 + i) for i in range(20)])
    assert len(q._find_loose(found, REL, IDENT, LOCAL)) == q.LOOSE_GRABS == 2


class Wall:
    def __init__(self, t=1_700_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class Reads:
    """A bgreads.ReadCounter that always has a read left, and counts them."""
    n = 0

    def take(self):
        self.n += 1
        return True


def run_keeping_strikes(w, tmp_path, *, wall=None, reads=None, row=None, grab_budget=None,
                        indexers=None):
    """One qualify with an indexer client that keeps its strikes (and budgets) in a state
    file, as the runner's does, on the clock ``wall``."""
    from tiering.offload import altmount as am
    from tiering.offload import nntp_stat as ns
    reader = am.WebDavReader(w.dav.url, "u", "p")
    importer = am.ImportClient(w.am.url, APIKEY, reader=reader, mount_path="/mnt/am",
                               poll_interval=0, sleep=lambda s: None)
    kw = {"min_interval": 0, "grab_interval": 0, "wall": wall or Wall()}
    if grab_budget is not None:
        kw["grab_budget"] = grab_budget
    ix = nz.NewznabClient(indexers or [nz.Indexer("one", w.nz.url, "nzkey")],
                          state_path=str(tmp_path / "nz-state.json"), **kw)
    p, sc = ns.Checker(w.prim.cfg()), ns.Checker(w.sec.cfg())
    try:
        return q.qualify(row or w.row, reader=reader, importer=importer, indexers=ix,
                         stat_primary=p, stat_secondary=sc, archive_dir=w.archive, reads=reads)
    finally:
        p.close()
        sc.close()


def test_grabs_never_exceed_the_pool_when_all_candidates_are_wrong(tmp_path):
    w = World(tmp_path)
    try:
        w.nz.releases.pop("exact")
        for i in range(6):
            w.prim.ids.add(f"zz{i}@t")  # present on the provider, so the pre-import STAT passes
            w.nz.releases[f"o{i}"] = {"title": f"{OBF}{i}", "nzb": make_nzb([f"zz{i}@t"], seg_bytes=60_000),
                                      "size": rel_size(w) + i}
        bad = bytearray(w.content)
        bad[5] ^= 0xFF
        w.dav.files[f"/movies/{REL}/{REL}.mkv"] = bytes(bad)
        wall = Wall()
        for night in range(q.LOOSE_POOL):  # one wrong grab a night; the struck ones are skipped
            wall.t += DAY
            r = run_keeping_strikes(w, tmp_path, wall=wall)
            assert not r.ok and r.steps["hash"]["struck"] and len(w.nz.gets) == night + 1
            if night < q.LOOSE_POOL - 1:
                assert r.reasons == ["hash_mismatch"]
            else:  # the last guess of the pool: the row has no exact NZB, as before
                assert r.reasons == ["no_exact_nzb"]
                assert r.steps["hash"]["refuted"] == "hash_mismatch"
        for _ in range(3):  # then the pool is spent: no more grabs, a plain miss
            wall.t += DAY
            r = run_keeping_strikes(w, tmp_path, wall=wall)
            assert not r.ok and r.reasons == ["no_exact_nzb"]
        assert len(w.nz.gets) == q.LOOSE_POOL and len(set(w.nz.gets)) == q.LOOSE_POOL
    finally:
        w.close()


def test_unknown_size_listing_is_not_a_loose_candidate(world):
    setup_loose(world)
    world.nz.releases["loose"]["size"] = 0
    r = world.run()
    assert not r.ok and r.reasons == ["no_exact_nzb"]
    assert world.nz.gets == []


DAY = 86400.0


def loose_only(w, ratio=1.04, title=OBF, nzb=None):
    w.nz.releases.pop("exact")
    w.nz.releases["obf"] = {"title": title, "nzb": nzb or w.nzb, "size": rel_size(w, ratio)}


def nzb_like(w, prefix):
    """An NZB the size of the World's, with other message-ids: another upload."""
    from test_qualify import IDS
    ids = [f"{prefix}{i}@t" for i in range(len(IDS))]
    w.prim.ids.update(ids)  # a real upload: its articles are on the providers
    w.sec.ids.update(ids)
    return make_nzb(ids, seg_bytes=len(w.content) * 21 // 20 // len(IDS) + 1)


# blocker 1: a loose guess AltMount cannot import is struck

def test_loose_import_failure_is_struck_and_not_grabbed_again(tmp_path):
    w = World(tmp_path)
    try:
        loose_only(w)
        w.nz.releases["obf2"] = {"title": OBF + "2", "nzb": nzb_like(w, "o2"), "size": rel_size(w, 1.05)}
        w.am.fail = True  # a passworded set, no media file: AltMount gives up on them
        wall, reasons = Wall(), []
        r = run_keeping_strikes(w, tmp_path, wall=wall)
        assert r.reasons == ["import_failed"] and r.steps["import"]["struck"] is True
        wall.t += DAY  # the next guess; the last one: the row has no exact NZB, as before
        r = run_keeping_strikes(w, tmp_path, wall=wall)
        assert r.reasons == ["no_exact_nzb"] and r.steps["import"]["refuted"] == "import_failed"
        for _ in range(4):
            wall.t += DAY
            reasons.append(run_keeping_strikes(w, tmp_path, wall=wall).reasons)
        assert w.nz.gets == ["obf", "obf2"] and len(w.am.uploads) == 2
        assert reasons == [["no_exact_nzb"]] * 4
        wall.t += nz.BAD_TTL_S  # the marks lapse: AltMount may import them now
        run_keeping_strikes(w, tmp_path, wall=wall)
        assert w.nz.gets == ["obf", "obf2"] and len(w.am.uploads) == 3  # tried again, not downloaded again
    finally:
        w.close()


def test_altmount_trouble_strikes_nothing(tmp_path):
    """A wrong AltMount key, or an AltMount that does not answer, says nothing about the
    upload: the guess is not struck."""
    w = World(tmp_path)
    try:
        loose_only(w)
        w.am.key = "x" * 32
        r = run_keeping_strikes(w, tmp_path)
        assert r.reasons == ["import_failed"] and r.steps["import"]["error"] == "AltMountAuthError"
        assert "struck" not in r.steps["import"]
        w.am.close()
        r = run_keeping_strikes(w, tmp_path)
        assert r.reasons == ["import_unsure"] and "struck" not in r.steps["import"]
        assert w.nz.gets == ["obf"]
    finally:
        w.close()


def test_exact_listing_import_failure_is_not_struck(tmp_path):
    """AltMount-only evidence is not proof the release is bad: an exact listing whose import
    fails is tried again (the runner's two-night rule strikes it, not qualify)."""
    w = World(tmp_path)
    try:
        w.am.fail, w.am.fail_message = True, "archive is password protected"
        r = run_keeping_strikes(w, tmp_path)
        assert r.reasons == ["altmount_suspect"] and "struck" not in r.steps["import"]
        run_keeping_strikes(w, tmp_path)
        assert w.nz.gets == ["exact"] and len(w.am.uploads) == 2
    finally:
        w.close()


# blocker 2: struck guesses are dropped before the limit; a same-title guess needs our group

def test_struck_guesses_are_dropped_before_the_limit():
    found = rels((OBF + "0", 1_030_000), (OBF + "1", 1_031_000), (OBF + "2", 1_032_000))
    got = q._find_loose(found, REL, IDENT, LOCAL, is_bad=lambda r: r.guid in ("g0", "g1"))
    assert [r.guid for r in got] == ["g2"]
    # the pool still bounds what a row ever tries
    many = rels(*[(f"{OBF}{i:02d}", 1_030_000 + i) for i in range(10)])
    struck = {r.guid for r in many[:q.LOOSE_POOL]}
    assert q._find_loose(many, REL, IDENT, LOCAL, is_bad=lambda r: r.guid in struck) == []


def test_same_title_guess_needs_the_same_release_group():
    found = rels(("Movie.2020.1080p.WEB-DL-AAA", 1_030_000), ("Movie.2020.1080p.BluRay-BBB", 1_031_000),
                 (OBF, 1_045_000), ("Movie.2020.1080p.BluRay.x264-GRP", 1_100_000))
    assert [r.guid for r in q._find_loose(found, REL, IDENT, LOCAL, limit=10)] == ["g3", "g2"]
    # a name without a group takes the obfuscated ones, then (last tier) a listing of the same kind of source
    # (the WEB-DL, not the BluRay ones) at 1.00 to 1.12 times its size
    assert [r.guid for r in q._find_loose(found, "Movie.2020.1080p.WEB-DL", IDENT, LOCAL,
                                          limit=10)] == ["g2", "g0"]


def test_true_upload_is_not_shadowed_by_other_encodes(tmp_path):
    w = World(tmp_path)
    try:
        w.nz.releases.pop("exact")
        n = len(w.content)
        e1, e2 = nzb_like(w, "ea"), nzb_like(w, "eb")
        w.nz.releases["enc1"] = {"title": "Movie.2020.1080p.WEB-DL-AAA", "nzb": e1, "size": int(n * 1.03)}
        w.nz.releases["enc2"] = {"title": "Movie.2020.1080p.BluRay-BBB", "nzb": e2, "size": int(n * 1.05)}
        w.nz.releases["obf"] = {"title": OBF, "nzb": w.nzb, "size": int(n * 1.04)}  # the real one
        r = run_keeping_strikes(w, tmp_path)
        assert r.ok, r.reasons
        assert w.nz.gets[0] == "obf" and r.steps["nzb"]["via"] == "loose"
    finally:
        w.close()


def test_a_struck_guess_makes_room_for_the_next(tmp_path):
    """Two wrong same-size uploads rank first; once both are struck the third, the real one,
    is grabbed."""
    w = World(tmp_path)
    try:
        w.nz.releases.pop("exact")
        n = len(w.content)
        for i, ratio in enumerate((1.03, 1.031)):
            other = nzb_like(w, f"w{i}")
            w.nz.releases[f"w{i}"] = {"title": f"{OBF}{i}", "nzb": other, "size": int(n * ratio)}
            w.am.storage_by_nzb[other] = f"/mnt/am/movies/w{i}"
            w.dav.files[f"/movies/w{i}/w{i}.mkv"] = os.urandom(n)
        w.am.storage_by_nzb[w.nzb] = f"/mnt/am/movies/{REL}"
        w.nz.releases["real"] = {"title": OBF + "9", "nzb": w.nzb, "size": int(n * 1.06)}
        wall, out = Wall(), []
        for _ in range(3):
            wall.t += DAY
            out.append(run_keeping_strikes(w, tmp_path, wall=wall))
        assert [r.reasons for r in out[:2]] == [["hash_mismatch"]] * 2
        assert out[2].ok, out[2].reasons
        assert w.nz.gets[:3] == ["w0", "w1", "real"]  # then the restore step's grabs
    finally:
        w.close()


# blocker 3: another size is told by a HEAD, before the read budget, byte charge and reads

def test_size_refuted_loose_spends_no_read(tmp_path):
    w = World(tmp_path)
    try:
        loose_only(w)
        w.dav.files[f"/movies/{REL}/{REL}.mkv"] = w.content + b"x"  # another file
        reads = Reads()
        r = run_keeping_strikes(w, tmp_path, reads=reads)
        assert r.reasons == ["no_exact_nzb"] and r.steps["hash"]["kind"] == "size"
        assert r.steps["hash"]["refuted"] == "hash_mismatch"
        assert r.steps["hash"]["struck"] is True and r.steps["hash"]["via"] == "loose"
        assert (reads.n, r.read_bytes) == (0, 0)
        assert "sha256" not in r.fields and w.nz.queries and len([x for x in w.nz.queries if x["t"] != "search"]) == 1
    finally:
        w.close()


def test_size_refuted_exact_spends_no_read(tmp_path):
    w = World(tmp_path)
    try:
        w.dav.files[f"/movies/{REL}/{REL}.mkv"] = w.content[:-1]
        reads = Reads()
        r = run_keeping_strikes(w, tmp_path, reads=reads)
        assert r.reasons == ["hash_mismatch"] and r.steps["hash"]["kind"] == "size"
        assert r.steps["hash"]["struck"] is True and "via" not in r.steps["hash"]
        assert (r.steps["hash"]["remote_size"], r.steps["hash"]["local_size"]) == (
            len(w.content) - 1, len(w.content))
        assert (reads.n, r.read_bytes) == (0, 0)
    finally:
        w.close()


def test_a_refuted_guess_stays_struck_longer_than_a_week(tmp_path):
    w = World(tmp_path)
    try:
        loose_only(w)
        w.dav.files[f"/movies/{REL}/{REL}.mkv"] = w.content + b"x"
        wall = Wall()
        run_keeping_strikes(w, tmp_path, wall=wall)
        wall.t += nz.BAD_TTL_S + DAY  # past a plain strike's lifetime
        assert run_keeping_strikes(w, tmp_path, wall=wall).reasons == ["no_exact_nzb"]
        wall.t += q.LOOSE_REFUTED_TTL_S
        run_keeping_strikes(w, tmp_path, wall=wall)
        assert w.nz.gets == ["obf"] and len(w.am.uploads) == 2  # tried again, not downloaded again
    finally:
        w.close()


# blocker 4: a listing is exact when either way of cleaning names agrees

def test_ampersand_dropped_from_the_listing_is_still_exact():
    name = "Foo.&.Bar.2020.1080p.BluRay-GRP"
    listed = nz.Release("Foo.Bar.2020.1080p.BluRay-GRP", "g", 0, "i", 1080, "l")
    assert list(q._find_exact([listed], name)) == [listed]
    assert q._find_loose([nz.Release(listed.title, "g", 1_040_000, "i", 1080, "l")], name,
                         {"title": "Foo & Bar", "year": 2020}, LOCAL) == []


def test_ampersand_row_qualifies_end_to_end(tmp_path):
    w = World(tmp_path, alt_title="Foo.and.Bar.2020.1080p.WEB-DL-ALT")
    try:
        w.nz.releases["exact"]["title"] = "Foo.Bar.2020.1080p.BluRay-GRP"
        row = {**w.row, "release_name": "Foo.&.Bar.2020.1080p.BluRay-GRP", "title": "Foo & Bar"}
        r = w.run(row)
        assert r.ok, r.reasons
        assert "via" not in r.steps["nzb"] and w.nz.gets[0] == "exact"
    finally:
        w.close()


# blocker 5: what the title fallback finds is never a restore path or a twin; another show
# by its year or the indexer's attributes is no restore path either

EP = "Show.S02E05.1080p.WEB-GRP"
EP_ROW = {"release_name": EP, "title": "Show", "year": None, "tvdb_id": 99, "season": 2,
          "episode": 5}


def ep_world(tmp_path, alt_title="Show.2019.S02E05.1080p.WEB-X", alt_attrs=None):
    w = World(tmp_path, alt_title=alt_title)
    w.nz.releases["exact"]["title"] = EP
    if alt_attrs:
        w.nz.releases["alt"]["attrs"] = alt_attrs
    return w


def test_a_title_search_alone_is_no_reason_to_grab(tmp_path):
    """The indexer does not know the tvdbid: the fallback finds the episode and a same-named
    show of 2019. Step 5 cannot pass on such a find, so nothing is grabbed or read."""
    w = ep_world(tmp_path)
    try:
        w.nz.match = lambda qq: "tvdbid" not in qq  # a name search would find it: it must not be asked
        reads = Reads()
        r = run_keeping_strikes(w, tmp_path, row={**w.row, **EP_ROW}, reads=reads)
        assert not r.ok and r.reasons == ["no_exact_nzb"]
        assert r.steps["nzb"]["why"] == "found by a title search only"
        assert w.nz.gets == [] and w.am.uploads == [] and reads.n == 0
        assert not [qq for qq in w.nz.queries if qq.get("t") == "search"]
    finally:
        w.close()


def test_title_fallback_listing_is_never_the_restore_path(tmp_path):
    """Two indexers: one knows the tvdbid and lists the episode, the other does not and its
    title fallback finds a same-named show of 2019. That one must not become nzb_path2."""
    w = ep_world(tmp_path, alt_title=None)
    other = FakeNewznab({"reboot": {"title": "Show.2019.S02E05.1080p.WEB-X",
                                    "nzb": make_nzb([f"alt{i}@t" for i in range(5)])}})
    try:
        w.nz.match = lambda qq: "tvdbid" in qq
        other.match = lambda qq: "tvdbid" not in qq
        ixs = [nz.Indexer("one", w.nz.url, "nzkey"), nz.Indexer("two", other.url, "nzkey")]
        r = run_keeping_strikes(w, tmp_path, row={**w.row, **EP_ROW}, indexers=ixs)
        assert not r.ok and r.reasons == ["no_restore_path"], r.reasons
        assert other.gets == [] and r.fields.get("nzb_path2") is None
    finally:
        other.close()
        w.close()


def test_title_fallback_listing_is_never_a_twin(tmp_path):
    class Ix:
        grabs = []

        def fetch_nzb_ids(self, rel):
            self.grabs.append(rel.guid)
            return frozenset(), b""

    lib = tmp_path / "lib.mkv"
    lib.write_bytes(b"x" * 1000)
    ix = Ix()
    listed = nz.Release(REL, "t", 1040, "i", 1080, "l", fallback=True)
    assert q.find_twin([listed], REL, frozenset(), str(lib), indexers=ix, importer=None,
                       reader=None, verify=lambda raw: True) is None
    assert ix.grabs == []


def test_the_import_of_an_identical_upload_waits_for_whoever_watches(tmp_path, monkeypatch):
    log = []
    monkeypatch.setattr(q.pacing, "give_way", lambda: log.append("way"))
    monkeypatch.setattr(q, "nzb_problem", lambda raw, size: None)

    class Any:
        def fetch_nzb_ids(self, rel):
            return frozenset(["other@t"]), make_nzb(["other@t"])

        def import_nzb(self, raw, name, want_size):
            log.append("import")
            return "/r/other.mkv"

        def size(self, path):
            return 1000
    lib = tmp_path / "lib.mkv"
    lib.write_bytes(b"x" * 1000)
    got = q.find_twin([nz.Release(REL, "t", 1040, "i", 1080, "l")], REL, frozenset(), str(lib), indexers=Any(),
                      importer=Any(), reader=Any(), verify=lambda raw: True, same=lambda path: True)
    assert got["remote_path"] == "/r/other.mkv" and log == ["way", "import"]


def test_year_prefixed_show_is_no_restore_path_without_a_tvdb_id(tmp_path):
    """No tvdb id: the search is by title, and "Show.2019.S02E05" passes the title check. A
    row without a year takes no year-prefixed listing as its restore path."""
    w = ep_world(tmp_path)
    try:
        row = {**w.row, **EP_ROW, "tvdb_id": None}
        r = w.run(row)
        assert not r.ok and r.reasons == ["no_restore_path"], r.reasons
        assert "alt" not in w.nz.gets
        r = w.run({**row, "year": 2019})  # the row's own year: that listing may be it
        assert r.ok, r.reasons
    finally:
        w.close()


@pytest.mark.parametrize("attrs", [{"tvdbid": "77"}, {"season": "S03"}, {"episode": "6"}])
def test_indexer_attributes_of_another_episode_rule_a_listing_out(tmp_path, attrs):
    w = ep_world(tmp_path, alt_title="Show.S02E05.1080p.WEB-ALT", alt_attrs=attrs)
    try:
        r = w.run({**w.row, **EP_ROW})
        assert not r.ok and r.reasons == ["no_restore_path"], r.reasons
        assert "alt" not in w.nz.gets
    finally:
        w.close()


def test_indexer_attributes_of_this_episode_are_fine(tmp_path):
    w = ep_world(tmp_path, alt_title="Show.S02E05.1080p.WEB-ALT",
                 alt_attrs={"tvdbid": "99", "season": "2", "episode": "05"})
    try:
        r = w.run({**w.row, **EP_ROW})
        assert r.ok, r.reasons
    finally:
        w.close()


def test_restore_drops_fallback_and_other_show_listings():
    class Ix:
        def __init__(self):
            self.grabs = []

        def fetch_nzb_ids(self, rel):
            self.grabs.append(rel.guid)
            return frozenset({f"{rel.guid}@x"}), b"<nzb/>"

        def is_bad(self, rel):
            return False

    row = {"release_name": EP, "title": "Show", "tvdb_id": 99, "season": 2, "episode": 5}
    found = [nz.Release("Show.S02E05.1080p.WEB-A", "fb", 0, "i", 1080, "l", fallback=True),
             nz.Release("Show.S02E05.1080p.WEB-B", "other", 0, "i", 1080, "l", tvdbid=77),
             nz.Release("Show.S02E05.1080p.WEB-C", "ok", 0, "i", 1080, "l", tvdbid=99)]
    ix = Ix()
    sc = q.score_restore(row, ix, frozenset({"own@x"}), found=found)
    assert sc["count"] == 1 and sc["candidate"]["title"].endswith("WEB-C")
    assert ix.grabs == ["ok"]
    assert sc["why"]["found by a title search only"] == 1
    assert sc["why"]["another show by its year or the indexer's attributes"] == 1


# attack: a spent grab budget on a loose-only row is unsure (a guess not grabbed proves nothing), never a miss

def test_spent_grab_budget_on_a_loose_only_row_is_unsure_not_a_seven_day_miss(tmp_path):
    w = World(tmp_path)
    try:
        loose_only(w)
        r = run_keeping_strikes(w, tmp_path, grab_budget=0)
        assert r.reasons == ["nzb_unsure"], (r.reasons, r.steps.get("nzb"))
        assert r.steps["nzb"]["why"] == "grab_budget"
        assert w.nz.gets == []
    finally:
        w.close()


def test_partial_search_with_only_loose_guesses_stays_unsure(tmp_path):
    """An indexer that did not answer may list the exact NZB: that stays "try later"."""
    w = World(tmp_path)
    down = FakeNewznab({})
    try:
        loose_only(w)
        down.fail = True
        ixs = [nz.Indexer("one", w.nz.url, "nzkey"), nz.Indexer("two", down.url, "nzkey")]
        r = run_keeping_strikes(w, tmp_path, grab_budget=0, indexers=ixs)
        assert r.reasons == ["nzb_unsure"]
    finally:
        down.close()
        w.close()


# attack: the nightly cost of a row whose guesses are all wrong, through the real runner

def drive_nights(tmp_path, monkeypatch, loose_on, nights=15):
    """The runner's _demote_one over ``nights`` nights, with the real qualify against the
    fakes and a kept indexer state on the same clock. Every loose upload is another file."""
    from test_runner_contract import Rig
    from tiering.offload import state as st
    wd = tmp_path / "w"
    wd.mkdir(parents=True)
    w = World(wd)
    rig = Rig(tmp_path, monkeypatch)
    try:
        w.nz.releases.pop("exact")
        for i in range(2):
            w.nz.releases[f"o{i}"] = {"title": f"{OBF}{i}", "nzb": w.nzb,
                                      "size": int(len(w.content) * 1.04) + i}
        bad = bytearray(w.content)
        bad[5] ^= 0xFF
        w.dav.files[f"/movies/{REL}/{REL}.mkv"] = bytes(bad)
        if not loose_on:
            monkeypatch.setattr(q, "_find_loose", lambda *a, **k: [])
        row = {"id": "f" * 16, "state": "whole", "lib_path": str(w.lib), "release_name": REL,
               "size": len(w.content), "sha256": "x"}
        st.upsert(rig.db, row)
        base = rig.clock()
        wall = Wall(base)
        log, read = [], [0]

        def qual(r):
            res = run_keeping_strikes(w, wd, wall=wall, row={
                **w.row, **{k: v for k, v in r.items() if v is not None}, "lib_path": str(w.lib)})
            log.append(res.reasons)
            read[0] += res.read_bytes
            return res
        rig.deps.qualify = qual
        rig.runner.disk[row["id"]] = str(w.lib)
        rig.runner.durations[row["id"]] = 2 * 3600 * 1000
        for d in range(nights):
            wall.t = base + d * DAY
            rig.runner._demote_one(rig.db, row["id"], base + d * DAY)
        return {"qualifies": len(log), "searches": len(w.nz.queries), "grabs": len(w.nz.gets),
                "imports": len(w.am.uploads), "read": read[0], "log": log}
    finally:
        rig.close()
        w.close()


def test_nightly_cost_of_a_row_whose_guesses_are_all_wrong(tmp_path, monkeypatch):
    before = drive_nights(tmp_path / "a", monkeypatch, loose_on=False)
    monkeypatch.undo()
    after = drive_nights(tmp_path / "b", monkeypatch, loose_on=True)
    assert before["grabs"] == 0 and before["qualifies"] == 3, before
    # each guess is grabbed, imported and read once; the last refuted one leaves the row
    # the weekly miss it was without guesses
    assert (after["grabs"], after["imports"]) == (2, 2), after
    assert after["qualifies"] <= before["qualifies"], after
    assert after["searches"] <= before["searches"], after
    assert after["log"] == [["hash_mismatch"]] + [["no_exact_nzb"]] * (after["qualifies"] - 1), after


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
