"""A listing whose upload fails the hash compare is struck, so the next qualify takes the
next exact listing instead of grabbing and reading the same bad upload every night.

Seen live: a 20 GB try row failed qualify twice in one night with the same hash_mismatch
(the remote copy matched L for 99.2%, then one chunk came back the same wrong bytes on every
read), and nothing stopped the runner from grabbing that listing again the next night."""
import pytest

from fakes_intake import APIKEY, make_nzb
from test_qualify import IDS, REL, World
from tiering.offload import altmount as am
from tiering.offload import newznab as nz
from tiering.offload import nntp_stat as ns
from tiering.offload import qualify as q
from tiering.offload import usenet_read as ur

BAD_IDS = [f"b{i}@t" for i in range(len(IDS))]


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.close()


def _bad_first(w):
    """Two exact listings: "bad" (listed first) lands on a copy with one wrong byte run,
    "exact" on L's bytes."""
    nzb = make_nzb(BAD_IDS, name="bad", seg_bytes=len(w.content) * 21 // 20 // len(BAD_IDS) + 1)
    w.nz.releases = {"bad": {"title": REL, "nzb": nzb}, **w.nz.releases}
    w.am.storage_by_nzb[nzb] = f"/mnt/am/movies/{REL}-bad"
    wrong = bytearray(w.content)
    wrong[30_000:30_100] = b"\1" * 100
    w.dav.files[f"/movies/{REL}-bad/{REL}.mkv"] = bytes(wrong)
    w.prim.ids.update(BAD_IDS)
    w.sec.ids.update(BAD_IDS)


def _run(w, indexers, row=None):
    reader = am.WebDavReader(w.dav.url, "u", "p")
    importer = am.ImportClient(w.am.url, APIKEY, reader=reader, mount_path="/mnt/am",
                               poll_interval=0, sleep=lambda s: None)
    p, s = ns.Checker(w.prim.cfg()), ns.Checker(w.sec.cfg())
    try:
        return q.qualify(row or w.row, reader=reader, importer=importer, indexers=indexers,
                         stat_primary=p, stat_secondary=s, archive_dir=w.archive)
    finally:
        p.close()
        s.close()


def test_a_mismatch_strikes_the_grabbed_listing_and_the_next_qualify_takes_the_next(world):
    _bad_first(world)
    c = nz.NewznabClient([nz.Indexer("one", world.nz.url, "nzkey")])
    r = _run(world, c)
    assert r.reasons == ["hash_mismatch"]
    assert r.steps["hash"]["struck"] is True and r.steps["hash"]["kind"] == "mismatch"
    assert world.nz.gets == ["bad"]
    assert c.is_bad(nz.Release(REL, "bad", 0, "one", 1080, "x"))

    r = _run(world, c)  # the next night
    assert r.ok, r.steps
    assert world.nz.gets.count("bad") == 1  # the struck listing is never grabbed again
    assert "exact" in world.nz.gets


def test_a_size_mismatch_strikes_too(world):
    world.dav.files[f"/movies/{REL}/{REL}.mkv"] = world.content + b"x"
    seen = []
    orig = nz.NewznabClient.strike
    nz.NewznabClient.strike = lambda self, rel: (seen.append(rel.guid), orig(self, rel))[1]
    try:
        r = world.run()
    finally:
        nz.NewznabClient.strike = orig
    assert r.reasons == ["hash_mismatch"] and r.steps["hash"]["kind"] == "size"
    assert seen == ["exact"] and r.steps["hash"]["struck"] is True


def test_a_reused_archived_nzb_strikes_nothing(world, tmp_path):
    path = nz.archive_nzb(world.nzb, str(tmp_path / "old"), REL)
    bad = bytearray(world.content)
    bad[20_000:20_100] = b"\1" * 100
    world.dav.files[f"/movies/{REL}/{REL}.mkv"] = bytes(bad)
    seen = []
    orig = nz.NewznabClient.strike
    nz.NewznabClient.strike = lambda self, rel: (seen.append(rel.guid), orig(self, rel))[1]
    try:
        r = world.run({**world.row, "nzb_path": path})
    finally:
        nz.NewznabClient.strike = orig
    assert r.reasons == ["hash_mismatch"]
    assert seen == [] and "struck" not in r.steps["hash"]


def test_unsure_hash_results_strike_nothing(world, monkeypatch):
    seen = []
    monkeypatch.setattr(nz.NewznabClient, "strike", lambda self, rel: seen.append(rel.guid))
    monkeypatch.setattr(q, "compare_remote", lambda *a, **k: {
        "result": "unstable", "chunks": 1, "rereads": 2, "fixed": 0, "first_bad": 0,
        "zero_filled": False, "remote_size": 1, "local_size": 1, "read_faults": 0,
        "usenet": None, "usenet_why": None})
    r = world.run()
    assert r.reasons == ["hash_unsure"] and seen == []


def test_the_reason_the_upload_could_not_tell_is_kept(world, monkeypatch):
    bad = bytearray(world.content)
    bad[20_000:20_100] = b"\1" * 100
    world.dav.files[f"/movies/{REL}/{REL}.mkv"] = bytes(bad)

    def no(self, off, n):
        raise ur.CannotTell("article not on the provider")
    monkeypatch.setattr(ur.UsenetFile, "read", no)
    r = world.run()
    assert r.reasons == ["hash_mismatch"]
    assert r.steps["hash"]["usenet_why"] == "article not on the provider"
