"""Movies the report does not call as-is reach the live check: the gate admits EXACT_NIGHTLY a night (largest first),
the release name an arr or a kept .torrent knows is used, and _find_loose has a last tier for a name without a group."""
import hashlib
import json
import logging
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", ".."))

from test_classgate import make  # noqa: E402
from test_loose_candidates import setup_loose  # noqa: E402
from test_qualify import World as QWorld  # noqa: E402
from test_runner import GB, NIGHT, Q, World  # noqa: E402

from tiering.offload import newznab as nz  # noqa: E402
from tiering.offload import qualify as q  # noqa: E402
from tiering.offload import runner, torrent  # noqa: E402

DAY = 86400.0


class Gate:
    """The class gate as the pass uses it: the report's as-is movies, tonight's extras, and the files whose class is shut."""
    def __init__(self, movies=(), shut=(), test=()):
        self.movies, self.extra, self.shut, self.test, self.asked = set(movies), set(), set(shut), set(test), []

    def is_test(self, id):
        return id in self.test

    def closed(self, row):
        return row["id"] in self.shut

    def by_twins(self, row):
        return False

    def refresh(self):
        pass

    def ok(self, row):
        return row["id"] in self.movies | self.extra

    def fill_bg(self, rows):
        self.asked.append([r["id"] for r in rows])


def movie(i, size=None, **kw):
    return {"id": f"m{i:03d}", "kind": "movie", "state": "whole", "size": size or i * GB, "lib_path": f"/lib/m{i}.mkv", **kw}


# ---------------------------------------------------------------- the class gate

def test_an_admitted_movie_the_report_does_not_call_as_is_passes_the_class_check(tmp_path):
    cg, row, _ = make(tmp_path)
    row = {**row, "id": 2}  # the report calls only id 1 as-is
    assert not cg.ok(row)
    cg.extra = {2}
    assert cg.ok(row)
    assert not cg.closed(row)


def test_an_admitted_movie_is_as_strict_as_any_other_on_class_and_sound(tmp_path):
    for entry in (lambda e: [*e[:2], "mkv-av1-8b-sdr-none-prog-nocc-v1-hd", *e[3:]],  # a format that is off
                  lambda e: [*e[:3], [["truehd", None]], *e[4:]],  # a sound that is not proven
                  lambda e: [*e[:5], "rebuild refused", e[6]]):
        cg, row, _ = make(tmp_path, entry=entry)
        row = {**row, "id": 2}
        cg.extra = {2}
        assert not cg.ok(row) and cg.closed(row), entry


# ---------------------------------------------------------------- the nightly admission

def _w(tmp_path, monkeypatch, gate=None, **kw):
    tmp_path.mkdir(parents=True, exist_ok=True)
    w = World(tmp_path, monkeypatch, **kw)
    w.runner.classgate = gate or Gate()
    return w


def test_a_night_admits_the_largest_EXACT_NIGHTLY_and_no_more(tmp_path, monkeypatch):
    w = _w(tmp_path, monkeypatch)
    rows = [movie(i) for i in range(1, runner.EXACT_NIGHTLY + 11)]
    w.runner._exact_admit(rows, NIGHT)
    assert w.runner.classgate.extra == {r["id"] for r in rows[10:]}
    w.runner._exact_admit(rows + [movie(500)], NIGHT + 60)  # a bigger one arrives: tonight's number is spent
    assert len(w.runner.classgate.extra) == runner.EXACT_NIGHTLY and "m500" not in w.runner.classgate.extra
    assert w.runner._load_night()["exact"] == [r["id"] for r in sorted(rows, key=lambda r: -r["size"])[:runner.EXACT_NIGHTLY]]
    w.runner._exact_admit(rows, NIGHT + DAY)  # the next night
    assert len(w.runner.classgate.extra) == runner.EXACT_NIGHTLY


def test_the_report_tests_requests_misses_and_shut_classes_are_not_admitted(tmp_path, monkeypatch):
    g = Gate(movies=["m001"], shut=["m002"], test=["m003"])
    w = _w(tmp_path, monkeypatch, g)
    w.runner.nzb_miss["m004"] = NIGHT - 6 * DAY  # refused 6 days ago: not yet
    w.runner.nzb_miss["m005"] = NIGHT - 8 * DAY  # a week ago: asked again
    w.runner.req_active["m006"] = "x"
    rows = [movie(i) for i in range(1, 9)] + [movie(9, kind="episode"), movie(10, state="offloaded")]
    w.runner._exact_admit(rows, NIGHT)
    assert g.extra == {"m005", "m007", "m008"}


