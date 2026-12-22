"""Exact-NZB matching: a re-poster's tag after the name, the search by the release's own name,
and an upload of several media files."""
import os

import pytest

from test_qualify import REL, World
from tiering.offload import qualify as q


@pytest.mark.parametrize("listing", [
    REL, REL + "[eztv]", REL + " [TGx]", REL + "-xpost", REL + ".mkv", REL + " {{pw}}",
    REL.replace(".", " "), REL + "-Obfuscated"])
def test_a_tag_after_the_name_is_the_same_name(listing):
    assert q._same_name(listing, REL)


@pytest.mark.parametrize("listing", [REL + ".PROPER", REL.replace("BluRay", "WEB-DL"),
                                     REL + ".extras", "Movie.2020.1080p.BluRay-OTHER"])
def test_another_release_is_not_the_same_name(listing):
    assert not q._same_name(listing, REL)


def test_a_listing_with_a_posters_tag_is_the_exact_nzb(tmp_path):
    w = World(tmp_path)
    try:
        w.nz.releases["exact"]["title"] = REL + "-xpost"
        r = w.run()
        assert r.ok, r.steps
    finally:
        w.close()


def test_a_listing_the_id_search_does_not_show_is_found_by_the_release_name(tmp_path):
    w = World(tmp_path)
    try:
        w.nz.match = lambda p: p.get("t") == "search" and "BluRay" in p.get("q", "")
        r = w.run()
        # the nzb, import and hash steps pass; the id search lists no alternative, so no restore path
        assert r.reasons == ["no_restore_path"] and all(r.steps[k]["ok"] for k in ("nzb", "import", "hash")), r.steps
        assert any(p.get("t") == "search" and p.get("q") == "Movie 2020 1080p BluRay-GRP" for p in w.nz.queries)
    finally:
        w.close()


def test_no_name_search_when_the_id_search_found_the_release(tmp_path):
    w = World(tmp_path)
    try:
        assert w.run().ok
        assert not any(p.get("t") == "search" for p in w.nz.queries)
    finally:
        w.close()


def test_a_name_search_that_finds_another_release_is_still_no_exact_nzb(tmp_path):
    w = World(tmp_path)
    try:
        w.nz.releases["exact"]["title"] = "Movie.2020.1080p.BluRay-OTHER"
        r = w.run()
        assert not r.ok and r.reasons == ["no_exact_nzb"] and w.am.uploads == []
    finally:
        w.close()


def test_a_name_search_that_fails_leaves_the_verdict_to_the_id_search(tmp_path):
    w = World(tmp_path)
    try:
        w.nz.releases.pop("exact")
        w.nz.match = lambda p: p.get("t") != "search"
        r = w.run()
        assert not r.ok and r.reasons == ["no_exact_nzb"]
    finally:
        w.close()


def test_the_media_file_of_the_local_size_is_the_one_imported(tmp_path):
    # AltMount's folder holds a bigger media file too: find_media would pick that one
    w = World(tmp_path)
    try:
        w.dav.files[f"/movies/{REL}/Other.Episode.mkv"] = os.urandom(len(w.content) * 3)
        r = w.run()
        assert r.ok, r.steps
        assert r.fields["remote_path"] == f"/movies/{REL}/{REL}.mkv"
    finally:
        w.close()


def test_a_row_whose_id_search_found_only_a_title_fallback_gets_no_name_search(tmp_path):
    w = World(tmp_path)
    try:
        # only the title fallback lists anything: none of it can be a restore path, so step 5
        # cannot pass and a name-search hit would be a grab, an import and a read for nothing
        w.nz.match = lambda p: "imdbid" not in p and "tvdbid" not in p
        r = w.run()
        assert not r.ok and r.reasons == ["no_exact_nzb"] and w.am.uploads == []
        assert not [q for q in w.nz.queries if q.get("t") == "search"]
    finally:
        w.close()
