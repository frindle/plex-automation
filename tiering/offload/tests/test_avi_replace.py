"""An .avi of ours (no GPU rebuild) replaced by an offloadable .mkv: the pick rule, the shows named in the plan file, the import, the undo.
The worlds are the fakes of test_tvqueue and test_born."""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_born as TB  # noqa: E402
import test_tvqueue as TV  # noqa: E402

_forget_lazy_imports = TB._forget_lazy_imports

GB = 1e9
E = "Show.S01E{n:02}."
P1080, P720, SD, GOOD = E + "1080p.WEB-DL.DD5.1.H.265-A", E + "720p.HDTV.x264-B", E + "DVDRip.x264-C", E + "1080p.WEB.x265-E"


# ---- the pick

def pick(*names, size=0.4 * GB, gate=lambda cls, sound: None, **ours):
    from offload import pickrules
    rec = {"title": "Show", "name": "Show.S01E01.HDTV.XviD-OLD", "size": size, "res": 480, "cut": [], "lang": [],
           "ours": {"audioCodec": "MP3", "audioChannels": 2.0, "audioLanguages": "english", **ours}}
    (got, why), = pickrules.avi_picks({1: (rec, 0.75, [(t.format(n=1), int(z * GB)) for t, z in names])}, gate).values()
    return [(t, z / GB) for t, z in got], why


def test_only_1080p_hevc_is_picked_first_and_as_a_way_back():
    got, why = pick((SD, 0.5), (P720, 1.2), (E + "720p.WEB.x265-E", 0.7), (E + "1080p.WEB.H.264-F", 1.1), (P1080, 1.45), (GOOD, 0.7), (E + "1080p.WEB.x265-G", 4))
    assert [z for _, z in got] == [0.7, 1.45] and why == ""  # 1.45 GB keeps 81 %: behind a smaller one
    got, why = pick((P1080, 4), (P1080, 3), (P720, 1))
    assert got == [] and "it would keep more on disk than 85 % of our file (2)" in why and "not 1080p HEVC (1)" in why


def test_one_1080p_hevc_release_is_enough_the_way_back_is_our_own_file():
    assert pick((GOOD, 1.2), (P720, 1)) == ([(GOOD.format(n=1), 1.2)], "")


def test_a_season_stays_with_one_group():
    from offload import pickrules
    rec = {"title": "Show", "name": "Show.HDTV.XviD-OLD", "size": 0.4 * GB, "res": 480, "cut": [], "lang": [], "ours": {"audioChannels": 2}}
    name = "Show.S01E{}.{}p.WEB.H.265-{}".format
    eps = {1: [("A", 1080, 1.2), ("B", 1080, 1)], 2: [("C", 1080, 1.2), ("B", 1080, 1)], 3: [("B", 720, 1), ("A", 1080, 1.1), ("C", 1080, 1)]}

    def first(group=None):
        got = pickrules.avi_picks({k: (rec, 0.75, [(name(f"0{k}", r, g), int(z * GB)) for g, r, z in v]) for k, v in eps.items()}, lambda c, s: None, group)
        return [got[k][0][0][0][-1].upper() for k in eps]
    assert first() == ["A", "C", "A"]
    assert first("b") == ["B", "B", "A"]  # its 720p release is none
    assert first("c") == ["A", "C", "C"]


@pytest.mark.parametrize("name,size,why", [
    (E + "DVDRip.XviD-X", 0.4, "not 1080p HEVC"), (E + "2160p.WEB.H.265-X", 3, "not 1080p HEVC"), (E + "1080i.HDTV.H.265-X", 3, "interlaced"),
    (E + "GERMAN.1080p.WEB.H.265-X", 2, "dub alone"), (P1080, 5.5, "over 5 GB"), (P1080, 0.1, "smaller"), (E + "1080p.WEB.HDR.H.265-X", 2, "HDR")])
def test_what_is_not_picked(name, size, why):
    assert pick((name, size), (GOOD, 1))[0] == [(GOOD.format(n=1), 1)]
    assert why in pick((name, size))[1]