def test_none_is_admitted_while_a_search_site_is_at_15_percent(tmp_path, monkeypatch):
    w = _w(tmp_path, monkeypatch)
    room = [False]
    w.runner.deps.room = lambda: room[0]
    w.runner._exact_admit([movie(1)], NIGHT)
    assert w.runner.classgate.extra == set()
    w.runner.deps.room = lambda: 1 / 0  # the budget cannot be read: the same
    w.runner._exact_admit([movie(1)], NIGHT)
    assert w.runner.classgate.extra == set()
    room[0] = True
    w.runner.deps.room = lambda: room[0]
    w.runner._exact_admit([movie(1)], NIGHT)
    assert w.runner.classgate.extra == {"m001"}
    room[0] = False  # and it closes again, the list stays for tonight
    w.runner._exact_admit([movie(1)], NIGHT + 60)
    assert w.runner.classgate.extra == set() and w.runner._load_night()["exact"] == ["m001"]


def test_the_pass_admits_a_movie_the_report_does_not_call_as_is_and_it_is_judged_and_offloaded(tmp_path, monkeypatch):
    class Open(Gate):
        def ok(self, row):
            return row["id"] in self.movies | self.extra

    w = _w(tmp_path, monkeypatch, Open())
    a, b = w.movie(1), w.movie(2)
    w.row("a", 1, a, "whole", kind="movie")
    w.row("b", 2, b, "whole", kind="movie")
    w.cfg.only_paths = frozenset([a])  # "a" is on the list; "b" is a movie of no report
    for _ in range(3):
        w.run()
        w.clock.t += 60
    assert sorted(w.ops("qualify")) == ["a", "b"] and sorted(w.ops("demote")) == ["a", "b"]


def test_an_error_in_the_admission_never_stops_the_pass(tmp_path, monkeypatch):
    w = _w(tmp_path, monkeypatch, Gate(movies=["a"]))
    w.cfg.only_paths = frozenset([w.movie(1)])
    w.row("a", 1, w.movie(1), "whole")
    monkeypatch.setattr(w.runner, "_exact_admit", lambda *a: 1 / 0)
    w.run()
    assert w.ops("demote") == ["a"]


def test_a_miss_of_an_admitted_movie_is_remembered_and_starts_no_replacement(tmp_path, monkeypatch):
    w = _w(tmp_path, monkeypatch, Gate())
    started = []
    monkeypatch.setattr(w.runner, "_replace_on", lambda: True)
    monkeypatch.setattr(w.runner, "_replace_one", lambda id, why: started.append(id))
    w.qualify_ok = False  # no_exact_nzb
    a = w.movie(1)
    w.row("a", 1, a, "whole", kind="movie")
    w.cfg.only_paths = frozenset([a])
    w.run()
    w.runner.join()
    assert w.state.kv["nzb_miss"].keys() == {"a"} and started == []
    w.state.rows["a"]["kind"] = "episode"  # (the contrast: an episode's miss does)
    w.runner.nzb_miss.clear()
    w.clock.t += 8 * DAY
    w.run()
    w.runner.join()
    assert started == ["a"]


# ---------------------------------------------------------------- the release name

def _bencode(o):
    if isinstance(o, int):
        return b"i%de" % o
    if isinstance(o, bytes):
        return b"%d:%s" % (len(o), o)
    if isinstance(o, str):
        return _bencode(o.encode())
    if isinstance(o, list):
        return b"l" + b"".join(map(_bencode, o)) + b"e"
    return b"d" + b"".join(_bencode(k) + _bencode(v) for k, v in sorted(o.items())) + b"e"


PASSKEY = "0123456789abcdef0123456789abcdef"


