"""offload.pickrules: the movie judge's axes (self-check cases from the report script)."""
import os
import sys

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