def test_our_channels_and_a_closed_format():
    two = (P1080, 1.2), (E + "1080p.WEB-DL.DD5.1.H.265-D", 1.2)
    assert len(pick(*two, (GOOD, 1), audioChannels=5.1)[0]) == 2  # the third names no sound
    assert len(pick(*two, (GOOD, 1))[0]) == 3
    asked = []
    assert "closed" in pick(*two, gate=lambda cls, sound: asked.append((cls, sound)) or "closed")[1]
    assert asked[0] == ("mkv-hevc-8b-sdr-none-prog-nocc-v1-hd", ("ac3", None))


# ---- the queue

def shows(tmp_path, monkeypatch, named, tags=(), rels=((P1080, 1.2), (P720, 1))):
    """Show 3, not tagged: episodes 1 and 2 are .avi files, 3 is not."""
    names = [(t.format(n=n), z) for n in (1, 2, 3) for t, z in rels]
    w = TV.T(tmp_path, monkeypatch, {1: {}, 2: {}, 3: {}}, names)
    w.sonarr.tags = list(tags)
    file, row_of, asked = w.sonarr.file, w.live.row_of, []
    w.sonarr.file = lambda k: {
        **file(k), "path": f"/m/{k}" + (".avi" if k < 3 and k not in w.live.swapped else ".mkv"), "size": 0.4 * GB, "sceneName": f"Show.S01E0{k}.HDTV.XviD-OLD",
        "quality": {"quality": {"resolution": 480}}, "mediaInfo": {"runTime": "45:00", "resolution": "624x352", "audioCodec": "MP3", "audioChannels": 2}}
    w.live.row_of = lambda f: {**row_of({**f, "path": os.path.splitext(f["path"])[0]}), "release_name": "Show.480p"}

    def search(site, ages=None, **q):
        asked.append(q)
        return [TV.NS(title=t, size=int(z * GB), link=site + t, guid=t, resolution=1080, tvdbid=9, passworded=False) for t, z in names]
    w.live.ix.search_indexer = search
    (tmp_path / "plan.json").write_text(json.dumps({"gb_per_day": 100, "movies": [], **named}))
    return w, asked


def test_only_the_avi_episodes_of_a_named_show_are_swapped(tmp_path, monkeypatch):
    w, asked = shows(tmp_path, monkeypatch, {"avi_shows": ["0-3"]})
    got = w.rounds()
    assert [r[-1] for r in w.live.runs] == [P1080.format(n=1), P1080.format(n=2)] and set(got) == {"E01", "E02"}
    assert {s for s, _ in got.values()} == {"done"}
    assert asked == [{"tvdb_id": 9, "season": 1, "cat": "5010,5030,5040"}] * 2  # once a search site
    assert [x[1] for x in w.st.kv_get(w.db, "swap_bytes", [])] == [int(1.2 * GB * 0.2) + (32 << 20)] * 2
    w.t[0] += 3600
    assert w.rounds(1) == got  # an hour later they are .mkv files: still on record


def test_an_episode_with_only_bigger_releases_waits_and_says_so(tmp_path, monkeypatch):
    w, _ = shows(tmp_path, monkeypatch, {"avi_shows": ["0-3"]}, rels=((P1080, 4), (P720, 1.6)))
    got = w.rounds()
    assert not w.live.runs and not w.q.eps and got["E01"][0] == "waits" and "it would keep more on disk" in got["E01"][1]


def test_when_the_1080p_hevc_release_is_refused_the_episode_waits_and_no_other_format_is_taken(tmp_path, monkeypatch):
    w, _ = shows(tmp_path, monkeypatch, {"avi_shows": ["0-3"]}, rels=((P1080, 1.2), (E + "1080p.WEB.H.264-F", 1.1), (P720, 1), (P720 + "2", 1)))
    w.rounds(3, movies_ready=True)
    w.q.put("0-1", refused=[w.sq.norm(P1080.format(n=1))])  # as a broken import says it
    assert w.q.check("0-1", w.q.eps["0-1"])[:2] == ("waits", "no 1080p HEVC release left, our file stays")
    w.t[0] += 3600
    got = w.rounds(6)
    assert [r[-1] for r in w.live.runs] == [P1080.format(n=2)]
    assert got["E01"] == ("waits", "no suitable 1080p HEVC release among 3: not 1080p HEVC (3)")


