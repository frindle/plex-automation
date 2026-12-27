"""probe.parse on ffmpeg's own wording: run time, picture class, and per track language, codec,
channels and losslessness (what decides whether a release may replace another)."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from tiering.offload import probe  # noqa: E402

SCOPE_UHD = """Input #0, matroska,webm, from 'pipe:0':
  Duration: 02:01:33.12, start: 0.000000, bitrate: N/A
  Stream #0:0: Video: hevc (Main 10), yuv420p10le(tv, bt2020nc/bt2020/smpte2084), 3840x1600 [SAR 1:1 DAR 12:5], 23.98 fps, 23.98 tbr, 1k tbn (default)
  Stream #0:1(eng): Audio: truehd, 48000 Hz, 7.1, s32 (24 bit) (default)
  Stream #0:2(eng): Audio: ac3, 48000 Hz, 5.1(side), fltp, 640 kb/s
  Stream #0:3(eng): Audio: dts (DTS-HD MA), 48000 Hz, 5.1(side), s32p (24 bit)
  Stream #0:4(fre): Audio: aac (LC), 48000 Hz, stereo, fltp
  Stream #0:5(eng): Subtitle: subrip (srt)
  Stream #0:6(eng): Subtitle: hdmv_pgs_subtitle (pgssub), 1920x1080
  Stream #0:7: Video: mjpeg (Progressive), yuvj420p(pc, bt470bg/unknown/unknown), 600x900 [SAR 1:1 DAR 2:3], 90k tbr, 90k tbn (attached pic)
"""

TS_IDS = """Input #0, mpegts, from 'pipe:0':
  Duration: 01:30:00.00, start: 1.400000, bitrate: 20000 kb/s
  Stream #0:0[0x1011]: Video: h264 (High), yuv420p(progressive), 1920x1080 [SAR 1:1 DAR 16:9], 23.98 fps
  Stream #0:1[0x1100](ger): Audio: ac3, 48000 Hz, 5.1(side), fltp, 448 kb/s
  Stream #0:2[0x1101]: Audio: aac (LC), 48000 Hz, mono, fltp
"""


def test_a_scope_uhd_file_in_ffmpegs_words():
    f = probe.parse(SCOPE_UHD)
    assert f["duration_s"] == pytest.approx(7293.12)
    assert (f["width"], f["height"], f["res"]) == (3840, 1600, 2160)  # the cover art is no picture
    assert [(t["codec"], t["channels"], t["lossless"], t["lang"]) for t in f["audio_tracks"]] == [
        ("truehd", 8, True, "eng"), ("ac3", 6, False, "eng"), ("dts", 6, True, "eng"),
        ("aac", 2, False, "fra")]
    assert f["audio"] == ["eng", "eng", "eng", "fra"]
    assert f["subs"] == ["eng", "eng"]


FORCED = """Input #0, matroska,webm, from 'pipe:0':
  Duration: 01:40:00.00, start: 0.000000, bitrate: N/A
  Stream #0:0: Video: h264 (High), yuv420p, 1920x1080 [SAR 1:1 DAR 16:9], 23.98 fps
  Stream #0:1(eng): Audio: ac3, 48000 Hz, 5.1(side), fltp
  Stream #0:2(eng): Subtitle: subrip (srt) (default) (forced)
  Stream #0:3(eng): Subtitle: subrip (srt)
    Metadata:
      title           : English Full
  Stream #0:4(fre): Subtitle: subrip (srt)
    Metadata:
      title           : Francais FORCED
  Stream #0:5(spa): Subtitle: subrip (srt)
    Metadata:
      title           : Spanish