def _torrent(directory, name, length, multi=False):
    pl = 4 * 1024 * 1024
    pieces = b"".join(hashlib.sha1(b"%d" % i).digest() for i in range(math.ceil(length / pl)))
    info = {"name": name if multi else name + ".mkv", "piece length": pl, "pieces": pieces}
    if multi:
        info["files"] = [{"length": length, "path": [name + ".mkv"]}, {"length": 0, "path": ["readme.txt"]}]
    else:
        info["length"] = length
    raw = _bencode({"announce": f"http://tracker.invalid/{PASSKEY}/announce", "info": info})
    (directory / f"{hashlib.sha1(raw).hexdigest()}.torrent").write_bytes(raw)


GROUPLESS = "Movie (2020) Bluray-1080p"
SCENE = "Movie.2020.1080p.BluRay.x264-GRP"


def _named(w, **kw):
    path = w.tmp / "lib" / "Movie (2020) Bluray-1080p.mkv"
    path.write_bytes(b"x")
    row = {"id": "m1", "kind": "movie", "state": "whole", "title": "Movie", "year": 2020, "size": 7_000_000_000,
           "release_name": GROUPLESS, "lib_path": str(path), **kw}
    w.runner.classgate = Gate()
    w.runner.classgate.extra = {"m1"}
    return row


class Radarr:
    def __init__(self, lib, history, boom=False, **file):
        self.lib, self.history, self.boom, self.file, self.asked = lib, history, boom, file, []

    def get(self, path, **params):
        self.asked.append(path)
        if self.boom:
            raise RuntimeError("down")
        if path == "/api/v3/movie":
            return [{"id": 7, "movieFile": {"path": self.lib, "id": 55, **self.file}}, {"id": 8, "movieFile": {"path": "/other.mkv"}}]
        assert path == "/api/v3/history/movie" and params == {"movieId": 7}
        return self.history


def _arrs(w, client):
    class Arrs:
        radarrs = [client]

        def _local(self, p):
            return p
    w.runner.deps.arrs = lambda: Arrs()


def _event(kind, source, imported=None, file_id=None):
    return {"eventType": kind, "sourceTitle": source,
            "data": {**({"importedPath": imported} if imported else {}), **({"fileId": file_id} if file_id else {})}}


def test_the_movie_file_record_names_it_before_any_history_call(tmp_path, monkeypatch):
    for file in ({"sceneName": SCENE}, {"originalFilePath": f"Movie.2020.1080p.BluRay.x264-GRP/{SCENE}.mkv"},
                 {"originalFilePath": "Movie.2020.1080p.BluRay.x264-GRP/x.mkv"}, {"sceneName": "Movie (2020) Bluray-1080p"}):
        w = _w(tmp_path / str(len(file["originalFilePath"]) if "originalFilePath" in file else 0) / str(len(str(file))), monkeypatch)
        row = _named(w)
        c = Radarr(row["lib_path"], [_event("downloadFolderImported", "Movie.2020.1080p.BluRay.x264-HIST", "/x/" + os.path.basename(row["lib_path"]))], **file)
        _arrs(w, c)
        got = w.runner._exact_row(row)["release_name"]
        if "Bluray-1080p" in str(file.get("sceneName")):
            assert got.endswith("-HIST") and "/api/v3/history/movie" in c.asked  # no group in it: the history is asked
        else:
            assert got == SCENE and "/api/v3/history/movie" not in c.asked, file


def test_the_history_event_is_the_one_of_the_files_own_id_where_it_says_one(tmp_path, monkeypatch):
    w = _w(tmp_path, monkeypatch)
    row = _named(w)
    base = "/x/" + os.path.basename(row["lib_path"])
    c = Radarr(row["lib_path"], [_event("downloadFolderImported", "Movie.2020.1080p.BluRay.x264-OLD", base, file_id=54),
                                 _event("downloadFolderImported", SCENE, "/y/other-name.mkv", file_id=55)])
    _arrs(w, c)
    assert w.runner._exact_row(row)["release_name"] == SCENE


