"""A listing whose very upload the service archived is not fetched again from the site (made-up NZBs; no site is asked)."""
import contextlib
import gzip
import hashlib
import os

import pytest

from fakes_intake import FakeNewznab, make_nzb
from tiering.offload import newznab as nz
from tiering.offload import nzbarchive as arc

POSTED = 1_700_000_000


def _nzb(segments=(700_000, 700_000), date=POSTED):
    segs = "".join(f'<segment bytes="{b}" number="{i}">m{i}@x</segment>' for i, b in enumerate(segments, 1))
    return (f'<?xml version="1.0"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb"><file poster="p" date="{date}" subject="s">'
            f'<groups><group>a.b</group></groups><segments>{segs}</segments></file></nzb>').encode()


def _put(folder, name, raw):
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{name}.{hashlib.sha256(raw).hexdigest()}.nzb.gz")
    with gzip.open(path, "wb") as f:
        f.write(raw)
    return path


def _built(folder):
    idx = arc.ArchiveIndex(str(folder), start=False)
    idx.build()
    return idx


def test_the_same_upload_is_found_by_name_size_and_posting_date(tmp_path):
    path = _put(tmp_path, "Some.Movie.2020.1080p-GRP", _nzb())
    idx = _built(tmp_path)
    size = 1_400_000
    assert idx.find("some movie 2020 1080p-GRP", size, POSTED + 3600) == ("hit", path)  # a spelling, an hour
    assert idx.find("Some.Movie.2020.1080p-GRP", size * 1.15, POSTED + 5 * 86400)[0] == "hit"  # as far off as the sites' listings are
    assert idx.find("Some.Movie.2020.1080p-GRP", size, None)[0] == "hit"  # no usenetdate: name and size are enough
    assert idx.find("Some.Movie.2020.1080p-GRP", size * 1.25, POSTED)[0] == "miss"  # another size
    assert idx.find("Some.Movie.2020.1080p-GRP", size, POSTED + 6 * 86400)[0] == "miss"  # another posting: another upload
    assert idx.find("Other.Movie", size, POSTED)[0] == "miss"


def test_an_archived_file_that_cannot_be_read_is_unsure_never_a_miss(tmp_path):
    bad = os.path.join(tmp_path, "Broken.Movie." + "a" * 64 + ".nzb.gz")
    open(bad, "wb").write(b"not gzip")
    idx = _built(tmp_path)
    assert idx.find("Broken.Movie", 1000, POSTED) == ("unsure", None)


def test_a_new_archive_is_known_at_once(tmp_path):
    idx = _built(tmp_path)
    assert idx.find("New.Movie", 1_400_000, POSTED)[0] == "miss"
    raw = _nzb()
    path = _put(tmp_path, "New.Movie", raw)
    arc.note(str(tmp_path), path, raw)
    assert idx.find("New.Movie", 1_400_000, POSTED)[0] == "hit"


def _client(tmp_path, s):
    return nz.NewznabClient([nz.Indexer("ix", s.url, "nzkey")], grab_interval=0, min_interval=0, grab_budget=50,
                            state_path=str(tmp_path / "newznab_state.json"))


def _rel(s, name, size, date):
    return nz.Release(name, "g1", size, "ix", 1080, f"{s.url}/get/g1?apikey=nzkey", usenetdate=date)


def test_a_listing_of_an_archived_upload_is_served_from_the_archive_without_a_request(tmp_path):
    raw = make_nzb(["a@x"])
    path = _put(tmp_path / "arch", "Film.2020-GRP", _nzb())
    with contextlib.closing(FakeNewznab({"g1": {"title": "T", "nzb": raw}})) as s:
        c = _client(tmp_path, s)
        c.attach_archive(str(tmp_path / "arch"))
        assert c.archive_index.ready.wait(10)
        rel = _rel(s, "Film.2020-GRP", 1_400_000, POSTED)
        assert c.fetch_nzb(rel) == nz.read_archived(path) and not s.gets
        other = _rel(s, "Film.2020-GRP", 1_400_000, POSTED + 9 * 86400)  # another posting: fetched as today
        assert c.fetch_nzb(other) == raw and s.gets  # a request went out


