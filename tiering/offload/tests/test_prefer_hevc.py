"""Within one resolution an HEVC listing that loses nothing by its name and size is tried first
(Penn, 12-11); every later check is unchanged, so only the order moves."""
from types import SimpleNamespace

import pytest
from fakes_intake import FakeNewznab, make_nzb

from tiering.offload import newznab as nz
from tiering.offload import qualify as q

GB = 1_000_000_000
IDS = frozenset(f"s{i}@t" for i in range(40))


def rel(title, size):
    return SimpleNamespace(title=title, size=size)


@pytest.mark.parametrize("own,size,title,lsize,expect", [
    # ours H.264: HEVC counts double, so 40% of our size or more is the same picture
    ("Movie.2020.1080p.WEB-DL.H264-A", 4 * GB, "Movie.2020.1080p.WEB-DL.x265-B", 2 * GB, True),
    ("Movie.2020.1080p.WEB-DL.H264-A", 4 * GB, "Movie.2020.1080p.WEB-DL.HEVC-B", 3 * GB, True),
    ("Movie.2020.1080p.WEB-DL.H264-A", 4 * GB, "Movie.2020.1080p.WEB-DL.h.265-B", 3 * GB, True),
    # a starved HEVC encode is not preferred
    ("Movie.2020.1080p.WEB-DL.H264-A", 4 * GB, "Movie.2020.1080p.WEB-DL.x265-B", GB, False),
    # ours already HEVC: an HEVC listing needs 80% of our size
    ("Movie.2020.1080p.WEB-DL.x265-A", 2 * GB, "Movie.2020.1080p.WEB-DL.x265-B", GB, False),
    ("Movie.2020.1080p.WEB-DL.x265-A", 2 * GB, "Movie.2020.1080p.WEB-DL.x265-B", 1.8 * GB, True),
    # not HEVC at all
    ("Movie.2020.1080p.WEB-DL.H264-A", 4 * GB, "Movie.2020.1080p.WEB-DL.H264-B", 4 * GB, False),
    # HDR on one side only: another picture
    ("Movie.2020.2160p.HDR.H264-A", 20 * GB, "Movie.2020.2160p.x265-B", 15 * GB, False),
    ("Movie.2020.2160p.H264-A", 20 * GB, "Movie.2020.2160p.DV.x265-B", 15 * GB, False),
    ("Movie.2020.2160p.HDR10.H264-A", 20 * GB, "Movie.2020.2160p.HDR.x265-B", 15 * GB, True),
    # words that only contain the tags do not count
    ("Movie.2020.1080p.WEB-DL.H264-A", 4 * GB, "Movie.2020.1080p.HDRip.x265-B", 3 * GB, True),
    ("Movie.2020.1080p.WEB-DL.H264-A", 4 * GB, "Movie.2020.1080p.WEB-DL.x2650-B", 3 * GB, False),
])
def test_prefer_hevc(own, size, title, lsize, expect):
    row = {"release_name": own, "size": size}
    assert q.prefer_hevc(rel(title, int(lsize)), row) is expect


@pytest.mark.parametrize("row,lsize", [
    ({"release_name": "Movie.2020.1080p.WEB-DL.H264-A"}, 3 * GB),  # our size unknown
    ({"release_name": "Movie.2020.1080p.WEB-DL.H264-A", "size": 4 * GB}, 0),  # theirs unknown
])
def test_no_size_no_preference(row, lsize):
    assert q.prefer_hevc(rel("Movie.2020.1080p.WEB-DL.x265-B", lsize), row) is False


def idx(*releases):
    s = FakeNewznab({f"g{i}": {"title": t, "nzb": make_nzb([f"m{i}@t"]), "size": n}
                     for i, (t, n) in enumerate(releases)})
    return s, nz.NewznabClient([nz.Indexer("one", s.url, "nzkey")])


def pick(row, *releases):
    s, ix = idx(*releases)
    try:
        sc = q.score_restore(row, ix, IDS, stop_at=1)
        return sc["candidate"]["title"]
    finally:
        s.close()


ROW = {"release_name": "Movie.2020.1080p.WEB-DL.H264-GRP", "title": "Movie", "year": 2020,
       "size": 4 * GB}