def test_the_name_comes_from_the_arrs_import_history_and_is_kept(tmp_path, monkeypatch):
    w = _w(tmp_path, monkeypatch)
    row = _named(w)
    base = os.path.basename(row["lib_path"])
    c = Radarr(row["lib_path"], [_event("grabbed", "Movie.2020.2160p.WEB-DL-NOPE"),
                                 _event("downloadFolderImported", "Movie.2019.1080p.BluRay-OLD", "/x/Old.mkv"),
                                 _event("downloadFolderImported", SCENE, "/x/" + base)])
    _arrs(w, c)
    assert w.runner._exact_row(row)["release_name"] == SCENE
    assert row["release_name"] == GROUPLESS, "the row itself is not changed"
    n = len(c.asked)
    assert w.runner._exact_row(row)["release_name"] == SCENE and len(c.asked) == n, "kept in memory"


def test_a_rename_or_grab_name_must_fit_the_title_and_year_and_no_name_goes_without_a_group(tmp_path, monkeypatch):
    w = _w(tmp_path, monkeypatch)
    row = _named(w)
    _arrs(w, Radarr(row["lib_path"], [_ev("grabbed", "Movie.2018.1080p.BluRay.x264-GRAB", size=row["size"]),
                                 _ev("movieFileRenamed", fileId=55, sourceRelativePath="Other.Film.2020.1080p.BluRay.x264-OLD.mkv"),
                                 _event("downloadFolderImported", GROUPLESS, file_id=55)]))
    assert w.runner._exact_row(row) == row


def _bound(tmp_path, monkeypatch, source):
    """The names a movie gets when ``source`` alone names this very file, once with the year of another release date and
    once with the title of another country."""
    for n, off in enumerate(("Movie.2018.1080p.BluRay.x264-GRP", "Ein.Film.2020.1080p.BluRay.x264-GRP")):
        w = _w(tmp_path / str(n), monkeypatch)
        mod = sys.modules[type(w.runner).__module__]  # the runner's own copy of the module
        row = _named(w)
        d = tmp_path / str(n) / "torrents"
        d.mkdir()
        monkeypatch.setattr(mod.torrent, "load_cfg", lambda d=d: mod.torrent.Cfg(torrent_dir=str(d)))
        monkeypatch.setattr(mod, "TWIN_TORRENTS", str(d / "none"))
        if source == "torrent":
            _torrent(d, off, row["size"])
        (d / "sizes.json").write_text(json.dumps({"x": {"size": row["size"], "names": [off] if source == "size" else []}, "y": {"size": 1, "names": ["No.2018.1080p.WEB.x264-NO"]}}))
        monkeypatch.setattr(mod, "SIZE_NAMES", str(d / "sizes.json"))
        c = Radarr(row["lib_path"], [_event("downloadFolderImported", off, file_id=55)] if source == "import" else [],
                   **({"originalFilePath": f"{off}/x.mkv"} if source == "record" else {}))
        _arrs(w, c)
        assert w.runner._exact_names(row) == [off], (source, off)
        assert "/api/v3/history/movie" in c.asked, "a record that fits only by its group still has the history asked"


def test_the_files_own_record_names_it_whatever_the_title_and_year(tmp_path, monkeypatch):
    _bound(tmp_path, monkeypatch, "record")


def test_the_import_event_of_the_files_own_id_names_it_whatever_the_title_and_year(tmp_path, monkeypatch):
    _bound(tmp_path, monkeypatch, "import")


def test_a_kept_torrent_of_exactly_the_size_names_it_whatever_the_title_and_year(tmp_path, monkeypatch):
    _bound(tmp_path, monkeypatch, "torrent")


def test_a_release_databases_name_for_exactly_this_size_names_it(tmp_path, monkeypatch):
    _bound(tmp_path, monkeypatch, "size")


def test_only_an_admitted_movie_without_a_group_is_looked_up(tmp_path, monkeypatch):
    w = _w(tmp_path, monkeypatch)
    row = _named(w)
    c = Radarr(row["lib_path"], [_event("downloadFolderImported", SCENE, "/x/" + os.path.basename(row["lib_path"]))])
    _arrs(w, c)
    for other in ({**row, "release_name": SCENE + "2"}, {**row, "id": "m2"}, {**row, "kind": "episode"}):
        assert w.runner._exact_row(other) == other
    assert c.asked == []


