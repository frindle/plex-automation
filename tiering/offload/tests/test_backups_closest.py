"""Backups of one proof tier come out closest to the original first, and the record is written atomically."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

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


def test_a_proof_written_meanwhile_survives_a_slow_writer(tmp_path):
    """Two threads write the row's record at once: the second must read what the first wrote (one transaction)."""
    import threading
    db1 = db_(tmp_path)
    bk.add(db1, OWN, [e("A.1080p"), e("B.1080p")])
    meet = threading.Barrier(2, timeout=1)
    real = bk._ranked

    def ranked(es, own):  # both writers are inside their change at once, unless the record is locked
        try:
            meet.wait()
        except threading.BrokenBarrierError:
            pass
        return real(es, own)
    bk._ranked = ranked
    try:
        ts = [threading.Thread(target=lambda p=p: bk.set_proof(db_(tmp_path), OWN, p, {"ok": True}))
              for p in ("A.1080p.nzb", "B.1080p.nzb")]  # a connection belongs to one thread
        [t.start() for t in ts]
        [t.join() for t in ts]
    finally:
        bk._ranked = real
    assert [bool(x["proven"]) for x in bk.load(db1, OWN)] == [True, True]


def test_the_nightly_merge_keeps_a_proof_and_does_not_revive_a_dead_path(tmp_path):
    db = db_(tmp_path)
    a, b, c = e("A.1080p"), e("B.1080p"), e("C.1080p")
    bk.add(db, OWN, [a, b, c])
    bk.set_proof(db, OWN, "A.1080p.nzb", {"ok": True})  # a proof lands while the night's check runs ...
    bk.set_proof(db, OWN, "B.1080p.nzb", {"ok": False, "durable": True, "why": "x"})  # ... and another fails for good
    first = bk.merge(db, OWN, [{**a, "proven": None, "seen": 5.0}, b, c], gone=["C.1080p.nzb"])
    got = bk.load(db, OWN)
    assert first == "A.1080p.nzb" and [x["nzb"] for x in got] == ["A.1080p.nzb"]
    assert got[0]["proven"]["ok"] and got[0]["seen"] == 5.0
    assert set(bk.dead(db, OWN)) == {"B.1080p.nzb", "C.1080p.nzb"}


def test_a_path_that_was_dead_when_the_check_began_may_come_back(tmp_path):
    db = db_(tmp_path)
    bk.save(db, OWN, [], dead_add=["A.1080p.nzb"])  # last week it was gone; this week's search finds the upload again
    bk.merge(db, OWN, [e("A.1080p")], was_dead=bk.dead(db, OWN))
    assert [x["nzb"] for x in bk.load(db, OWN)] == ["A.1080p.nzb"]


def test_add_skips_an_upload_that_comes_twice_in_one_call(tmp_path):
    db = db_(tmp_path)
    bk.add(db, OWN, [{**e("A.1080p"), "hash": "h"}, {**e("B.1080p"), "hash": "h"}])
    assert [x["nzb"] for x in bk.load(db, OWN)] == ["A.1080p.nzb"]


def test_webdl_and_web_dl_are_one_source(tmp_path):
    own = bk._own({**OWN, "release_name": "Some.Movie.2019.1080p.WEB-DL.x264-GRP"})
    k = lambda t: bk.closeness(e(t), own)  # noqa: E731
    assert k("Some.Movie.2019.1080p.WEBDL.x264-AAA")[3] == k("Some.Movie.2019.1080p.WEB-DL.x264-BBB")[3] == 0
