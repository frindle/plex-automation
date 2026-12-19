"""offload.born_batch: release filters and order, the state file, limits and privacy. Radarr, the
fetch and born itself are fakes; the tiering `files` table is an in-memory sqlite."""
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", ".."))

import pytest  # noqa: E402

import test_substitute_real_path as RP  # noqa: E402

# imported inside the fixture: a module-level import would leave offload.* loaded for the tests
# that expect a fresh import (test_runner)
_forget_lazy_imports = RP._forget_lazy_imports
bb = None

MARK = "SECRETMARK"


def q(name, res):
    return {"quality": {"quality": {"name": name, "resolution": res}}}


def rel(n, score=0, size=1, name="Remux-2160p", res=2160, proto="usenet", title="Movie.2160p.Remux", cf=()):
    return {"protocol": proto, "quality": q(name, res)["quality"], "title": title, "customFormatScore": score,
            "size": size, "downloadUrl": f"http://x/{MARK}/{n}", "releaseGroup": "G",
            "customFormats": [{"name": x} for x in cf]}


class Radarr:
    def __init__(self, movies, releases=None, dr="", mi=None):
        self.movies, self.releases, self.dr, self.mi = movies, releases or {}, dr, mi or {}
        self.searched = []

    def get(self, path, **kw):
        if path == "/api/v3/movie":
            return self.movies
        if path.startswith("/api/v3/moviefile/"):
            fid = int(path.rsplit("/", 1)[1])
            for m in self.movies:
                if m["movieFile"]["id"] == fid:
                    return {**m["movieFile"], "mediaInfo": {"videoDynamicRangeType": self.dr, **self.mi}}
        assert path == "/api/v3/release"
        self.searched.append(kw["movieId"])
        return self.releases.get(kw["movieId"], [])


def movie(id, size, name="Bluray-2160p", res=2160):
    return {"id": id, "title": MARK, "hasFile": True,
            "movieFile": {"id": id * 10, "path": f"/movies/{MARK}/{id}.mkv", "size": size,
                          **q(name, res)}}


@pytest.fixture
def world(tmp_path, monkeypatch, _forget_lazy_imports):
    global bb
    from offload import born_batch as bb
    monkeypatch.setattr(bb.tempfile, "gettempdir", lambda: str(tmp_path))
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE files (id TEXT, lib_path TEXT, state TEXT)")

    class W:
        pass
    w = W()
    w.db, w.tmp, w.calls, w.rc = db, tmp_path, [], {}
    w.state = str(tmp_path / "s.json")
    w.nzbs = {}
    w.env = {"TIERING_DB": str(tmp_path / "t.db")}

    def row(mid, state="offloaded"):
        db.execute("INSERT INTO files VALUES (?,?,?)", (f"row{mid}", f"/movies/{MARK}/{mid}.mkv", state))
    w.row = row

    def fetch(url):
        w.fetched.append(url)
        return w.nzbs.get(url.rsplit("/", 1)[1], b"GOOD")
    w.fetched = []
    w.fetch = fetch

    def run_born(argv):
        w.calls.append(argv)
        w.sidecar = json.load(open(argv[argv.index("--release-json") + 1]))
        w.had_nzb = os.path.exists(argv[1])
        mid = int(argv[argv.index("--movie-id") + 1])
        return w.rc.get(mid, 0)
    w.run_born = run_born

    def go(radarr, *a, **kw):
        kw.setdefault("clock", lambda: 0)
        return bb.main(["--state", w.state, *a], env=w.env, radarrs=[radarr], db=db, fetch=w.fetch,
                       run_born=run_born, **kw)
    w.go = go
    w.st = lambda: json.load(open(w.state))
    monkeypatch.setattr(bb.born, "reject", lambda raw: "bad" if raw == b"BAD" else None)
    return w


def test_filters_and_best_score(world):
    r = Radarr([movie(1, 5)], {1: [
        rel("a", 9, proto="torrent"), rel("b", 9, name="Bluray-2160p"), rel("c", 9, name="Remux-1080p", res=1080),
        rel("d", 1), rel("e", 5, size=1), rel("f", 5, size=2)]})
    world.row(1)
    assert world.go(r, "--apply") == 0
    assert world.fetched == ["http://x/%s/f" % MARK]  # best score, then biggest; the rest not read
    assert world.st()["r0-m1"]["status"] == "done"


def test_hdr_need_subset(world):
    r = Radarr([movie(1, 5)], {1: [rel("a", 9, title="Movie.Remux"), rel("b", 1, title="Movie.DV.HDR10.Remux")]},
               dr="DV HDR10")
    world.row(1)
    world.go(r, "--apply")
    assert world.fetched[0].endswith("/b")
    assert bb.hdr_need("HDR10Plus") == {"HDR10+", "HDR"} and bb.rel_has(rel("x", cf=["DoVi"])) == {"DV"}


