"""offload.pickrules: the movie judge's axes (self-check cases from the report script)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from offload.pickrules import judge, name_english, name_sound  # noqa: E402


def ed(t, title):
    return frozenset({"extended"} if "extended" in t.lower() else ())


def lg(t, title):
    return frozenset({"german"} if "german" in t.lower() else ())


REC = {"title": "AVP", "cut": [], "lang": [], "res": 1080, "size": 10e9,
       "name": "AVP.2004.1080p.BluRay.DTS-HD.MA.5.1.x264-GRP",
       "ours": {"audioCodec": "DTS-HD MA", "audioChannels": 5.1, "videoDynamicRangeType": ""}}
UP = ["AVP.2004.2160p.UHD.BluRay.REMUX.DV.HDR.HEVC.TrueHD.7.1.Atmos-GRP", 2160, 60e9]
GL = ["AVP.2004.2160p.GERMAN.UHD.BluRay.REMUX.DTS-HD.MA.5.1-GRP", 2160, 50e9]


def test_upgrade_gains():
    lost, unk, gain = judge(REC, UP, ed, lg)
    assert not lost and not unk and {"2160p", "DV", "HDR", "7.1ch", "Atmos", "Remux"} <= set(gain)


def test_lossy_and_smaller():
    assert judge(REC, ["AVP.2004.1080p.WEB-DL.DDP5.1.H.264-GRP", 1080, 9e9], ed, lg)[0] == ["lossy"]
    lost = judge(REC, ["AVP.2004.1080p.BluRay.AAC2.0.x264-GRP", 1080, 3e9], ed, lg)[0]
    assert "2.0ch" in lost and "lossy" in lost and "smaller" in lost


def test_a_tiny_copy_is_smaller_at_a_higher_resolution_too():
    tiny = ["AVP.2004.2160p.BluRay.HDR10.x265.DTS-HD.MA.5.1-GRP", 2160, 5e9]
    assert judge(REC, tiny, ed, lg)[0] == ["smaller"]
    assert not judge(REC, [tiny[0], 2160, 9e9], ed, lg)[0]


def test_two_2160p_files_compare_by_plain_size_even_when_our_name_hides_the_codec():
    uhd = dict(REC, ours=dict(REC["ours"], videoDynamicRangeType="HDR10"), res=2160, size=28e9, name="X.2160p.HDR.DTS-HD.MA.5.1")
    new = ["X.2160p.UHD.BluRay.HDR.DTS-HD.MA.5.1.x265-GRP", 2160, 15e9]
    assert judge(uhd, new, ed, lg)[0] == ["smaller"]
    assert not judge(uhd, [new[0], 2160, 24e9], ed, lg)[0]


def test_hdr_layers():
    hd = dict(REC, ours={"audioCodec": "EAC3", "audioChannels": 5.1, "videoDynamicRangeType": "DV HDR10"},
              res=2160, name="X.2160p.DV.HDR.DDP5.1")
    assert judge(hd, ["X.2160p.WEB-DL.DDP5.1.HDR.H.265", 2160, 20e9], ed, lg)[0] == ["no DV"]
    lost, unk, _ = judge(hd, ["X.2160p.WEB-DL.DDP5.1.DV.H.265", 2160, 20e9], ed, lg)
    assert unk == ["hdr10?"] and not lost


def test_cut_and_upscale():
    lost = judge(REC, ["AVP.2004.Extended.2160p.AI.Upscale.HEVC.DTS-HD.MA.5.1-GRP", 2160, 30e9], ed, lg)[0]
    assert lost == ["cut:extended", "upscale"]


def test_english():
    assert judge(REC, GL, ed, lg)[0] == ["no English"]
    assert not judge(REC, ["AVP.2004.2160p.GERMAN.DL.UHD.BluRay.REMUX.DTS-HD.MA.5.1-GRP", 2160, 50e9], ed, lg)[0]
    assert not judge(dict(REC, lang=["german", "dual"]), UP, ed, lambda t, title: frozenset())[0]
    own = dict(REC, ours=dict(REC["ours"], audioLanguages="German"))
    assert not judge(own, GL, ed, lg)[0]
    own = dict(REC, ours=dict(REC["ours"], audioLanguages="English / German"))
    assert judge(own, GL, ed, lg)[0] == ["no English"]


def test_name_sound():
    assert name_sound("X.TrueHD.7.1.Atmos")["ch"] == 7.1
    assert name_sound("X.DTS-HD.MA.5.1")["ch"] == 5.1 and name_sound("X.DDP5.1")["ch"] == 5.1


def test_web_dl_is_not_dual_language():
    for name, english in (("X.2020.German.1080p.WEB-DL.x264-GRP", False), ("X 2020 German 1080p WEB DL x264", False),
                          ("X.2020.German.DL.1080p.WEB-DL.x264-GRP", True), ("X.2020.1080p.WEB-DL.x264-GRP", True)):
        assert name_english(name, lg(name, "")) is english, name


def test_our_unknown_resolution_is_never_taken_as_settled():
    assert "res?" in judge(dict(REC, res=0), UP, ed, lg)[1]


# ---- the 2160p releases of a season (uhd_picks)
EP = {"title": "Show", "cut": [], "lang": [], "res": 1080, "size": 1.5e9, "name": "Show.S01E01.1080p.WEB-DL.DDP5.1.Atmos.H.265-OLD",
      "ours": {"audioCodec": "EAC3 Atmos", "audioChannels": 5.1, "audioLanguages": "english", "videoDynamicRangeType": "HDR10"}}


@pytest.mark.parametrize("rest,gb,why", [
    ("WEB-DL.DDP5.1.Atmos.DV.HDR.H.265-A", 11, None),
    ("WEB-DL.DDPA5.1.HDR10+.H265-A", 11, None),
    ("UHD.BluRay.TrueHD.7.1.Atmos.HDR10.x265-A", 11, None),
    ("WEB-DL.DDP5.1.Atmos.DV.HDR.H.264-A", 11, "HEVC not named"),
    ("WEB-DL.DDP5.1.Atmos.DV.HDR.AV1-A", 11, "HEVC not named"),
    ("WEB-DL.DDP5.1.Atmos.DV.H.265-A", 11, "DV without HDR10"),
    ("WEB-DL.DDP5.1.Atmos.DV.HLG.H.265-A", 11, "DV without HDR10"),
    ("WEB-DL.DDP5.1.Atmos.H.265-A", 11, "no HDR named"),
    ("WEB-DL.DDP5.1.Atmos.10bit.H.265-A", 11, "worse than ours: no HDR"),
    ("WEB-DL.DDP5.1.HDR.H.265-A", 11, "worse than ours: no Atmos"),
    ("WEB-DL.DDP2.0.Atmos.HDR.H.265-A", 11, "no surround sound"),
    ("WEB-DL.HDR.H.265-A", 11, "sound not named"),
    ("GERMAN.WEB-DL.DDP5.1.Atmos.HDR.H.265-A", 11, "a dub alone or burned-in subtitles"),
    ("WEB-DL.DDP5.1.Atmos.DV.HDR.H.265.MP4-A", 11, "a whole disc or MP4"),
    ("WEB-DL.DDP5.1.Atmos.DV.HDR.H.265-A", 13, "over 15 GB per hour"),
    ("WEB-DL.DDP5.1.Atmos.HDR.H.265-NO", 11, "not proven"),
])
def test_which_2160p_release_suits_an_episode(rest, gb, why):
    from offload import pickrules as P
    t = f"Show.S01E01.2160p.{rest}"
    gate = lambda cls, sound: "not proven" if t.endswith("-NO") and (cls, sound) == (  # noqa: E731
        "mkv-hevc-10b-hdr10-none-prog-nocc-v1-uhd", ("eac3", "Dolby Digital Plus + Dolby Atmos")) else None
    assert P.uhd_unfit(t, gb * 1e9, 50 / 60, EP, gate) == why



def test_hdr10_plus_may_go_for_the_named_show_only_while_dolby_vision_and_hdr10_stay(monkeypatch):
    from offload import pickrules as P
    monkeypatch.setattr(P, "HDR10P_MAY_GO", {"named one"})
    ask = lambda title, rest: P.uhd_unfit(f"{title}.S01E01.2160p.WEB-DL.DDP5.1.Atmos.{rest}.H.265-A", 11e9, 50 / 60,  # noqa: E731
                                          {**EP, "title": title, "ours": {**EP["ours"], "videoDynamicRangeType": "DV HDR10Plus"}}, lambda *_: None)
    assert ask("Show", "DV.HDR") == "worse than ours: no HDR10+"
    assert ask("Named One", "DV.HDR") is None
    assert "no DV" in ask("Named One", "HDR10")

def test_ddpa_says_atmos_for_the_shows_only():
    from offload import pickrules as P
    ours = {**REC, "ours": {**REC["ours"], "audioCodec": "EAC3 Atmos"}}
    assert "no Atmos" in P.judge(ours, ["AVP.2004.2160p.WEB-DL.DDPA5.1.HDR.H.265-GRP", 2160, 20e9], ed, lg)[0]


def season(lines, n=4, **kw):
    """lines: {what follows the episode number: (its episodes, GB)} -> {episode: the names' groups, best first}"""
    from offload import pickrules as P
    eps = {k: (EP, 1.0, [(f"Show.S01E{k:02}.{t}", gb * 1e9) for t, (ks, gb) in lines.items() if k in ks]) for k in range(1, n + 1)}
    return {k: "".join(t.rsplit("-", 1)[1] for t, _ in rel) or why for k, (rel, why) in P.uhd_picks(eps, "Show", lambda *a: None, **kw).items()}


W = "2160p.WEB-DL.DDP5.1.Atmos.{}.H.265-{}"


def test_a_season_stays_with_one_release_line_and_gaps_are_filled():
    got = season({W.format("DV.HDR", "A"): ((1, 2, 3), 10), W.format("HDR", "B"): ((1, 2, 3, 4), 12), W.format("DV.HDR", "C"): ((4,), 14)})
    assert got == {1: "AB", 2: "AB", 3: "AB", 4: "BC"}  # C has one episode of four: behind B


def test_a_group_the_season_has_already_comes_first():
    lines = {W.format("DV.HDR", "A"): ((1, 2), 10), W.format("HDR", "B"): ((1, 2), 8)}
    assert season(lines, 2) == {1: "AB", 2: "AB"} and season(lines, 2, group="b") == {1: "BA", 2: "BA"}


def test_small_encodes_after_the_streams_and_remuxes_last():
    got = season({"2160p.UHD.BluRay.REMUX.TrueHD.7.1.Atmos.DV.HDR.HEVC-R": ((1, 2), 14), W.format("DV.HDR", "S"): ((1, 2), 2),
                  W.format("HDR", "B"): ((1, 2), 7)}, 2)
    assert got == {1: "BSR", 2: "BSR"}


def test_a_repack_goes_before_the_first_try():
    from offload import pickrules as P
    names = [("Show.S01E01." + W.format("HDR", "A"), 9e9), ("Show.S01E01.REPACK." + W.format("HDR", "A"), 8.9e9)]
    assert P.uhd_picks({1: (EP, 1.0, names)}, "Show", lambda *a: None)[1] == (names[::-1], "")


def test_one_release_is_not_enough_and_the_reasons_are_said():
    got = season({W.format("DV.HDR", "A"): ((1,), 10), W.format("DV", "B"): ((2,), 10), W.format("DV.HDR", "C"): ((2,), 20)}, 3)
    assert "one suitable 2160p release only" in got[1] and "among 2: DV without HDR10 (1), over 15 GB per hour (1)" in got[2] and "is listed" in got[3]