def test_an_unreadable_archive_entry_refuses_as_unsure_and_sends_nothing(tmp_path):
    os.makedirs(tmp_path / "arch")
    open(tmp_path / "arch" / ("Film.2020-GRP." + "b" * 64 + ".nzb.gz"), "wb").write(b"junk")
    with contextlib.closing(FakeNewznab({"g1": {"title": "T", "nzb": make_nzb(["a@x"])}})) as s:
        c = _client(tmp_path, s)
        c.attach_archive(str(tmp_path / "arch"))
        c.archive_index.ready.wait(10)
        with c.background(), pytest.raises(nz.NzbWait):
            c.fetch_nzb(_rel(s, "Film.2020-GRP", 1_400_000, POSTED))
        assert not s.gets
        assert c.fetch_nzb(_rel(s, "Film.2020-GRP", 1_400_000, POSTED)) and s.gets  # a viewer never waits for good


def test_an_archived_file_that_is_gone_holds_a_background_fetch_not_a_viewer(tmp_path):
    path = _put(tmp_path / "arch", "Film.2020-GRP", _nzb())
    with contextlib.closing(FakeNewznab({"g1": {"title": "T", "nzb": make_nzb(["a@x"])}})) as s:
        c = _client(tmp_path, s)
        c.attach_archive(str(tmp_path / "arch"))
        c.archive_index.ready.wait(10)
        os.unlink(path)  # the clean-up took it, the index still names it
        rel = _rel(s, "Film.2020-GRP", 1_400_000, POSTED)
        with c.background(), pytest.raises(nz.NzbWait):
            c.fetch_nzb(rel)
        assert not s.gets
        got = c.fetch_nzb(rel)
        assert got and len(s.gets) == 1
        with c.background():
            assert c.fetch_nzb(rel) == got and len(s.gets) == 1  # kept in the store now: that one first


def test_somebody_who_waits_gets_the_strict_rule(tmp_path):
    _put(tmp_path, "Some.Movie", _nzb())
    idx = _built(tmp_path)
    assert idx.find("Some.Movie", 1_400_000, POSTED + 3 * 86400)[0] == "hit"
    assert idx.find("Some.Movie", 1_400_000, POSTED + 3 * 86400, strict=True)[0] == "miss"
    assert idx.find("Some.Movie", 1_400_000, POSTED + 3600, strict=True)[0] == "hit"


def test_a_folder_that_cannot_be_read_is_tried_again_and_the_index_is_not_ready_meanwhile(tmp_path, monkeypatch):
    _put(tmp_path, "Some.Movie", _nzb())
    idx, real, tries = arc.ArchiveIndex(str(tmp_path), start=False), os.scandir, []

    def scandir(p):
        tries.append(idx.ready.is_set())
        if len(tries) == 1:
            raise PermissionError("no")
        return real(p)
    monkeypatch.setattr(arc.os, "scandir", scandir)
    monkeypatch.setattr(arc.time, "sleep", lambda s: None)
    idx.build()
    assert tries == [False, False] and idx.find("Some.Movie", 1_400_000, POSTED)[0] == "hit"


def test_while_the_index_is_built_a_background_fetch_waits_and_a_viewer_goes_on(tmp_path):
    with contextlib.closing(FakeNewznab({"g1": {"title": "T", "nzb": make_nzb(["a@x"])}})) as s:
        c = _client(tmp_path, s)
        c.archive_index = arc.ArchiveIndex(str(tmp_path / "arch"), start=False)  # never built
        with c.background():
            with pytest.raises(nz.NzbWait):
                c.fetch_nzb(_rel(s, "Film.2020-GRP", 1_400_000, POSTED))
        assert not s.gets
        assert c.fetch_nzb(_rel(s, "Film.2020-GRP", 1_400_000, POSTED))  # a viewer's fetch is not held: it went to the site
        assert s.gets


def test_the_listing_date_is_read_from_the_usenetdate_attribute():
    assert nz._posted("Tue, 14 Nov 2023 22:13:20 +0000") == POSTED
    assert nz._posted(str(POSTED)) == POSTED and nz._posted("soon") is None and nz._posted(None) is None


def test_archive_nzb_puts_the_new_file_on_the_index(tmp_path):
    idx = arc.ArchiveIndex(str(tmp_path), start=False)
    idx.ready.set()
    nz.archive_nzb(_nzb(), str(tmp_path), "Fresh.Film.2021-GRP")
    assert idx.find("Fresh.Film.2021-GRP", 1_400_000, POSTED)[0] == "hit"