def test_an_arr_that_does_not_answer_leaves_the_row_alone_and_is_asked_again(tmp_path, monkeypatch):
    w = _w(tmp_path, monkeypatch)
    row = _named(w)
    c = Radarr(row["lib_path"], [], boom=True)
    _arrs(w, c)
    assert w.runner._exact_row(row) == row
    c.boom, c.history = False, [_event("downloadFolderImported", SCENE, "/x/" + os.path.basename(row["lib_path"]))]
    assert w.runner._exact_row(row)["release_name"] == SCENE


def test_the_name_comes_from_a_kept_torrent_of_exactly_the_size_and_nothing_else_of_it_is_read(tmp_path, monkeypatch, caplog):
    w = _w(tmp_path, monkeypatch)
    row = _named(w)
    d = tmp_path / "torrents"
    d.mkdir()
    _torrent(d, SCENE, row["size"])
    _torrent(d, "Movie.2020.1080p.WEB-DL.x264-WRONGSIZE", row["size"] + 1)
    _torrent(d, "Other.Film.2020.1080p.BluRay.x264-OTHER", row["size"], multi=True)  # another title: the exact size binds it
    twins = tmp_path / "twins"
    twins.mkdir()
    _torrent(twins, "Movie.2020.1080p.BluRay.x264-TWIN", row["size"])
    (d / "broken.torrent").write_bytes(b"not bencode")
    t = sys.modules[type(w.runner).__module__].torrent  # the runner's own copy of the module
    monkeypatch.setattr(t, "load_cfg", lambda: t.Cfg(torrent_dir=str(d)))
    monkeypatch.setattr(sys.modules[type(w.runner).__module__], "TWIN_TORRENTS", str(twins))
    _arrs(w, Radarr(row["lib_path"], []))
    with caplog.at_level(logging.DEBUG):
        got = w.runner._exact_row(row)
    assert sorted(w.runner._exact_names(row)) == sorted([SCENE, "Other.Film.2020.1080p.BluRay.x264-OTHER", "Movie.2020.1080p.BluRay.x264-TWIN"])
    assert "Movie.2020.1080p.BluRay.x264-TWIN" in w.runner.tor_index[1][row["size"]], "the second folder is read too"
    assert PASSKEY not in caplog.text and PASSKEY not in json.dumps(got) and "tracker" not in json.dumps(got)
    assert sorted(torrent.kept_names(str(d))[row["size"]]) == sorted([SCENE, "Other.Film.2020.1080p.BluRay.x264-OTHER"])


def test_a_multi_file_torrent_gives_its_folder_name(tmp_path):
    d = tmp_path
    _torrent(d, SCENE, 9_000_000_000, multi=True)
    assert torrent.kept_names(str(d)) == {9_000_000_000: [SCENE]}


# ---------------------------------------------------------------- _find_loose: the last tier

NAME = GROUPLESS
LOCAL = 1_000_000


def _rel(title, size, res=1080, i=[0]):
    i[0] += 1
    return nz.Release(title, f"g{i[0]}", size, "i", res, "l")


def _loose(found, name=NAME, **kw):
    return q._find_loose(found, name, q.identity({"title": "Movie", "year": 2020}), LOCAL, **kw)


def test_a_readable_listing_of_the_same_title_year_resolution_and_kind_at_1_00_to_1_12_is_a_candidate():
    good = _rel("Movie.2020.1080p.BluRay.x264-AAA", 1_040_000)
    bad = [_rel("Movie.2020.1080p.WEB-DL.DD5.1.H264-BBB", 1_040_000),  # another kind of source
           _rel("Movie.2020.2160p.BluRay.x265-CCC", 1_040_000, res=2160),  # another resolution
           _rel("Movie.2020.1080p.BluRay.x264-DDD", 1_130_000),  # over 1.12
           _rel("Movie.2020.1080p.BluRay.x264-DDE", 995_000),  # under 1.00
           _rel("Other.Film.2020.1080p.BluRay-EEE", 1_040_000),  # another film
           _rel("Movie.2019.1080p.BluRay-GGG", 1_040_000),  # another year
           _rel("Movie.2020.EXTENDED.1080p.BluRay-FFF", 1_040_000)]  # another cut
    assert _loose([*bad, good]) == [good]


def test_a_name_with_a_group_still_takes_no_readable_listing_of_another_group():
    assert _loose([_rel("Movie.2020.1080p.BluRay.x264-AAA", 1_040_000)], name=SCENE) == []