def test_the_group_of_the_seasons_swapped_episodes_goes_first(tmp_path, monkeypatch):
    w, _ = shows(tmp_path, monkeypatch, {"avi_shows": ["0-3"]}, rels=((P1080, 1.2), (E + "1080p.WEB.H.265-B", 1)))
    w.q.put("0-3", state="done", release="Show.S01E03.720p.WEB.H.264-B")
    w.q.round(movies_ready=True)
    assert [e["releases"][0][0][-1] for e in w.q.eps.values()] == ["B", "B"]


@pytest.mark.parametrize("named", [{}, {"avi_shows": []}, {"avi_shows": ["1-3", "0-33"]}])
def test_a_show_that_is_not_named_is_left_alone(tmp_path, monkeypatch, named):
    w, asked = shows(tmp_path, monkeypatch, named)
    for _ in range(4):
        w.q.round()
    assert not w.live.runs and not asked and not w.q.eps and not w.q.recs


def test_a_show_taken_off_the_plan_file_is_not_swapped_any_more(tmp_path, monkeypatch):
    w, _ = shows(tmp_path, monkeypatch, {"avi_shows": ["0-3"]})
    w.rounds(2, movies_ready=True)
    (tmp_path / "plan.json").unlink()
    w.t[0] += 3600
    w.q.round()
    assert not w.live.runs and not w.q.eps


def test_a_show_taken_out_between_two_looks_is_not_swapped(tmp_path, monkeypatch):
    w, _ = shows(tmp_path, monkeypatch, {"avi_shows": ["0-3"]})
    w.rounds(3, movies_ready=True)
    assert [r["state"] for r in w.q.recs.values()] == ["ready", "ready"]
    (tmp_path / "plan.json").write_text(json.dumps({"gb_per_day": 100, "movies": [], "avi_shows": []}))
    w.rounds(3)
    assert not w.live.runs and w.q.eps


def test_a_plan_file_that_cannot_be_read_does_not_end_a_halt(tmp_path, monkeypatch):
    w, _ = shows(tmp_path, monkeypatch, {"avi_shows": ["0-3"]})
    w.rounds(3, movies_ready=True)
    w.q.stop_swaps("a swap failed its proof")
    good = (tmp_path / "plan.json").read_text()
    for text in ("{", good):
        (tmp_path / "plan.json").write_text(text)
        w.t[0] += 3600
        w.rounds(2)
    assert w.q.halt["halted"] and not w.live.runs


# ---- the import and the way back

OURS = {"duration_s": 2600.0, "width": 624, "height": 352, "res": 360, "vcodec": "mpeg4", "hdr": [], "audio": [None], "subs": [], "subs_forced": [],
        "audio_tracks": [{"lang": None, "channels": 2, "codec": "mp3", "lossless": False}]}
NEW = {**OURS, "duration_s": 2609.0, "width": 1920, "height": 1080, "res": 1080, "vcodec": "hevc", "audio": ["eng", "spa"], "subs": ["eng"],
       "audio_tracks": [{"lang": x, "channels": 6, "codec": "ac3", "lossless": False} for x in ("eng", "spa")]}


def avi_world(tmp_path, monkeypatch, **kw):
    w = TB.R2.local_world(tmp_path, monkeypatch, **kw)
    avi = os.path.splitext(w.lib)[0] + ".avi"
    os.rename(w.lib, avi)
    with w.db:
        w.db.execute("UPDATE files SET lib_path=?", (avi,))
    w.lib, w.row = avi, w.st.get(w.db, TB.OLD)
    return w


class Sonarr(TB.Sonarr):
    def get(self, path, **q):
        got = super().get(path, **q)
        if path == "/api/v3/episode/7":
            got["episodeFile"]["path"] = "/movies/Movie.avi"
        return got


