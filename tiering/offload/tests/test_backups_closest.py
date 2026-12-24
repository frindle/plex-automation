"""Backups of one proof tier come out closest to the original first, and the record is written atomically."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import test_substitute as TS  # noqa: E402
from tiering.offload import backups as bk  # noqa: E402
from tiering.offload import state as st  # noqa: E402

OWN = {"release_name": "Some.Movie.2019.1080p.BluRay.x264-GRP", "lib_path": "/lib/Some Movie (2019).mkv",
       "title": "Some Movie", "size": 10_000, "id": "r1", "nzb_path2": None}


def e(title, res=1080, nbytes=None, proven=None):
    x = bk.new_entry(f"{title}.nzb", None, {"title": title, "resolution": res, "bytes": nbytes})
    x["proven"] = proven
    return x


def order(db, row, es):
    bk.save(db, row, es)
    return [x["diff"]["title"] for x in bk.load(db, row)]


def db_(tmp_path):
    return st.open_db(str(tmp_path / "t.db"))


def test_same_cut_resolution_source_and_codec_come_first(tmp_path):
    db = db_(tmp_path)
    es = [e("Some.Movie.2019.EXTENDED.1080p.BluRay.x264-AAA"), e("Some.Movie.2019.720p.WEB-DL.x264-BBB", 720),
          e("Some.Movie.2019.1080p.WEB-DL.HEVC.x265-CCC"), e("Some.Movie.2019.1080p.BluRay.x264-DDD")]
    got = order(db, {**OWN, "is4k": False}, es)
    assert got[0] == "Some.Movie.2019.1080p.BluRay.x264-DDD"
    assert got[1] == "Some.Movie.2019.1080p.WEB-DL.HEVC.x265-CCC"  # same cut and picture size, other source


def test_proof_tier_still_outranks_closeness(tmp_path):
    db = db_(tmp_path)
    far = e("Some.Movie.2019.720p.WEB-DL.x264-BBB", 720, proven={"ok": True})
    near = e("Some.Movie.2019.1080p.BluRay.x264-DDD")
    assert order(db, OWN, [near, far])[0] == far["diff"]["title"]


def test_the_nzb_size_and_the_proofs_read_break_a_tie(tmp_path):
    db = db_(tmp_path)
    a = e("Some.Movie.2019.1080p.BluRay.x264-AAA", nbytes=3_000)
    b = e("Some.Movie.2019.1080p.BluRay.x264-BBB", nbytes=9_500)
    assert order(db, OWN, [a, b])[0] == b["diff"]["title"]
    c = e("Some.Movie.2019.1080p.BluRay.x264-CCC", nbytes=9_500,
          proven={"ok": True, "facts": {"hdr": [[], ["hdr10"]], "vcodec": ["h264", "h264"]}})
    d = e("Some.Movie.2019.1080p.BluRay.x264-DDD", nbytes=9_500,
          proven={"ok": True, "facts": {"hdr": [[], []], "vcodec": ["h264", "h264"]}})
    assert order(db, OWN, [c, d])[0] == d["diff"]["title"]


def test_an_old_entry_without_the_new_fields_keeps_its_place_and_works(tmp_path):
    db = db_(tmp_path)
    old = {"nzb": "o.nzb", "hash": None, "seen": 1.0, "proven": None, "diff": {}}
    new = e("Some.Movie.2019.1080p.BluRay.x264-DDD")
    bk.save(db, OWN, [old, new])
    assert {x["nzb"] for x in bk.load(db, OWN)} == {"o.nzb", new["nzb"]}


def test_two_writers_do_not_lose_each_other(tmp_path):
    db = db_(tmp_path)
    bk.add(db, OWN, [e("A.1080p")])
    bk.add(db, OWN, [e("B.1080p")])
    bk.set_proof(db, OWN, "A.1080p.nzb", {"ok": False, "durable": True, "why": "x"})
    assert [x["nzb"] for x in bk.load(db, OWN)] == ["B.1080p.nzb"] and bk.dead(db, OWN) == ["A.1080p.nzb"]