def test_at_most_two_such_listings_per_row_and_none_once_they_are_struck():
    found = [_rel(f"Movie.2020.1080p.BluRay.x264-G{i}", 1_030_000 + i * 1000) for i in range(3)]
    assert _loose(found) == found[:2]
    struck = {r.guid for r in found[:2]}
    assert _loose(found, is_bad=lambda r: r.guid in struck) == [], "the third is never tried: 2 NZBs per 30 days"


def test_the_source_kinds():
    assert [q.source_kind(n) for n in ("Movie (2020) WEBDL-1080p", "Movie.2020.1080p.AMZN.WEB-DL.DDP5.1", "Movie.2020.WEBRip.x264",
                                        "Movie.2020.1080p.BluRay.x264", "Movie.2020.2160p.UHD.BluRay.REMUX", "Movie (2020) Bluray-2160p",
                                        "Movie.2020.HDTV")] \
        == ["webdl", "webdl", "webrip", "bluray", "remux", "bluray", "hdtv"]


def test_qualify_takes_the_same_upload_under_another_readable_name_and_the_hash_decides(tmp_path):
    w = QWorld(tmp_path)
    try:
        setup_loose(w, title="Movie.2020.1080p.BluRay.x264-OTHER")
        row = {**w.row, "release_name": GROUPLESS}
        r = w.run(row=row)
        assert r.ok and r.steps["nzb"]["via"] == "loose", r.reasons
    finally:
        w.close()


# ---------------------------------------------------------------- more names, tried in turn

def _ev(kind, source=None, **data):
    return {"eventType": kind, "sourceTitle": source, "data": data}


def _many(w):
    row = _named(w)
    base = "/x/" + os.path.basename(row["lib_path"])
    size = row["size"]
    c = Radarr(row["lib_path"], [
        _ev("grabbed", "Movie.2020.1080p.WEB-DL.x264-FAR", size=int(size * 1.14)),
        _ev("grabbed", "Movie.2020.1080p.WEB-DL.x264-NEAR", size=int(size * 1.01)),
        _ev("grabbed", "Movie.2020.1080p.WEB-DL.x264-TOOBIG", size=int(size * 1.5)),
        _ev("movieFileRenamed", fileId=55, sourceRelativePath="Movie.2020.1080p.BluRay.x264-RENAMED/Movie.2020.1080p.BluRay.x264-RENAMED.mkv"),
        _ev("movieFileRenamed", fileId=99, sourceRelativePath="Movie.2020.1080p.BluRay.x264-OTHERFILE.mkv"),
        _ev("downloadFolderImported", "Movie.2020.1080p.BluRay.x264-BYID", importedPath=base, fileId=55)])
    _arrs(w, c)
    return row


def test_the_names_come_in_order_import_rename_grab_nearest_size_first_at_most_three(tmp_path, monkeypatch):
    w = _w(tmp_path, monkeypatch)
    row = _many(w)
    assert w.runner._exact_names(row) == ["Movie.2020.1080p.BluRay.x264-BYID", "Movie.2020.1080p.BluRay.x264-RENAMED",
                                          "Movie.2020.1080p.WEB-DL.x264-NEAR"]
    monkeypatch.setattr(sys.modules[type(w.runner).__module__], "EXACT_NAMES", 5)
    w.runner.exact_names.clear()
    assert w.runner._exact_names(row)[3:] == ["Movie.2020.1080p.WEB-DL.x264-FAR"], "too big a grab and another file's rename are left out"


def test_the_next_name_gets_its_turn_the_same_night_and_the_first_exact_copy_ends_it(tmp_path, monkeypatch):
    w = _w(tmp_path, monkeypatch)
    row = _many(w)
    asked = []

    def qual(r):
        asked.append(r["release_name"])
        return Q(r["release_name"].endswith("RENAMED"), [] if r["release_name"].endswith("RENAMED") else ["no_exact_nzb"])
    w.runner.deps.qualify = qual
    assert w.runner._qualify_named(row, {"ahead": True}).ok
    assert [a.split("-")[-1] for a in asked] == ["BYID", "RENAMED"]
    asked.clear()
    w.runner.deps.qualify = lambda r: (asked.append(1), Q(False, ["nzb_unsure"]))[1]  # not a miss: no other name
    assert w.runner._qualify_named(row, {}).reasons == ["nzb_unsure"] and len(asked) == 1
    asked.clear()
    w.runner.deps.qualify = lambda r: (asked.append(1), Q(False, ["no_exact_nzb"]))[1]
    assert w.runner._qualify_named(row, {}).reasons == ["no_exact_nzb"] and len(asked) == 3