def episode(tmp_path, monkeypatch, **kw):
    monkeypatch.setattr(TB, "OURS", {**OURS, **kw.pop("ours", {})})
    return TB.episode(tmp_path, monkeypatch, Sonarr(tags=[]), new={**NEW, **kw.pop("new", {})}, base=kw.pop("base", avi_world), **{"name": "Show.S02E07.1080p-GRP", **kw})


def test_an_avi_episode_becomes_an_mkv_passes_the_proofs_comparison_and_can_be_undone(tmp_path, monkeypatch):
    from offload import swapproof
    rc, w = episode(tmp_path, monkeypatch)
    new = dict(w.db.execute("SELECT * FROM files WHERE id!=?", (TB.OLD,)).fetchone())
    assert rc == 0 and os.listdir(tmp_path / "lib") == ["Movie.mkv"] and new["lib_path"].endswith("Movie.mkv") and new["state"] == "offloaded"
    assert open(w.held, "rb").read() == b"the local original"
    assert swapproof.compare(OURS, NEW, w.deps) is None
    assert w.sub.undo_substitute(w.db, new["id"], w.deps).ok
    assert os.listdir(tmp_path / "lib") == ["Movie.avi"] and open(w.lib, "rb").read() == b"the local original"


@pytest.mark.parametrize("kw,why", [
    ({"new": {"duration_s": 2700.0}}, "another cut"),
    ({"new": {"res": 240}}, "another resolution"),
    ({"new": {"audio": ["spa"], "audio_tracks": [{"lang": "spa", "channels": 6}]}}, "not English"),
    ({"new": {"audio_tracks": [{"lang": "eng", "channels": 1}, {"lang": "spa", "channels": 6}]}}, "channels"),
    ({"new": {"res": 2160}, "ours": {"audio": ["eng"], "audio_tracks": [{"lang": "eng", "channels": 2, "codec": "mp3", "lossless": False}]}}, "hevc 2160, not HEVC 1080"),
    ({"new": {"res": 720}}, "hevc 720, not HEVC 1080"),
    ({"new": {"vcodec": "h264"}}, "h264 1080, not HEVC 1080"),  # sold as HEVC, and it is not
    ({"name": "Show.S02E07.2160p-GRP"}, "hevc 1080, not HEVC 2160"),  # sold as 2160p, and it is not
    ({"proven": "format not proven: x"}, "format not proven"),
    ({"sound": {"ok": False, "why": "no match"}}, "not our episode's"),
])
def test_an_avi_stays_when_the_release_is_not_as_good(tmp_path, monkeypatch, kw, why):
    rc, w = episode(tmp_path, monkeypatch, **kw)
    said = [e["detail"]["reason"] for e in w.st.events(w.db, TB.OLD) if e["kind"] == "substitute_failed"]
    assert rc == 1 and len(said) == 1 and said[0].startswith(w.sub.UNFIT) and why in said[0]
    assert os.listdir(tmp_path / "lib") == ["Movie.avi"] and open(w.lib, "rb").read() == b"the local original" and not w.sub.undo_all(w.db)


@pytest.mark.parametrize("proven", [None, "format not proven: x"])
def test_an_avi_film_is_held_to_the_same_bar_and_may_be_h264(tmp_path, monkeypatch, proven):
    from offload import classgate, switch_live
    w = TB.upgraded(tmp_path, monkeypatch, base=avi_world)
    w.movie["movieFile"] = {"path": "/movies/Movie.avi"}
    with w.db:
        w.db.execute("UPDATE files SET kind='movie', play_ms=2600000")
    w.deps.probe = lambda b: {**NEW, "vcodec": "h264"} if b and TB.TS.DATA.startswith(b[:9]) else OURS
    monkeypatch.setattr(classgate, "file_why", lambda stub: proven)
    monkeypatch.setattr(switch_live, "default_map", lambda *a: {"ok": True, "new_s": 300.0, "why": "ok"})
    r = TB.run(w, title="Movie.2000.1080p.WEB-GRP")
    assert r.ok is (proven is None) and os.listdir(tmp_path / "lib") == ["Movie.avi" if proven else "Movie.mkv"], r.reason


# ---- only the approved episodes