def test_skips_remux_and_not_offloaded_and_orders_by_size(world):
    r = Radarr([movie(1, 9), movie(2, 3), movie(3, 1, name="Remux-2160p"), movie(4, 2), movie(5, 0)],
               {2: [rel("x")], 1: [rel("y")]})
    for i in (1, 2, 3, 5):
        world.row(i, "whole" if i == 5 else "offloaded")
    world.go(r, "--limit", "9")
    assert r.searched == [2, 1]  # 4 has no row, 3 is Remux, 5 is not offloaded


def test_local_takes_whole_rows_too(world):
    r = Radarr([movie(1, 9), movie(5, 2), movie(6, 4)], {1: [rel("x")], 5: [rel("y")], 6: [rel("z")]})
    world.row(1), world.row(5, "whole"), world.row(6, "promoting")
    world.go(r, "--limit", "9", "--local")
    assert r.searched == [5, 1]  # 6 is neither offloaded nor whole


def test_reject_goes_to_next_and_all_rejected_is_no_remux(world):
    world.nzbs = {"a": b"BAD", "b": b"GOOD", "c": b"BAD"}
    r = Radarr([movie(1, 1), movie(2, 2)], {1: [rel("a", 9), rel("b", 5)],
                                            2: [rel("a", 9), rel("c", 5), rel("a", 3), rel("b", 1)]})
    world.row(1), world.row(2)
    world.go(r, "--limit", "5")
    s = world.st()
    assert s["r0-m1"]["status"] == "picked" and len(world.calls) == 1
    assert s["r0-m2"]["status"] == "no_remux"
    assert world.fetched.count("http://x/%s/b" % MARK) == 1  # only 3 of 4 tried for movie 2


def test_no_release_fits(world):
    r = Radarr([movie(1, 1)], {})
    world.row(1)
    assert world.go(r) == 0
    assert world.st()["r0-m1"]["status"] == "no_remux" and not world.calls


def test_dry_run_keeps_nzb_and_apply_reuses(world):
    r = Radarr([movie(1, 1)], {1: [rel("a")]})
    world.row(1)
    world.go(r)
    assert "--dry-run" in world.calls[0] and world.had_nzb
    e = world.st()["r0-m1"]
    assert e["status"] == "picked" and os.path.exists(e["nzb"]) and world.sidecar["sceneName"]
    r.searched.clear()
    world.go(r, "--apply")
    assert not r.searched and "--dry-run" not in world.calls[1] and world.calls[1][1] == e["nzb"]
    assert world.st()["r0-m1"]["status"] == "done" and not os.path.exists(e["nzb"])


def test_apply_with_missing_picked_nzb_searches_again(world):
    r = Radarr([movie(1, 1)], {1: [rel("a")]})
    world.row(1)
    world.go(r)
    os.remove(world.st()["r0-m1"]["nzb"])
    world.go(r, "--apply")
    assert len(r.searched) == 2


def test_state_skip_rules(world):
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=15)).isoformat()
    new = (now - timedelta(days=1)).isoformat()
    json.dump({"r0-m1": {"status": "done", "at": old}, "r0-m2": {"status": "refused", "at": new},
               "r0-m3": {"status": "no_remux", "at": old}, "r0-m4": {"status": "failed", "at": new}},
              open(world.state, "w"))
    r = Radarr([movie(i, i) for i in (1, 2, 3, 4)], {i: [rel("a")] for i in (1, 2, 3, 4)})
    for i in (1, 2, 3, 4):
        world.row(i)
    world.go(r, "--limit", "9")
    assert r.searched == [3, 4]


def test_limit_counts_imports_and_picks(world):
    r = Radarr([movie(i, i) for i in (1, 2, 3)], {i: [rel("a")] for i in (1, 2, 3)})
    for i in (1, 2, 3):
        world.row(i)
    world.go(r, "--apply", "--limit", "2")
    assert [c[3] for c in world.calls] == ["1", "2"]
    world.go(r, "--limit", "1")
    assert len(world.calls) == 3 and world.calls[2][3] == "3"


def test_max_fails_exit_1_and_success_resets(world):
    r = Radarr([movie(i, i) for i in range(1, 6)], {i: [rel("a")] for i in range(1, 6)})
    for i in range(1, 6):
        world.row(i)
    world.rc = {1: 2, 2: 0, 3: 3, 4: 0, 5: 2}
    assert world.go(r, "--apply", "--limit", "9", "--max-fails", "2") == 0  # the success between resets the count
    assert [c[3] for c in world.calls] == ["1", "2", "3", "4", "5"]
    world.rc = {i: 2 for i in range(1, 6)}
    assert world.st()["r0-m1"]["status"] == "failed"
    world.calls.clear()
    assert world.go(r, "--apply", "--limit", "9", "--max-fails", "2") == 1
    assert [c[3] for c in world.calls] == ["1", "3"]


def test_exception_is_a_failure(world):
    def boom(argv):
        raise RuntimeError(MARK)
    r = Radarr([movie(1, 1), movie(2, 2)], {1: [rel("a")], 2: [rel("a")]})
    world.row(1), world.row(2)
    assert bb.main(["--state", world.state, "--max-fails", "2", "--apply"], env=world.env, radarrs=[r],
                   db=world.db, fetch=world.fetch, run_born=boom, clock=lambda: 0) == 1
    assert world.st()["r0-m1"]["why"] == "RuntimeError"