def test_hevc_tried_before_an_alphabetically_earlier_h264():
    assert pick(ROW, ("Movie.2020.1080p.WEB-DL.H264-AAA", 4 * GB),
                ("Movie.2020.1080p.WEB-DL.x265-ZZZ", 2 * GB)) == "Movie.2020.1080p.WEB-DL.x265-ZZZ"


def test_starved_hevc_keeps_the_old_order():
    assert pick(ROW, ("Movie.2020.1080p.WEB-DL.H264-AAA", 4 * GB),
                ("Movie.2020.1080p.WEB-DL.x265-ZZZ", GB)) == "Movie.2020.1080p.WEB-DL.H264-AAA"


def test_resolution_still_comes_first():
    # the source's resolution before any other, HEVC or not
    assert pick(ROW, ("Movie.2020.2160p.WEB-DL.x265-AAA", 8 * GB),
                ("Movie.2020.1080p.WEB-DL.H264-ZZZ", 4 * GB)) == "Movie.2020.1080p.WEB-DL.H264-ZZZ"


@pytest.mark.parametrize("own,size,title,lsize,expect", [
    ("Ep.S01E01.1080p.WEB-DL.HEVC-A", 1.74 * GB, "Ep.S01E01.1080p.WEB-DL.H.264-B", 2.93 * GB, True),
    ("Ep.S01E01.1080p.WEB-DL.HEVC-A", 1.74 * GB, "Ep.S01E01.1080p.x265-B", 0.7 * GB, False),
    ("Ep.S01E01.1080p.WEB-DL.HEVC-A", 1.74 * GB, "Ep.S01E01.1080p.AV1-B", 0.45 * GB, False),
    ("Ep.S01E01.1080p.WEB-DL.H264-A", 3 * GB, "Ep.S01E01.1080p.WEB-DL.H264-B", 2.5 * GB, True),
    ("Ep.S01E01.1080p.WEB-DL.H264-A", 3 * GB, "Ep.S01E01.1080p.WEB-DL.H264-B", 2 * GB, False),
    ("Ep.S01E01.1080p.WEB-DL.H264-A", 0, "Ep.S01E01.1080p.WEB-DL.H264-B", 2 * GB, None),
])
def test_picture_kept(own, size, title, lsize, expect):
    assert q.picture_kept(rel(title, int(lsize)), {"release_name": own, "size": size}) is expect


def test_a_live_substitute_drops_a_noticeably_smaller_picture_unread():
    row = {**ROW, "release_name": "Movie.2020.1080p.WEB-DL.HEVC-GRP", "size": 2 * GB}
    s, ix = idx(("Movie.2020.1080p.WEB-DL.x265-AAA", GB // 2),
                ("Movie.2020.1080p.WEB-DL.H264-ZZZ", 4 * GB))
    try:
        sc = q.score_restore(row, ix, IDS, stop_at=1, fit=q.Fit())
        assert sc["candidate"]["title"] == "Movie.2020.1080p.WEB-DL.H264-ZZZ"
        assert sc["why"].get("a noticeably smaller picture than ours by its size") == 1
    finally:
        s.close()


@pytest.mark.parametrize("title,bad", [
    ("Movie.2020.720p.BluRay.XviD-A", True), ("Movie.2020.DVDRip.DivX-A", True), ("Movie.2020.1080p.VC-1-A", True),
    ("Movie.2020.1080p.WMV-A", True), ("Movie.2020.1080p.Hi10P.x264-A", True), ("Movie.2020.1080p.10bit.x264-A", True),
    ("Movie.2020.1080p.10bit.x265-A", False), ("Movie.2020.1080p.WEB-DL.H264-A", False), ("Movie.2020.MPEG-2-A", False)])
def test_donor_names_the_gpu_cannot_decode(monkeypatch, title, bad):
    monkeypatch.delenv("TIERING_CPU_ENCODE", raising=False)
    assert q.gpu_undecodable(title) is bad
    monkeypatch.setenv("TIERING_CPU_ENCODE", "1")
    assert q.gpu_undecodable(title) is False