def test_only_the_episodes_named_in_the_plan_file_are_swapped(tmp_path, monkeypatch):
    w, asked = shows(tmp_path, monkeypatch, {"avi_shows": ["0-3"], "avi_episodes": {"0-3": ["s01e02"], "0-9": ["S01E01"]}})
    got = w.rounds()
    assert [r[-1] for r in w.live.runs] == [P1080.format(n=2)]
    assert got["E01"] == ("no", "not approved yet") and got["E02"][0] == "done" and len(asked) == 2


@pytest.mark.parametrize("listed", [{"0-3": []}, {"0-3": None}, {"0-3": "S01E01"}, ["0-3"], None])
def test_an_empty_or_malformed_episode_list_approves_nothing(tmp_path, monkeypatch, listed):
    w, asked = shows(tmp_path, monkeypatch, {"avi_shows": ["0-3"], "avi_episodes": listed})
    for _ in range(4):
        w.q.round()
    assert not w.live.runs and not asked and not w.q.eps


def test_an_episode_taken_off_the_list_between_two_looks_is_not_swapped(tmp_path, monkeypatch):
    plan = {"avi_shows": ["0-3"], "avi_episodes": {"0-3": ["S01E01", "S01E02"]}}
    w, _ = shows(tmp_path, monkeypatch, plan)
    w.rounds(3, movies_ready=True)
    assert [r["state"] for r in w.q.recs.values()] == ["ready", "ready"]
    plan["avi_episodes"]["0-3"] = ["S01E02"]
    (tmp_path / "plan.json").write_text(json.dumps({"gb_per_day": 100, "movies": [], **plan}))
    w.rounds(4)
    assert [r[-1] for r in w.live.runs] == [P1080.format(n=2)]


# ---- what lies beside the .avi, and a sound that was not read

class Arr:
    answer = "pending"

    def check(self, row, share, size):
        return self.answer


def test_subtitles_the_arr_throws_out_with_the_old_name_come_back(tmp_path, monkeypatch):
    """Sonarr and Radarr see the .avi gone and move the files they tracked for it to their recycle bin."""
    lib, arr = tmp_path / "lib", Arr()
    beside = {"Movie.en.srt": b"words", "Movie.nfo": b"facts", "Movie 2.srt": b"another film's"}

    def world(*a, **kw):
        w = avi_world(*a, **kw)
        for n, b in beside.items():
            (lib / n).write_bytes(b)
        w.deps.arr = arr
        return w

    def scan():  # the arr's rescan, then our next pass
        for n in ("Movie.en.srt", "Movie.nfo"):
            (lib / n).unlink()
        assert w.sub.settle_arr(w.db, w.deps) == 0 and not (lib / "Movie.nfo").exists()
        arr.answer = "synced"
        assert w.sub.settle_arr(w.db, w.deps) == 1
        arr.answer = "pending"
        assert {n: (lib / n).read_bytes() for n in beside} == beside and not [n for n in os.listdir(tmp_path / "stubs") if ".beside" in n]
    rc, w = episode(tmp_path, monkeypatch, base=world, sound={"ok": True, "new_s": 300.0, "why": "ok"})
    new = dict(w.db.execute("SELECT * FROM files WHERE id!=?", (TB.OLD,)).fetchone())
    assert rc == 0 and sorted(os.listdir(lib)) == sorted([*beside, "Movie.mkv"])
    scan()
    assert w.sub.undo_substitute(w.db, new["id"], w.deps).ok
    scan()
    assert sorted(os.listdir(lib)) == sorted([*beside, "Movie.avi"])


def test_a_sound_that_could_not_be_read_does_not_strike_the_release(tmp_path, monkeypatch):
    rc, w = episode(tmp_path, monkeypatch, sound={"ok": False, "why": "read_failed"})
    said = [e["detail"]["reason"] for e in w.st.events(w.db, TB.OLD) if e["kind"] == "substitute_failed"]
    assert rc == 1 and len(said) == 1 and "cannot be imported or read" in said[0] and w.sub.UNFIT not in said[0]
    assert os.listdir(tmp_path / "lib") == ["Movie.avi"]