def test_a_movie_miss_from_before_the_names_is_dropped_once_and_stays_dropped_after_a_restart(tmp_path, monkeypatch):
    w = _w(tmp_path, monkeypatch)
    mod = sys.modules[type(w.runner).__module__]
    old, new = mod.NAMES_FROM - 3600, mod.NAMES_FROM + 3600
    for id, kind in (("old", "movie"), ("new", "movie"), ("ep", "episode")):
        w.row(id, None, str(tmp_path / f"{id}.mkv"), kind=kind)
    w.state.kv["nzb_miss"] = {"old": old, "new": new, "ep": old}
    w.state.kv["nzb_ahead"] = {"old": [1, 2, old, "refused"]}
    w.runner._load_persisted(None)
    assert w.runner.nzb_miss == {"new": new, "ep": old} and w.state.kv["nzb_miss"] == {"new": new, "ep": old}
    assert w.state.kv["nzb_ahead"] == {}
    w.runner._note_nzb_miss(None, "old", {"kind": "movie"}, Q(False, ["no_exact_nzb"]), {}, new + 5)  # a fresh miss of the same movie
    w.runner._load_persisted(None)  # a restart
    assert set(w.runner.nzb_miss) == {"old", "new", "ep"}


def test_a_file_that_goes_only_with_two_twins_says_so_and_stays_when_they_are_not_there(tmp_path, monkeypatch):
    class Twins(Gate):
        def by_twins(self, row):
            return row["id"] in ("a", "b")

    w = _w(tmp_path, monkeypatch, Twins(movies=["a", "b"]))
    for i, id in enumerate("abc", 1):
        w.row(id, i, w.movie(i), "whole", kind="movie")
    w.cfg.only_paths = frozenset([w.movie(3), w.movie(2)])  # "b" is on the list: approved by hand, as it is
    asked, real = {}, w.runner.deps.qualify

    def qualify(row):
        asked[row["id"]] = "need_twins" in row
        return real(row)
    w.runner.deps.qualify = qualify
    for _ in range(3):
        w.run()
        w.clock.t += 60
    assert asked == {"a": True, "b": False, "c": False} and sorted(w.ops("demote")) == ["b", "c"]


def test_a_file_with_its_two_twins_goes_and_too_few_are_looked_for_again_in_a_week(tmp_path, monkeypatch):
    class Twins(Gate):
        def by_twins(self, row):
            return True

    w = _w(tmp_path, monkeypatch, Twins(movies=["a"]))
    w.row("a", 1, w.movie(1), "whole", kind="movie", twin_nzb_path="/n1", twin_remote_path="/r1",
          twin2_nzb_path="/n2", twin2_remote_path="/r2")
    w.cfg.only_paths = frozenset(["/nothing"])
    w.run()
    assert w.ops("demote") == ["a"] and "by_twins:a" in w.state.kv
    q = type("Q", (), {"reasons": ["few_identical_copies"]})()
    assert w.runner._note_nzb_miss(None, "a", w.state.rows["a"], q, {}, w.clock.t) and "a" in w.state.kv["nzb_miss"]


def test_a_setups_row_on_the_list_goes_through_the_twins_all_the_same(tmp_path, monkeypatch):
    w = _w(tmp_path, monkeypatch)
    w.row("a", 1, w.movie(1), "whole", kind="movie")
    w.cfg.only_paths = frozenset([w.movie(1)])
    (tmp_path / "twins.json").write_text('{"a": true}')
    monkeypatch.setattr(sys.modules[type(w.runner).__module__], "TEST_TWINS_FILE", str(tmp_path / "twins.json"))
    assert w.runner._needs_twins(w.state.rows["a"]) and not w.runner._needs_twins({**w.state.rows["a"], "id": "b"})