"""


def test_forced_subtitle_tracks_by_flag_and_by_title_and_subs_is_unchanged():
    f = probe.parse(FORCED)
    assert f["subs"] == ["eng", "eng", "fra", "spa"]
    assert f["subs_forced"] == ["eng", "fra"]
    assert probe.parse(SCOPE_UHD)["subs_forced"] == []


def test_stream_ids_and_untagged_tracks():
    f = probe.parse(TS_IDS)
    assert f["res"] == 1080
    assert [(t["lang"], t["channels"]) for t in f["audio_tracks"]] == [("deu", 6), (None, 1)]


@pytest.mark.parametrize("w,h,res", [
    (1920, 800, 1080), (1920, 1080, 1080), (3840, 1600, 2160), (3840, 2160, 2160),
    (1280, 720, 720), (1280, 534, 720), (720, 480, 480), (720, 576, 480), (None, 1080, 1080),
    (1920, None, 1080), (None, None, None),
])
def test_resolution_class(w, h, res):
    assert probe.res_class(w, h) == res


@pytest.mark.parametrize("layout,n", [("mono", 1), ("stereo", 2), ("5.1(side)", 6), ("7.1", 8),
                                      ("5.1", 6), ("6 channels", 6), ("quad", 4), ("weird", None)])
def test_channel_count(layout, n):
    assert probe.channel_count(layout) == n


def test_nothing_readable_gives_nothing():
    f = probe.parse("pipe:0: Invalid data found when processing input")
    assert f["duration_s"] is None and f["audio_tracks"] == [] and f["res"] is None


@pytest.mark.parametrize("line,lossless", [
    ("flac, 48000 Hz, stereo, s16", True), ("pcm_s24le, 48000 Hz, 5.1, s32", True),
    ("eac3, 48000 Hz, 5.1(side), fltp", False), ("dts (DTS), 48000 Hz, 5.1, fltp", False),
    ("dts (DTS-HD MA), 48000 Hz, 7.1, s32p", True), ("opus, 48000 Hz, stereo, fltp", False)])
def test_lossless_codecs(line, lossless):
    f = probe.parse(f"  Stream #0:1(eng): Audio: {line}\n")
    assert f["audio_tracks"][0]["lossless"] is lossless


@pytest.mark.parametrize("line,objects", [
    ("eac3 (Dolby Digital Plus + Dolby Atmos), 48000 Hz, 5.1(side), fltp, 1024 kb/s", True),
    ("truehd (Dolby TrueHD + Dolby Atmos), 48000 Hz, 7.1, s32 (24 bit)", True),
    ("dts (dca) (DTS-HD MA + DTS:X), 48000 Hz, 7.1, s32p (24 bit)", True),
    ("eac3, 48000 Hz, 5.1(side), fltp", False), ("dts (dca) (DTS-HD MA), 48000 Hz, 7.1, s32p", False)])
def test_atmos_and_dtsx_are_seen(line, objects):
    f = probe.parse(f"  Stream #0:1(eng): Audio: {line}\n")
    assert f["audio_tracks"][0]["objects"] is objects


DV_P8 = """Input #0, matroska,webm, from 'pipe:0':
  Duration: 00:54:22.55, start: 0.000000, bitrate: N/A
  Stream #0:0: Video: hevc (Main 10), yuv420p10le(tv, bt2020nc/bt2020/smpte2084), 3840x2160, 23.98 fps (default)
    Side data:
      DOVI configuration record: version: 1.0, profile: 8, level: 6, rpu flag: 1, el flag: 0, bl flag: 1, compatibility id: 1
  Stream #0:1(eng): Audio: eac3, 48000 Hz, 5.1(side), fltp, 768 kb/s (default)
"""

DV_P5 = """Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'pipe:0':
  Duration: 00:54:22.55, start: 0.000000, bitrate: N/A
  Stream #0:0[0x1](und): Video: hevc (Main 10) (dvh1 / 0x31687664), yuv420p10le(tv), 3840x2160, 23.98 fps (default)
  Stream #0:1[0x2](eng): Audio: eac3 (ec-3 / 0x332D6365), 48000 Hz, 5.1(side), fltp, 768 kb/s (default)