def test_max_minutes_fake_clock(world):
    t = iter([0, 0, 61 * 60, 61 * 60, 61 * 60, 61 * 60])
    r = Radarr([movie(1, 1), movie(2, 2)], {1: [rel("a")], 2: [rel("a")]})
    world.row(1), world.row(2)
    assert world.go(r, "--limit", "9", clock=lambda: next(t)) == 0
    assert len(world.calls) == 1


def test_bad_radarr_index_is_exit_2(world):
    assert world.go(Radarr([]), "--radarr", "3") == 2


def test_privacy(world, caplog, capsys):
    world.nzbs = {"a": b"BAD"}
    r = Radarr([movie(1, 1), movie(2, 2)], {1: [rel("a", title=MARK + ".Remux")], 2: [rel("b", title=MARK)]})
    world.row(1), world.row(2)
    with caplog.at_level("DEBUG"):
        world.go(r, "--limit", "9")
    out = capsys.readouterr()
    assert "born_batch: imported=0 picked=1" in caplog.text
    assert MARK not in caplog.text and MARK not in out.out and MARK not in out.err
    assert MARK not in open(world.state).read()


def test_fetch_sends_newznab_user_agent(world, monkeypatch):
    # urllib's default "Python-urllib/3.x" gets Cloudflare's 403 (1010) from indexers
    seen = {}

    class R:
        def read(self):
            return b"<nzb/>"

    def fake(rq, timeout):
        seen["ua"] = rq.get_header("User-agent")
        return R()

    monkeypatch.setattr(bb.urllib.request, "urlopen", fake)
    assert bb._fetch("https://indexer.invalid/api?t=get") == b"<nzb/>"
    assert seen["ua"] == bb.newznab.USER_AGENT


ATMOS = {"audioCodec": "TrueHD Atmos", "audioChannels": 7.1}


def test_keep_picks_webdl_that_loses_nothing(world):
    r = Radarr([movie(1, 10)], {1: [
        rel("a", 9, size=10, name="WEBDL-2160p", title="X.2160p.WEB-DL.TrueHD.7.1-G"),  # loses Atmos
        rel("b", 1, size=10, name="WEBDL-2160p", title="X.2160p.WEB-DL.TrueHD.7.1.Atmos-G"),
        rel("c", 9, size=10, name="WEBDL-2160p", title="X.2160p.WEB-DL.TrueHD.7.1.Atmos-G", proto="torrent")]},
        mi=ATMOS)
    world.row(1)
    assert world.go(r, "--apply", "--keep") == 0
    assert world.fetched == ["http://x/%s/b" % MARK]
    assert world.calls[0][world.calls[0].index("--movie-id") + 1] == "1"
    assert world.sidecar["sceneName"] == "X.2160p.WEB-DL.TrueHD.7.1.Atmos-G"
    assert world.st()["r0-m1"]["status"] == "done"


def test_keep_records_no_keep(world):
    r = Radarr([movie(1, 10)], {1: [rel("a", 9, size=10, name="WEBDL-2160p", title="X.2160p.WEB-DL.DDP5.1-G"),
                                   rel("b", 9, size=10, name="WEBDL-1080p", res=1080, title="X.1080p.WEB-DL.TrueHD.7.1.Atmos")]},
               mi=ATMOS)
    world.row(1)
    world.go(r, "--keep")
    assert world.fetched == [] and world.calls == []
    e = world.st()["r0-m1"]
    assert (e["status"], e["why"]) == ("no_keep", "no usenet copy keeps every axis")
    assert bb._skip(e, False, datetime.now(timezone.utc))
    assert not bb._skip(e, False, datetime.now(timezone.utc) + bb.RETRY_AFTER + timedelta(days=1))


def test_remux_file_is_candidate_only_in_keep_mode(world):
    r = Radarr([movie(1, 10, name="Remux-2160p")], {1: [rel("a", size=10, name="WEBDL-2160p", title="X.2160p.WEB-DL")]})
    world.row(1)
    world.go(r)
    assert r.searched == []
    world.go(r, "--keep")
    assert r.searched == [1]


def test_keep_own_release_listed_needs_a_gain(world):
    own = "X.2160p.WEB-DL.TrueHD.7.1.Atmos-G"
    m = movie(1, 10)
    m["movieFile"]["sceneName"] = own
    r = Radarr([m], {1: [
        rel("a", 9, size=10, name="WEBDL-2160p", title=own),
        rel("b", 9, size=10, name="WEBDL-2160p", title="X.2160p.WEB-DL.TrueHD.7.1.Atmos-H")]}, mi=ATMOS)
    world.row(1)
    world.go(r, "--keep")
    assert world.fetched == [] and world.calls == []
    e = world.st()["r0-m1"]
    assert (e["status"], e["why"]) == ("no_keep", "our release is still listed and no copy gains anything")