"""


@pytest.mark.parametrize("text,expect", [
    (SCOPE_UHD, ["pq"]),
    (DV_P8, ["pq", "dv"]),
    (DV_P5, ["dv"]),
    ("  Stream #0:0: Video: h264 (High), yuv420p(tv, bt709), 1920x1080, 23.98 fps\n", []),
    ("  Stream #0:0: Video: hevc (Main 10), yuv420p10le(tv, bt2020nc/bt2020/arib-std-b67), "
     "3840x2160\n", ["hlg"]),
    ("  Stream #0:0(eng): Audio: aac (LC), 48000 Hz, stereo\n", None),  # no picture: unread
])
def test_hdr_layers(text, expect):
    assert probe.parse(text)["hdr"] == expect


def test_side_data_of_a_later_stream_is_not_the_pictures():
    text = ("  Stream #0:0: Video: h264 (High), yuv420p, 1920x1080, 23.98 fps\n"
            "  Stream #0:1(eng): Audio: eac3, 48000 Hz, 5.1(side), fltp\n"
            "      DOVI configuration record: version: 1.0, profile: 8\n")
    assert probe.parse(text)["hdr"] == []


@pytest.mark.parametrize("text,expect", [
    (DV_P8, "hevc"), (DV_P5, "hevc"),
    ("  Stream #0:0: Video: h264 (High), yuv420p(tv, bt709), 1920x1080, 23.98 fps\n", "h264"),
    ("  Stream #0:0: Video: av1 (Main), yuv420p10le(tv), 1920x1080\n", "av1"),
    ("  Stream #0:0(eng): Audio: aac (LC), 48000 Hz, stereo\n", None),
])
def test_video_codec(text, expect):
    assert probe.parse(text)["vcodec"] == expect


# the planned release of row 1e5babf2 as ffmpeg printed it (job 1144): the DTS-HD MA profile is
# the second bracket, and the commentaries are marked by disposition or only by their title
ROW_1E5 = """Input #0, matroska,webm, from 'pipe:0':
  Duration: 01:33:41.02, start: 0.000000, bitrate: N/A
  Stream #0:0: Video: hevc (Main 10), yuv420p10le(tv, bt2020nc/bt2020/smpte2084), 3840x2160, 23.98 fps (default)
  Stream #0:1(eng): Audio: flac, 48000 Hz, stereo, s32 (24 bit)
  Stream #0:2(eng): Audio: dts (dca) (DTS-HD MA), 48000 Hz, 5.1(side), s32p (24 bit) (default)
  Stream #0:3(eng): Audio: ac3, 48000 Hz, stereo, fltp, 192 kb/s (comment)
  Stream #0:4(eng): Audio: ac3, 48000 Hz, stereo, fltp, 192 kb/s
    Metadata:
      title           : Commentary with the writers
  Stream #0:5(eng): Subtitle: subrip (srt)
"""


def test_dts_hd_ma_in_the_second_bracket_is_lossless_and_commentaries_are_marked():
    t = probe.parse(ROW_1E5)["audio_tracks"]
    assert [(x["codec"], x["channels"], x["lossless"], x["commentary"]) for x in t] == [
        ("flac", 2, True, False), ("dts", 6, True, False), ("ac3", 2, False, True),
        ("ac3", 2, False, True)]


def test_a_chapter_or_attachment_title_never_marks_the_last_sound_track_as_commentary():
    text = """Input #0, matroska,webm, from 'pipe:0':
  Duration: 01:38:00.00, start: 0.000000, bitrate: 1000 kb/s
  Stream #0:0: Video: hevc (Main 10), yuv420p10le(tv, bt2020nc/bt2020/smpte2084), 3840x2160
  Stream #0:1(eng): Audio: truehd, 48000 Hz, 7.1, s32 (24 bit)
  Stream #0:2: Attachment: ttf
    Metadata:
      title           : Commentary font
  Chapters:
    Chapter #0:0: start 0.000000, end 300.000000
      Metadata:
        title           : Commentary intro
"""
    f = probe.parse(text)
    assert [t["commentary"] for t in f["audio_tracks"]] == [False]


@pytest.mark.parametrize("pix,expect", [("yuv420p10le(tv, bt709)", 10), ("yuv420p(tv, bt709)", 8),
                                        ("yuv420p12le", 12), ("", None)])
def test_bit_depth_from_the_pixel_format(pix, expect):
    text = f"  Stream #0:0: Video: hevc (Main 10), {pix}, 1920x1080, 23.98 fps\n"
    assert probe.parse(text)["bit_depth"] == expect


def test_cc_interlace_and_picture_track_count():
    v = "  Stream #0:0: Video: h264 (High), yuv420p(tv, bt709, top first), 720x480, Closed Captions, 29.97 fps\n"
    r = probe.parse(v + "  Stream #0:1: Video: mjpeg, yuvj420p, 600x600 (attached pic)\n"
                    "  Stream #0:2: Video: h264, yuv420p, 720x480\n")
    assert (r["cc"], r["interlaced"], r["vstreams"]) == (True, True, 2)
    r = probe.parse("  Stream #0:0: Video: h264 (High), yuv420p(tv, progressive), 1920x1080, 24 fps\n")
    assert (r["cc"], r["interlaced"], r["vstreams"]) == (False, False, 1)
