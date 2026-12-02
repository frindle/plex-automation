"""Unit tests of the pure logic in parity.py (verdicts, tolerance math, config parsing, the judges of each
scenario) and of its registration. CI only."""
import os
import stat
import struct
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import parity as p  # noqa: E402

GOOD, BAD = p.Outcome(True, 5), p.Outcome(False)


class Verdicts(unittest.TestCase):
    def test_four_cases(self):
        self.assertEqual(p.verdict(GOOD, GOOD), p.PARITY)
        self.assertEqual(p.verdict(BAD, GOOD), p.OFFLOAD_WORSE)
        self.assertEqual(p.verdict(BAD, BAD), p.BOTH_FAIL)
        self.assertEqual(p.verdict(GOOD, BAD), p.CONTROL_WORSE)

    def test_comparator_only_when_both_pass(self):
        def worse(a, b):
            return a > b

        def boom(a, b):
            raise AssertionError("must not be asked")
        self.assertEqual(p.verdict(p.Outcome(True, 9), p.Outcome(True, 1), worse), p.OFFLOAD_WORSE)
        self.assertEqual(p.verdict(p.Outcome(True, 1), p.Outcome(True, 9), worse), p.PARITY)
        self.assertEqual(p.verdict(BAD, p.Outcome(True, 1), boom), p.OFFLOAD_WORSE)

    def test_compare_all_missing_side_fails(self):
        r = p.compare_all({"a": GOOD, "b": GOOD}, {"a": GOOD})
        self.assertEqual((r["a"][2], r["b"][2]), (p.PARITY, p.CONTROL_WORSE))
        r = p.compare_all({"a": GOOD}, {"a": GOOD, "c": GOOD})
        self.assertEqual(r["c"][2], p.OFFLOAD_WORSE)

    def test_side_by_side_line(self):
        line = p.side_by_side("view offset", p.Outcome(True, "61s"), p.Outcome(False, note="no"), p.CONTROL_WORSE)
        self.assertIn("offload [ok 61s]", line)
        self.assertIn("control [FAIL (no)]", line)
        self.assertTrue(line.endswith("control-worse"))


class Tolerance(unittest.TestCase):
    def test_inside_interval(self):
        self.assertEqual(p.within_tolerance(100_000, 100_000, 0, 5000), (True, 0))
        self.assertEqual(p.within_tolerance(100_000, 108_000, 10_000, 5000), (True, 0))

    def test_edges_and_outside(self):
        self.assertEqual(p.within_tolerance(100_000, 95_000, 0, 5000), (True, 5000))
        self.assertEqual(p.within_tolerance(100_000, 94_999, 0, 5000), (False, 5001))
        self.assertEqual(p.within_tolerance(100_000, 120_001, 10_000, 5000), (False, 10_001))

    def test_the_2668_second_jump_back_fails(self):
        ok, err = p.within_tolerance(3_000_000, 3_000_000 - 2_668_000, 20_000, 5000)
        self.assertFalse(ok)
        self.assertEqual(err, 2_668_000)

    def test_negative_play_time_is_zero(self):
        self.assertEqual(p.within_tolerance(1000, 1000, -50, 0), (True, 0))


class Config(unittest.TestCase):
    def test_defaults(self):
        c = p.parse_config({})
        self.assertEqual((c["points"], c["tol_ms"], c["arr_enabled"], c["arr_role"]),
                         (p.DEFAULT_POINTS, 5000, False, "arrtest"))
        self.assertEqual(len(c["points"]), 5)

    def test_points_parsing(self):
        self.assertEqual(p.parse_points("0.2, 0.8"), (0.2, 0.8))
        for bad in ("", "x", "0.5,1.5", "0,0.5", ",".join(["0.5"] * 13)):
            self.assertEqual(p.parse_points(bad), p.DEFAULT_POINTS)

    def test_tolerance_clamped_and_garbage(self):
        self.assertEqual(p.parse_config({"E2E_SEEK_TOL_MS": "5"})["tol_ms"], 500)
        self.assertEqual(p.parse_config({"E2E_SEEK_TOL_MS": "9999999"})["tol_ms"], 60_000)
        self.assertEqual(p.parse_config({"E2E_SEEK_TOL_MS": "abc"})["tol_ms"], 5000)

    def test_arr_flag_must_be_exactly_one(self):
        self.assertTrue(p.parse_config({"E2E_ARR_LIFECYCLE": "1"})["arr_enabled"])
        for v in ("0", "true", "", "yes"):
            self.assertFalse(p.parse_config({"E2E_ARR_LIFECYCLE": v})["arr_enabled"])

    def test_pick_entries(self):
        pick = {"control": {"id": "c1"}, "arrtest": {"id": "r1", "disposable": True}, "other": {"id": "r2"}}
        c = p.parse_config({}, pick)
        self.assertEqual((c["control_id"], c["arr_id"], c["arr_disposable"]), ("c1", "r1", True))
        c = p.parse_config({"E2E_ARR_ROLE": "other"}, pick)
        self.assertEqual((c["arr_id"], c["arr_disposable"]), ("r2", False))
        self.assertEqual(p.parse_config({}, "junk")["arr_id"], "")

    def test_new_defaults(self):
        c = p.parse_config({})
        self.assertEqual((c["kind"], c["try_role"], c["cap_s"], c["transcode_kbps"], c["first_frame_s"]),
                         ("movie", "try", 900, 2000, 15))
        self.assertEqual((c["tdl_budget_s"], c["tdl_control"], c["replace_mode"], c["replace_budget_s"]),
                         (1800, False, "auto", 840))
        self.assertEqual(p.parse_config({}, kind="junk")["kind"], "movie")

    def test_new_clamps(self):
        c = p.parse_config({"E2E_PARITY_CAP_S": "5000", "E2E_TRANSCODE_KBPS": "1", "E2E_FIRST_FRAME_S": "0",
                            "E2E_TDL_BUDGET_S": "99999", "E2E_REPLACE_BUDGET_S": "10", "E2E_REPLACE_MODE": "Shred"})
        self.assertEqual((c["cap_s"], c["transcode_kbps"], c["first_frame_s"], c["tdl_budget_s"], c["replace_budget_s"]),
                         (900, 200, 1, 7200, 120))
        self.assertEqual(c["replace_mode"], "auto")
        self.assertEqual(p.parse_config({"E2E_REPLACE_MODE": " MOVE "})["replace_mode"], "move")
        self.assertEqual(p.parse_config({"E2E_PARITY_CAP_S": "x"})["cap_s"], 900)
        self.assertTrue(p.parse_config({"E2E_TDL_CONTROL": "1"})["tdl_control"])

    def test_episode_roles(self):
        pick = {"try": {"id": "m"}, "try_episode": {"id": "e"}, "control": {"id": "c1"},
                "control_episode": {"id": "c2"}, "arrtest": {"id": "r1", "disposable": True},
                "arrtest_episode": {"id": "r2", "disposable": True}, "mine": {"id": "e9"}}
        env = {"E2E_CONTROL_RK": "11", "E2E_CONTROL_EPISODE_RK": "22"}
        m, e = p.parse_config(env, pick), p.parse_config(env, pick, "episode")
        self.assertEqual((m["try_id"], m["control_id"], m["control_rk"], m["arr_id"]), ("m", "c1", "11", "r1"))
        self.assertEqual((e["kind"], e["try_role"], e["try_id"], e["control_id"], e["control_rk"], e["arr_role"],
                          e["arr_id"]), ("episode", "try_episode", "e", "c2", "22", "arrtest_episode", "r2"))
        e = p.parse_config({"E2E_EPISODE_TRY_ROLE": "mine", "E2E_ARR_EPISODE_ROLE": "arrtest"}, pick, "episode")
        self.assertEqual((e["try_id"], e["arr_id"]), ("e9", "r1"))
        self.assertEqual(p.parse_config({}, {}, "episode")["try_id"], "")


class Plexy(unittest.TestCase):
    def md(self, c, v):
        return {"Media": [{"container": c, "videoCodec": v}]}

    def test_family(self):
        self.assertTrue(p.same_family(self.md("MKV", "h264"), self.md("mkv", "H264")))
        self.assertFalse(p.same_family(self.md("mkv", "h264"), self.md("mp4", "h264")))
        self.assertFalse(p.same_family(self.md("mkv", "h264"), self.md("mkv", "hevc")))
        self.assertFalse(p.same_family({}, {}))

    def test_ids_in_container(self):
        mc = {"Metadata": [{"ratingKey": 1}], "Hub": [{"Metadata": [{"ratingKey": "2"}]}, {}]}
        self.assertEqual(p.ids_in_container(mc), {"1", "2"})
        self.assertEqual(p.ids_in_container(None), set())

    def test_srt(self):
        s = p.make_srt(35_000, 10_000)
        self.assertEqual(s.count(p.MARKER), 3)
        self.assertIn("00:00:10,000 --> 00:00:12,000", s)
        self.assertEqual(p.make_srt(10 ** 9, 1000, cap=5).count(p.MARKER), 5)
        self.assertIn("01:01:01,000", p.make_srt(8_000_000, 3_661_000))

    def test_sidecar_path(self):
        self.assertEqual(p.sidecar_path("/a/b/Movie (2000).mkv"), "/a/b/Movie (2000).en.srt")

    def test_safe_to_remove(self):
        class L:
            st_mode, st_ino, st_size = stat.S_IFREG | 0o644, 7, 100
        c = {"path": "/x.srt", "ino": 7}
        self.assertTrue(p.safe_to_remove("/x.srt", c, L))
        self.assertFalse(p.safe_to_remove("/y.srt", c, L))
        self.assertFalse(p.safe_to_remove("/x.srt", None, L))
        self.assertFalse(p.safe_to_remove("/x.srt", c, None))
        L.st_ino = 8
        self.assertFalse(p.safe_to_remove("/x.srt", c, L))
        L.st_ino, L.st_mode = 7, stat.S_IFLNK | 0o777
        self.assertFalse(p.safe_to_remove("/x.srt", c, L))
        L.st_mode, L.st_size = stat.S_IFREG, 2 << 20
        self.assertFalse(p.safe_to_remove("/x.srt", c, L))


class Lifecycle(unittest.TestCase):
    NOW = 1_000_000_000.0

    def test_orphan_expectation(self):
        f = p.orphan_expectation
        self.assertEqual(f("failed", p.ORPHAN_NOTE, self.NOW - 3 * p.DAY, self.NOW, 7), "keep")
        self.assertEqual(f("failed", p.ORPHAN_NOTE, self.NOW - 7 * p.DAY, self.NOW, 7), "due")
        self.assertEqual(f("failed", p.ORPHAN_NOTE, self.NOW - 70 * p.DAY, self.NOW, 0), "keep")
        self.assertEqual(f("failed", p.ORPHAN_NOTE, None, self.NOW, 7), "keep")
        self.assertEqual(f("offloaded", None, 1, self.NOW, 7), "n/a")
        self.assertEqual(f("failed", p.GONE_NOTE, 1, self.NOW, 7), "n/a")

    def snap(self, **k):
        s = {"state": "offloaded", "note": None, "stub": True, "manifest": True, "link": "ours",
             "real_local": 0, "updated_ts": self.NOW}
        s.update(k)
        return s

    def test_rename_consistent_and_broken(self):
        b = self.snap()
        self.assertEqual(p.judge_lifecycle("rename", b, self.snap(link="missing"), self.NOW), [])
        self.assertTrue(p.judge_lifecycle("rename", b, self.snap(stub=False), self.NOW))
        self.assertTrue(p.judge_lifecycle("rename", b, self.snap(state="failed"), self.NOW))
        self.assertTrue(p.judge_lifecycle("rename", self.snap(real_local=1), self.snap(real_local=0), self.NOW))

    def test_upgrade(self):
        a = self.snap(state="failed", note=p.ORPHAN_NOTE, link="replaced", real_local=1)
        self.assertEqual(p.judge_lifecycle("upgrade", self.snap(), a, self.NOW), [])
        self.assertTrue(p.judge_lifecycle("upgrade", self.snap(), self.snap(), self.NOW))
        self.assertTrue(p.judge_lifecycle("upgrade", self.snap(), dict(a, manifest=False), self.NOW))

    def test_upgrade_stub_may_go_only_after_grace(self):
        old = self.NOW - 8 * p.DAY
        a = self.snap(state="failed", note=p.ORPHAN_NOTE, link="replaced", real_local=1, stub=False,
                      manifest=False, updated_ts=old)
        self.assertEqual(p.judge_lifecycle("upgrade", self.snap(), a, self.NOW, 7), [])
        a["updated_ts"] = self.NOW - 1 * p.DAY
        self.assertEqual(len(p.judge_lifecycle("upgrade", self.snap(), a, self.NOW, 7)), 2)

    def test_delete(self):
        self.assertEqual(p.judge_lifecycle("delete", self.snap(), self.snap(link="missing"), self.NOW), [])
        g = self.snap(state="failed", note=p.GONE_NOTE, link="missing")
        self.assertEqual(p.judge_lifecycle("delete", self.snap(), g, self.NOW), [])
        self.assertTrue(p.judge_lifecycle("delete", self.snap(), self.snap(real_local=1), self.NOW))
        self.assertTrue(p.judge_lifecycle("delete", self.snap(), dict(g, note="other"), self.NOW))

    def test_delete_is_safe(self):
        self.assertTrue(p.delete_is_safe(self.snap()))
        self.assertFalse(p.delete_is_safe(self.snap(state="whole")))
        self.assertFalse(p.delete_is_safe(self.snap(link="replaced")))
        self.assertFalse(p.delete_is_safe(self.snap(real_local=1)))


class Comparators(unittest.TestCase):
    def test_worse_by(self):
        w = p.worse_by(15)
        self.assertTrue(w(31, 15))
        self.assertFalse(w(30, 15))
        self.assertFalse(w(None, 1))
        self.assertFalse(w("40 s", 1))
        self.assertEqual(p.verdict(p.Outcome(True, "40 s", n=40), p.Outcome(True, "5 s", n=5), w), p.OFFLOAD_WORSE)
        self.assertEqual(p.verdict(p.Outcome(True, "10 s", n=10), p.Outcome(True, "5 s", n=5), w), p.PARITY)

    def test_line_kind(self):
        nc = p.Outcome(True, p.NOT_COMPARED)
        self.assertEqual(p.line_kind("x", GOOD, GOOD, p.PARITY), "PASS")
        self.assertEqual(p.line_kind("x", nc, GOOD, p.PARITY), "INFO")
        self.assertEqual(p.line_kind("x", BAD, BAD, p.BOTH_FAIL), "FAIL")
        self.assertEqual(p.line_kind("x", BAD, BAD, p.BOTH_FAIL, optional=("x",)), "INFO")
        self.assertEqual(p.line_kind("x", BAD, GOOD, p.OFFLOAD_WORSE, optional=("x",)), "FAIL")
        self.assertEqual(p.line_kind("x", GOOD, BAD, p.CONTROL_WORSE), "FAIL")


class Streams(unittest.TestCase):
    def test_decision(self):
        self.assertEqual(p.stream_decision({"TranscodeSession": {"videoDecision": "transcode"}}), "transcode")
        self.assertEqual(p.stream_decision({"TranscodeSession": [{"videoDecision": "copy"}]}), "directstream")
        self.assertEqual(p.stream_decision({"Media": [{"Part": [{"decision": "directplay"}]}]}), "directplay")
        self.assertEqual(p.stream_decision({"Media": [{"Part": [{}]}]}), "directplay")
        self.assertEqual(p.stream_decision({"Media": [{"Part": [{"decision": "copy"}]}]}), "directstream")
        self.assertEqual(p.stream_decision({"Media": [{"Part": [{"decision": "transcode"}]}]}), "transcode")
        self.assertEqual(p.stream_decision({}), "unknown")
        self.assertEqual(p.stream_decision(None), "unknown")

    def test_session_stream_id(self):
        md = {"Media": [{"Part": [{"Stream": [{"id": 1, "streamType": 1}, {"id": 2, "streamType": 2},
                                              {"id": 3, "streamType": 2, "selected": True}]}]}]}
        self.assertEqual(p.session_stream_id(md, 2), "3")
        self.assertEqual(p.session_stream_id(md, 3), "")
        one = {"Media": [{"Part": [{"Stream": [{"id": 7, "streamType": "2"}]}]}]}
        self.assertEqual(p.session_stream_id(one, 2), "7")
        self.assertEqual(p.session_stream_id(None, 2), "")


class Advance(unittest.TestCase):
    def test_steady(self):
        st = p.advance_stats([(0, 1000), (3, 4000), (6, 7000)])
        self.assertEqual((st["film_s"], st["wall_s"], st["missing"], st["back_s"], st["stall_s"]), (6, 6, 0, 0, 3))
        self.assertEqual(p.judge_advance(st), (True, []))

    def test_lead_and_tail_stall_count(self):
        self.assertEqual(p.advance_stats([(0, 1000), (30, 1000), (33, 4000)])["stall_s"], 33)
        self.assertEqual(p.advance_stats([(0, 1000), (3, 4000), (40, 4000)])["stall_s"], 37)

    def test_missing_and_back(self):
        st = p.advance_stats([(0, 10_000), (3, None), (6, 2000), (9, 5000)])
        self.assertEqual((st["missing"], st["back_s"], st["film_s"]), (1, 8, 3))
        ok, why = p.judge_advance(p.advance_stats([(0, 1000), (3, None), (6, None), (60, 1500)]))
        self.assertFalse(ok)
        self.assertEqual(len(why), 3)  # pace, missing samples, stall

    def test_empty(self):
        self.assertEqual(p.advance_stats([])["film_s"], 0)


class Hls(unittest.TestCase):
    def test_playlist(self):
        body = b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.000,\nseg0.ts\n#EXTINF:bad,\nseg1.ts\nsession/x/index.m3u8\n"
        self.assertEqual(p.parse_hls(body), [(4.0, "seg0.ts"), (None, "seg1.ts"), (None, "session/x/index.m3u8")])
        self.assertEqual(p.parse_hls(""), [])

    def test_kbps(self):
        self.assertEqual(p.seg_kbps(500_000, 4), 1000)
        self.assertIsNone(p.seg_kbps(1, 0))
        self.assertIsNone(p.seg_kbps(1, None))

    def test_timeline(self):
        j = b'{"MediaContainer": {"Timeline": [{"type": "music", "state": "stopped"}, {"type": "video", "state": "playing", "time": "61000"}]}}'
        self.assertEqual(p.parse_timeline(j), ("playing", 61000))
        x = '<MediaContainer><Timeline type="photo" state="stopped"/><Timeline type="video" state="paused" time="5"/></MediaContainer>'
        self.assertEqual(p.parse_timeline(x), ("paused", 5))
        self.assertEqual(p.parse_timeline('<MediaContainer><Timeline type="video" state="stopped"/></MediaContainer>'),
                         ("stopped", None))
        self.assertEqual(p.parse_timeline(b"<broken"), ("", None))
        self.assertEqual(p.parse_timeline(""), ("", None))


class Features(unittest.TestCase):
    def test_expected(self):
        on = {"GenerateCreditsMarkerBehavior": "asap", "GenerateIntroMarkerBehavior": "asap", "GenerateBIFBehavior": "asap"}
        self.assertEqual(p.expected_features("movie", on), {"credits": True, "intro": False, "bif": True})
        self.assertEqual(p.expected_features("episode", on), {"credits": True, "intro": True, "bif": True})
        off = {"GenerateCreditsMarkerBehavior": "never", "GenerateIntroMarkerBehavior": 0, "GenerateBIFBehavior": ""}
        self.assertEqual(p.expected_features("episode", off), {"credits": False, "intro": False, "bif": False})
        self.assertEqual(p.expected_features("movie", None)["bif"], False)

    def bif(self, img):
        head = p.BIF_MAGIC + struct.pack("<I", 0) + struct.pack("<I", 1) + bytes(48)
        index = struct.pack("<II", 0, 80) + struct.pack("<II", 0xFFFFFFFF, 80 + len(img))
        return head + index + img

    def test_bif(self):
        self.assertEqual(p.bif_first_jpeg(self.bif(b"\xff\xd8\xff\xe0" + bytes(100))), (1, True))
        self.assertEqual(p.bif_first_jpeg(self.bif(b"\x89PNG" + bytes(100))), (1, False))
        self.assertEqual(p.bif_first_jpeg(b"junk" * 40), (0, False))
        self.assertEqual(p.bif_first_jpeg(None), (0, False))

    def test_scan_diff(self):
        a = {"found": True, "parts": 1, "sizes": [5], "guid": "plex://movie/x", "views": 1}
        self.assertEqual(p.scan_diff(a, dict(a)), [])
        d = p.scan_diff(a, dict(a, parts=2, guid="plex://movie/y"))
        self.assertEqual(d, ["parts 1 -> 2", "guid changed"])
        self.assertNotIn("plex://", " ".join(d))

    def test_looks_like_subtitle(self):
        self.assertTrue(p.looks_like_subtitle(b"1\n00:00:01,000 --> 00:00:02,000\nhi\n", "srt"))
        self.assertTrue(p.looks_like_subtitle(b"[Events]\nDialogue: 0,0:00:01.00", "ass"))
        self.assertTrue(p.looks_like_subtitle(b"WEBVTT\n", ""))
        self.assertFalse(p.looks_like_subtitle(b"<html>error</html>", "srt"))
        self.assertTrue(p.looks_like_subtitle(bytes(600), "hdmv_pgs_subtitle"))
        self.assertFalse(p.looks_like_subtitle(bytes(100), "pgs"))


class Transcoded(unittest.TestCase):
    DOC = {"format": {"duration": "5400.2", "bit_rate": "2300000"},
           "streams": [{"codec_type": "video", "codec_name": "h264", "height": 720},
                       {"codec_type": "audio", "bit_rate": "192000"},
                       {"codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}}]}

    def test_probe(self):
        pr = p.parse_probe(self.DOC)
        self.assertEqual((pr["duration_s"], pr["height"], pr["vcodec"], pr["audio"]), (5400.2, 720, "h264", 1))
        self.assertAlmostEqual(pr["video_kbps"], 2108.0)
        self.assertEqual(p.parse_probe({"streams": [{"codec_type": "video", "bit_rate": "1000000"}]})["video_kbps"], 1000)
        self.assertEqual(p.parse_probe(None), {"duration_s": None, "height": 0, "video_kbps": None, "vcodec": "",
                                               "audio": 0})

    def test_judge(self):
        pr = p.parse_probe(self.DOC)
        self.assertEqual(p.judge_transcoded(pr, 5_400_000, 720, 2000), (True, []))
        ok, why = p.judge_transcoded(dict(pr, duration_s=2000), 5_400_000, 720, 2000)
        self.assertFalse(ok)
        self.assertIn("duration", why[0])
        self.assertFalse(p.judge_transcoded(dict(pr, height=1080), 5_400_000, 720, 2000)[0])
        self.assertFalse(p.judge_transcoded(dict(pr, video_kbps=8000), 5_400_000, 720, 2000)[0])
        self.assertFalse(p.judge_transcoded(dict(pr, audio=0), 5_400_000, 720, 2000)[0])
        self.assertEqual(len(p.judge_transcoded(p.parse_probe({}), 5_400_000, 720, 2000)[1]), 5)

    def test_range_total(self):
        self.assertEqual(p.range_total(206, "bytes 0-99/12345", 100), 12345)
        self.assertIsNone(p.range_total(206, "bytes 0-99/*", 100))
        self.assertEqual(p.range_total(200, "", "777"), 777)
        self.assertIsNone(p.range_total(416, "", 0))


class Replace(unittest.TestCase):
    B = {"part_base": "a.mkv", "part_size": 100, "views": 1, "markers": 2, "guid": "g"}

    def after(self, **k):
        a = {"found": True, "items": 1, "views": 1, "markers": 2, "guid": "g",
             "bases": [("b.mkv", 100, True), ("a.mkv", 100, False)]}
        a.update(k)
        return a

    def test_rename_followed(self):
        r = p.replace_checks("rename", self.B, self.after(), "b.mkv", {"state": "offloaded", "lib_path": "/s/b.mkv"})
        self.assertEqual({k: v[0] for k, v in r.items()},
                         {"same item": True, "one item": True, "watched kept": True, "markers kept": True,
                          "match kept": True, "plex has the new file": True, "old name gone": True, "row follows": True})
        self.assertNotIn("b.mkv", " ".join(t for _, t in r.values()))

    def test_rename_gap_fails(self):
        # the row still names the old file (what a rename did to a row before the want followed the arr)
        r = p.replace_checks("rename", self.B, self.after(), "b.mkv", {"state": "offloaded", "lib_path": "/s/a.mkv"})
        self.assertFalse(r["row follows"][0])
        r = p.replace_checks("move", self.B, self.after(), "b.mkv", {"state": "failed", "lib_path": "/s/b.mkv"})
        self.assertFalse(r["row follows"][0])
        self.assertFalse(p.replace_checks("move", self.B, self.after(), "b.mkv", None)["row follows"][0])

    def test_plex_side_failures(self):
        r = p.replace_checks("rename", self.B, self.after(items=2, bases=[("a.mkv", 100, True)], guid="h"), "b.mkv",
                             {"state": "offloaded", "lib_path": "/s/b.mkv"})
        self.assertEqual([k for k, v in r.items() if not v[0]], ["one item", "match kept", "plex has the new file",
                                                                 "old name gone"])
        r = p.replace_checks("rename", self.B, self.after(bases=[("b.mkv", 99, True)]), "b.mkv",
                             {"state": "offloaded", "lib_path": "/s/b.mkv"})
        self.assertFalse(r["plex has the new file"][0])

    def test_upgrade(self):
        a = self.after(markers=0, bases=[("c.mkv", 300, True)])
        r = p.replace_checks("upgrade", self.B, a, "c.mkv", {"state": "failed", "restore_note": p.ORPHAN_NOTE}, 300)
        self.assertNotIn("markers kept", r)
        self.assertNotIn("row follows", r)
        self.assertTrue(all(v[0] for v in r.values()), r)
        r = p.replace_checks("upgrade", self.B, a, "c.mkv", {"state": "offloaded"}, 300)
        self.assertFalse(r["row retired"][0])

    def test_same_name_has_no_old_name_check(self):
        r = p.replace_checks("upgrade", self.B, self.after(), "a.mkv", {"state": "failed",
                                                                         "restore_note": p.ORPHAN_NOTE})
        self.assertNotIn("old name gone", r)


class ArrHelpers(unittest.TestCase):
    def test_commands(self):
        m = p.arr_commands("movie", [5], None, [9])
        self.assertEqual(m["rename"], {"name": "RenameFiles", "movieId": 5, "files": [9]})
        self.assertEqual(m["rescan"], {"name": "RescanMovie", "movieId": 5})
        self.assertEqual(m["search"], {"name": "MoviesSearch", "movieIds": [5]})
        e = p.arr_commands("episode", [1, 2], 7, [3])
        self.assertEqual(e["rename"], {"name": "RenameFiles", "seriesId": 7, "files": [3]})
        self.assertEqual(e["rescan"], {"name": "RescanSeries", "seriesId": 7})
        self.assertEqual(e["search"], {"name": "EpisodeSearch", "episodeIds": [1, 2]})

    def test_pending(self):
        props = [{"movieFileId": 4}, {"movieFileId": 5}, "junk"]
        self.assertEqual(p.pending_rename_ids("movie", props, 4), [4])
        self.assertEqual(p.pending_rename_ids("movie", props, 6), [])
        eps = [{"episodeFileId": 8}, {"episodeFileId": 9}, {"episodeFileId": 8}]
        self.assertEqual(p.pending_rename_ids("episode", eps, 8), [8])
        self.assertEqual(p.pending_rename_ids("episode", eps, None), [])
        self.assertEqual(p.pending_rename_ids("episode", None, 8), [])

    def test_moved_name(self):
        self.assertEqual(p.moved_name("/a/b/X (2000).mkv"), "/a/b/X (2000).e2e.mkv")
        self.assertEqual(os.path.dirname(p.moved_name("/a/b/c.mp4")), "/a/b")

    def test_same_item_count(self):
        md = {"parentIndex": 1, "index": 2}
        leaves = [{"parentIndex": 1, "index": 2}, {"parentIndex": "1", "index": "2"}, {"parentIndex": 1, "index": 3}]
        self.assertEqual(p.same_item_count("episode", md, leaves), 2)
        self.assertEqual(p.same_item_count("episode", {}, leaves), 0)
        self.assertEqual(p.same_item_count("movie", {"guid": "g"}, [{"guid": "g"}, {"guid": "h"}]), 1)
        self.assertEqual(p.same_item_count("movie", {}, [{"guid": ""}]), 0)

    def test_next_leaf(self):
        leaves = [{"ratingKey": 1}, {"ratingKey": "2"}, {"ratingKey": 3}]
        self.assertEqual(p.next_leaf(leaves, "1"), {"ratingKey": "2"})
        self.assertIsNone(p.next_leaf(leaves, 3))
        self.assertIsNone(p.next_leaf(leaves, 9))
        self.assertIsNone(p.next_leaf(None, 1))


class Pure(unittest.TestCase):
    def test_state_diff(self):
        a = {"count": 2, "offset": 5000, "last": 100}
        self.assertEqual(p.state_diff(a, dict(a)), [])
        self.assertEqual(p.state_diff(a, dict(a, count=1)), ["viewCount (watched flag)"])
        self.assertEqual(p.state_diff(a, dict(a, offset=0, last=7)), ["viewOffset", "lastViewedAt"])
        self.assertEqual(p.state_diff(a, None), ["unreadable"])

    def test_one_media_only(self):
        part = {"file": "/m/Film (2020).mkv"}
        one = {"Media": [{"Part": [part]}]}
        self.assertEqual(p.one_media_only(one, "/lib/Film (2020).mkv"), (True, ""))
        two = {"Media": [{"Part": [part]}, {"Part": [{"file": "/m/Film (2020) 4k.mkv"}]}]}
        self.assertFalse(p.one_media_only(two, "/lib/Film (2020).mkv")[0])
        self.assertFalse(p.one_media_only({"Media": [{"Part": [part, part]}]}, "/lib/Film (2020).mkv")[0])
        self.assertFalse(p.one_media_only(one, "/lib/other.mkv")[0])
        multi = {"index": 1, "indexEnd": 2, "Media": [{"Part": [part]}]}
        self.assertFalse(p.one_media_only(multi, "/lib/Film (2020).mkv", "episode")[0])
        self.assertTrue(p.one_media_only(multi, "/lib/Film (2020).mkv", "movie")[0])

    def test_sample_offsets_cover_past_the_head_middle_and_end(self):
        size, head, n = 1000, 100, 10
        self.assertEqual(p.sample_offsets(size, head, n), [100, 500, 990])
        self.assertEqual(p.sample_offsets(20, 5, 100), [0])
        self.assertEqual(p.sample_offsets(0, 0, 10), [])

    def test_judge_bytes(self):
        self.assertTrue(p.judge_bytes("a", "a", True).ok)
        self.assertFalse(p.judge_bytes("a", "b", True).ok)
        self.assertFalse(p.judge_bytes("a", "a", False).ok)
        self.assertFalse(p.judge_bytes("", "", True, zero=1).ok)
        self.assertEqual(p.judge_bytes("a", "", True).value, p.NOT_COMPARED)

    def test_pick_entry_without_disposable_is_not_disposable(self):
        self.assertFalse(p.parse_config({}, {"arrtest": {"id": "x"}})["arr_disposable"])
        self.assertFalse(p.parse_config({}, {"arrtest": {"id": "x", "disposable": "true"}})["arr_disposable"])
        self.assertTrue(p.parse_config({}, {"arrtest": {"id": "x", "disposable": True}})["arr_disposable"])

    def test_mask_paths(self):
        import plex_e2e
        m = plex_e2e.mask_paths("[Errno 13] Permission denied: '/mnt/user/Movies/A Film/a.mkv'")
        self.assertNotIn("Movies", m)
        self.assertIn("Permission denied", m)

    def test_mask_paths_masks_the_whole_path_with_spaces_and_parens(self):
        import plex_e2e
        for raw in ("[Errno 2] No such file: '/mnt/user/Movies/A Film (2020) [Cut]/A Film (2020).mkv'",
                    "[Errno 2] No such file: '/mnt/user/TV/Don't Stop (US)/S01E01 - Pilot.mkv'",
                    "failed on /mnt/user/Movies/A Film (2020)/a.mkv"):
            m = plex_e2e.mask_paths(raw)
            for word in ("Film", "Stop", "Pilot", "2020", "mnt", "mkv", "Cut", "Movies", "TV"):
                self.assertNotIn(word, m, raw)
        self.assertEqual(plex_e2e.mask_paths("no path here"), "no path here")

    def test_client_id_is_stable_and_per_role(self):
        import plex_e2e
        self.assertEqual(plex_e2e.client_id("parity-sync"), plex_e2e.client_id("parity-sync"))
        self.assertNotEqual(plex_e2e.client_id("parity-sync"), plex_e2e.client_id("parity-second"))
        self.assertTrue(plex_e2e.client_id("x").startswith("e2e-x-"))


class FakePlex:
    """A Plex that keeps one item's watched state. `fail` is the path whose call answers 500; a stuck clock
    (`last` always the same) stands in for lastViewedAt, which no real call can set."""

    def __init__(self, count=0, offset=0, last=0, fail=None, clock=100):
        self.st = {"count": count, "offset": offset, "last": last}
        self.fail, self.clock, self.calls = fail, clock, []

    def md(self):
        d = {"duration": 7_200_000}
        if self.st["count"]:
            d["viewCount"] = self.st["count"]
        if self.st["offset"]:
            d["viewOffset"] = self.st["offset"]
        if self.st["last"]:
            d["lastViewedAt"] = self.st["last"]
        return d

    def call(self, method, path, params=None, **kw):
        self.calls.append(path)
        if path == self.fail:
            return 500, None
        if path == "/:/unscrobble":
            self.st.update(count=0, offset=0, last=0)
        elif path == "/:/scrobble":
            self.st.update(count=self.st["count"] + 1, offset=0, last=self.clock)
        elif path in ("/:/progress", "/:/timeline"):
            self.st.update(offset=int(params["time"]), last=self.clock)
        return 200, None

    def mc(self, path, params=None):
        return {}


class Live(unittest.TestCase):
    def setUp(self):
        os.environ.setdefault("PLEX_URL", "http://127.0.0.1:1")
        os.environ.setdefault("PLEX_TOKEN", "t")
        import plex_e2e
        self.m = plex_e2e
        p.register(self.m, {})
        self.said = []
        self.tfs = [True]  # whether tierfs answers healthy
        jd = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(jd, ignore_errors=True))
        self.jfile = os.path.join(jd, "pending.json")
        env = mock.patch.dict(os.environ, {"E2E_PENDING_UNDO_FILE": self.jfile})
        env.start()
        self.addCleanup(env.stop)
        skew, real_time = [0.0], time.time

        def sleep(s):  # a sleep moves the clock instead of waiting
            skew[0] += s
        for patcher in (mock.patch.object(self.m, "say", lambda k, s, t: self.said.append((k, s, t))),
                        mock.patch.object(self.m, "tierfs_healthy", lambda: self.tfs[0]),
                        mock.patch.object(p.time, "sleep", sleep),
                        mock.patch.object(p.time, "time", lambda: real_time() + skew[0])):
            patcher.start()
            self.addCleanup(patcher.stop)

    def kinds(self):
        return [k for k, _, _ in self.said]

    def patch_meta(self, plex):
        pt = mock.patch.object(p, "_meta", lambda pl, rk, **kw: plex.md())
        pt.start()
        self.addCleanup(pt.stop)

    # -- _restore_state
    def test_restore_state_puts_back_an_unwatched_snapshot(self):
        plex = FakePlex(count=1, offset=900_000, last=555, clock=0)
        self.patch_meta(plex)
        snap = {"count": 0, "offset": 0, "last": 0}
        self.assertEqual(p._restore_state(plex, "7", snap), (True, ""))
        self.assertEqual(plex.st, snap)

    def test_restore_state_never_scrobbles_a_watched_snapshot(self):
        for snap in ({"count": 0, "offset": 3_000_000, "last": 100}, {"count": 3, "offset": 0, "last": 100}):
            plex = FakePlex(count=0, offset=0, last=0)
            self.patch_meta(plex)
            ok, why = p._restore_state(plex, "7", snap)
            self.assertFalse(ok)
            self.assertIn("not scrobbled", why)
            self.assertEqual(plex.calls, [], "nothing was sent to Plex")
            mock.patch.stopall()
            self.setUp()

    def test_restore_state_keeps_a_view_count_of_n(self):
        plex = FakePlex(count=5, offset=0, last=100)
        snap = {"count": 5, "offset": 0, "last": 100}
        self.patch_meta(plex)
        self.assertEqual(p._restore_state(plex, "7", snap), (True, ""))
        self.assertEqual(plex.calls, [])  # nothing to change: nothing was touched

    def test_restore_state_fails_on_a_non_2xx(self):
        plex = FakePlex(count=1, offset=0, last=100, fail="/:/unscrobble")
        self.patch_meta(plex)
        ok, why = p._restore_state(plex, "7", {"count": 0, "offset": 0, "last": 0})
        self.assertFalse(ok)
        self.assertIn("500", why)

    # -- the titles a scenario may touch
    def test_touch_blocker_refuses_watched_and_in_progress_titles(self):
        t = p.Title("offload", "7")
        for kw in ({"count": 1, "last": 100}, {"offset": 5_000, "last": 100}):
            plex = FakePlex(**kw)
            self.patch_meta(plex)
            self.assertIn("already watched or in progress", p._touch_blocker(plex, [t], "movie"))
            mock.patch.stopall()
            self.setUp()
        plex = FakePlex()
        self.patch_meta(plex)
        self.assertEqual(p._touch_blocker(plex, [t], "movie"), "")

    def test_guarded_skips_a_watched_title_and_runs_nothing(self):
        plex = FakePlex(count=2, last=100)
        self.patch_meta(plex)
        ran = []
        self.assertIsNone(p._guarded(plex, "scn", p.Title("offload", "7"), lambda: ran.append(1), True))
        self.assertEqual((ran, self.kinds()), ([], ["SKIP"]))

    def test_guarded_skips_when_the_pending_undo_cannot_be_written(self):
        plex = FakePlex()
        self.patch_meta(plex)
        ran = []
        with mock.patch.dict(os.environ, {"E2E_PENDING_UNDO_FILE": "/nonexistent-dir/x/pending.json"}):
            self.assertIsNone(p._guarded(plex, "scn", p.Title("offload", "7"), lambda: ran.append(1), True))
        self.assertEqual((ran, self.kinds()), ([], ["SKIP"]))

    def test_autodelete_on_reads_show_and_library_settings(self):
        self.assertEqual(p.autodelete_on({"autoDeletionItemPolicyWatchedLibrary": "0"}, [{"id": "x", "value": 1}]), "")
        self.assertIn("show", p.autodelete_on({"autoDeletionItemPolicyWatchedLibrary": "1"}, []))
        self.assertIn("show", p.autodelete_on({"autoDeletionItemPolicyUnwatchedLibrary": "7"}, None))
        self.assertIn("library", p.autodelete_on({}, [{"id": "autoDeletionItemPolicyWatchedLibrary", "value": 7}]))

    def test_an_episode_with_auto_delete_on_or_unreadable_is_blocked(self):
        class P(FakePlex):
            def __init__(s, show, prefs=200):
                FakePlex.__init__(s)
                s.show, s.prefs = show, prefs

            def call(s, method, path, params=None, **kw):
                if path.endswith("/prefs"):
                    return s.prefs, {"MediaContainer": {"Setting": [{"id": "x", "value": 0}]}}
                return FakePlex.call(s, method, path, params, **kw)
        ep = {"grandparentRatingKey": "5", "librarySectionID": 1}
        t = p.Title("offload", "7")

        def meta(pl, rk, **kw):
            return pl.show if rk == "5" else dict(pl.md(), **ep)
        with mock.patch.object(p, "_meta", meta):
            self.assertIn("Delete episodes", p._touch_blocker(P({"autoDeletionItemPolicyWatchedLibrary": "1"}), [t], "episode"))
            self.assertIn("cannot be read", p._touch_blocker(P({"x": 1}, prefs=500), [t], "episode"))
            self.assertEqual(p._touch_blocker(P({"autoDeletionItemPolicyWatchedLibrary": "0"}), [t], "episode"), "")
            self.assertEqual(p._touch_blocker(P({"autoDeletionItemPolicyWatchedLibrary": "1"}), [t], "movie"), "")

    # -- the pending-undo file
    def test_journal_add_update_clear_and_replay_a_watched_entry(self):
        k = p.journal_add({"type": "watched", "rk": "7", "snap": {"count": 0, "offset": 0, "last": 0}})
        self.assertTrue(k)
        self.assertTrue(p.journal_update(k, extra=1))
        self.assertEqual([e["extra"] for e in p.journal_read()], [1])
        plex = FakePlex(count=1, offset=5, last=3, clock=0)
        self.patch_meta(plex)
        with mock.patch.object(self.m, "Plex", lambda: plex):
            self.assertTrue(p.replay_pending())
        self.assertEqual((plex.st, p.journal_read()), ({"count": 0, "offset": 0, "last": 0}, []))
        self.assertTrue(p.journal_clear(None))

    def test_a_corrupt_pending_undo_file_stops_the_run(self):
        with open(self.jfile, "w") as f:
            f.write("{not json")
        self.assertFalse(p.replay_pending())
        self.assertIn("FAIL", self.kinds())
        self.assertIsNone(p.journal_add({"type": "x"}))

    def test_a_failed_replay_keeps_the_record_and_says_fail(self):
        k = p.journal_add({"type": "watched", "rk": "7", "snap": {"count": 4, "offset": 0, "last": 9}})
        plex = FakePlex(count=0)
        self.patch_meta(plex)
        with mock.patch.object(self.m, "Plex", lambda: plex):
            self.assertFalse(p.replay_pending())
        self.assertEqual([e["key"] for e in p.journal_read()], [k])
        self.assertIn("FAIL", self.kinds())

    def test_replay_removes_our_srt_by_inode_and_leaves_another_file(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        mine, other = os.path.join(tmp, "a.srt"), os.path.join(tmp, "b.srt")
        for f in (mine, other):
            open(f, "w").write("x")
        p.journal_add({"type": "srt", "path": mine, "ino": os.lstat(mine).st_ino})
        p.journal_add({"type": "srt", "path": other, "ino": os.lstat(other).st_ino + 12345})
        with mock.patch.object(self.m, "Plex", lambda: FakePlex()):
            self.assertFalse(p.replay_pending())
        self.assertFalse(os.path.exists(mine))
        self.assertTrue(os.path.exists(other))
        self.assertEqual(len(p.journal_read()), 1)

    def test_replay_puts_a_selection_back_with_none_selected(self):
        sel = {"v": "55"}

        class P(FakePlex):
            def call(s, method, path, params=None, **kw):
                if path.startswith("/library/parts/"):
                    sel["v"] = str(params.get("audioStreamID", params.get("subtitleStreamID")))
                    return 200, None
                return FakePlex.call(s, method, path, params, **kw)
        p.journal_add({"type": "selection", "rk": "7", "pid": "9", "subtitle": "0"})
        with mock.patch.object(self.m, "Plex", lambda: P()), \
                mock.patch.object(self.m, "_streams", lambda pl, rk: (None, [], [], None)), \
                mock.patch.object(self.m, "_selected", lambda ss: sel["v"]):
            self.assertTrue(p.replay_pending())
        self.assertEqual((sel["v"], p.journal_read()), ("0", []))

    def test_put_selection_checks_status_and_reads_back(self):
        sel = {"v": "55"}

        def run(status, stick=True):
            class P(FakePlex):
                def call(s, method, path, params=None, **kw):
                    if stick and status == 200:
                        sel["v"] = str(params["audioStreamID"])
                    return status, None
            with mock.patch.object(self.m, "_streams", lambda pl, rk: ([], [], [], None)), \
                    mock.patch.object(self.m, "_selected", lambda ss: sel["v"]):
                return p._put_selection(P(), "9", "7", "audio", "0")
        self.assertEqual(run(200), (True, ""))
        ok, why = run(500)
        self.assertFalse(ok)
        self.assertIn("500", why)
        sel["v"] = "55"
        ok, why = run(200, stick=False)  # 200 but the selection did not change
        self.assertFalse(ok)
        self.assertIn("read back", why)

    def test_guarded_restores_after_a_failing_run_and_says_fail(self):
        plex = FakePlex(count=0, offset=0, last=0, clock=0)
        self.patch_meta(plex)

        def play():
            plex.st.update(offset=1_000_000, last=9)
            raise RuntimeError("boom")
        t = p.Title("offload", "7")
        with mock.patch.object(p, "_stop", lambda pl: None):
            with self.assertRaises(RuntimeError):
                p._guarded(plex, "scn", t, play, True)
        self.assertEqual(plex.st, {"count": 0, "offset": 0, "last": 0})
        plex2 = FakePlex(count=0, last=0, clock=9, fail="/:/unscrobble")
        self.patch_meta(plex2)
        self.said.clear()
        with mock.patch.object(p, "_stop", lambda pl: None):
            p._guarded(plex2, "scn", t, lambda: plex2.st.update(last=9) or {}, True)
        self.assertIn("FAIL", self.kinds())

    # -- _scan_folder
    def test_scan_folder_that_never_ran_is_distinct(self):
        class Busy(FakePlex):
            def mc(self, path, params=None):
                return {"Directory": [{"key": "1", "refreshing": True}]}
        self.assertEqual(p._scan_folder(Busy(), 1, "/x", 100), p.SCAN_DID_NOT_RUN)
        self.assertEqual(p._scan_folder(Busy(), 1, "/x", 0), p.SCAN_DID_NOT_RUN)

    def test_scan_folder_that_never_clears_is_distinct(self):
        class Stuck(FakePlex):
            n = 0

            def mc(self, path, params=None):
                Stuck.n += 1
                return {"Directory": [{"key": "1", "refreshing": Stuck.n > 1}]}
        self.assertEqual(p._scan_folder(Stuck(), 1, "/x", 0.05), p.SCAN_DID_NOT_RUN)

    def test_scan_folder_without_proof_of_a_scan_is_not_run(self):
        class Silent(FakePlex):  # answers 200 to the scan, but the section never refreshes and scannedAt never moves
            def mc(self, path, params=None):
                return {"Directory": [{"key": "1", "refreshing": False, "scannedAt": 50}]}
        self.assertEqual(p._scan_folder(Silent(), 1, "/x", 30), p.SCAN_DID_NOT_RUN)

    def test_scan_folder_passes_on_a_scannedat_that_advanced(self):
        class Moves(FakePlex):
            n = 0

            def mc(self, path, params=None):
                Moves.n += 1
                return {"Directory": [{"key": "1", "refreshing": False, "scannedAt": 50 if Moves.n < 3 else 90}]}
        self.assertEqual(p._scan_folder(Moves(), 1, "/x", 60), 200)

    def test_scan_folder_passes_on_refreshing_seen_then_clear(self):
        class Flip(FakePlex):
            n = 0

            def mc(self, path, params=None):
                Flip.n += 1
                return {"Directory": [{"key": "1", "refreshing": Flip.n == 2, "scannedAt": 50}]}
        self.assertEqual(p._scan_folder(Flip(), 1, "/x", 60), 200)

    def test_nothing_is_scanned_while_tierfs_is_down(self):
        self.tfs[0] = False
        plex = FakePlex()
        self.assertEqual(p._scan_folder(plex, 1, "/x", 60), p.SCAN_TIERFS_DOWN)
        self.assertFalse(p._plex_refresh(plex, 1, "/x", "7"))
        self.assertFalse(p._tierfs_ok("scn", "a scan"))
        self.assertEqual(plex.calls, [])
        self.assertEqual(self.kinds(), ["SKIP"])

    def test_scan_intact_skips_on_a_tierfs_that_is_down(self):
        md = {"librarySectionID": 1, "Media": [{"Part": [{"file": "/a/b.mkv", "size": 10}]}]}
        cfg = {"scn": "parity-scan-intact", "kind": "movie", "end": time.time() + 1000, "shared": {}}
        with mock.patch.object(p, "_meta", lambda *a, **k: md), \
                mock.patch.object(self.m, "_plex_facts", lambda *a, **k: {}), \
                mock.patch.object(p, "_items", lambda *a, **k: 1), \
                mock.patch.object(p, "_scan_folder", lambda *a, **k: p.SCAN_TIERFS_DOWN):
            self.assertIsNone(p._scan_intact(None, p.Title("control", "7"), cfg))
        self.assertEqual([k for k in self.kinds() if k != "INFO"], ["SKIP"])
        self.assertIn("tierfs", self.said[-1][2])

    def test_subtitle_writes_nothing_while_tierfs_is_down(self):
        self.tfs[0] = False
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        media = os.path.join(tmp, "Film.mkv")
        cfg = {"scn": "parity-subtitle", "kind": "movie", "end": time.time() + 1000, "shared": {}}
        with mock.patch.object(p, "_ext_subs", lambda pl, rk: ("9", [])), \
                mock.patch.object(self.m, "_streams", lambda pl, rk: (None, [], [])), \
                mock.patch.object(self.m, "_selected", lambda ss: "0"), \
                mock.patch.object(p, "_disk_file", lambda pl, t: media):
            self.assertIsNone(p._subtitle(FakePlex(), p.Title("control", "7"), cfg))
        self.assertEqual(os.listdir(tmp), [])
        self.assertEqual(p.journal_read(), [])
        self.assertEqual(self.kinds(), ["SKIP"])

    def test_arr_row_skips_while_tierfs_is_down(self):
        self.tfs[0] = False
        cfg = {"arr_enabled": True, "arr_id": "r", "arr_disposable": True, "arr_role": "x"}
        seen = []
        with mock.patch.object(p, "_cfg", lambda kind: cfg), mock.patch.object(self.m, "row_of", lambda id: seen.append(id)):
            self.assertIsNone(p._arr_row("arr-rename", "movie"))
        self.assertEqual((self.kinds(), seen), (["SKIP"], []))

    def test_scan_intact_skips_when_the_scan_did_not_run(self):
        md = {"librarySectionID": 1, "Media": [{"Part": [{"file": "/a/b.mkv", "size": 10}]}]}
        t = p.Title("control", "7")
        cfg = {"scn": "parity-scan-intact", "kind": "movie", "end": time.time() + 1000, "shared": {}}
        with mock.patch.object(p, "_meta", lambda *a, **k: md), \
                mock.patch.object(self.m, "_plex_facts", lambda *a, **k: {}), \
                mock.patch.object(p, "_items", lambda *a, **k: 1), \
                mock.patch.object(p, "_scan_folder", lambda *a, **k: p.SCAN_DID_NOT_RUN):
            self.assertIsNone(p._scan_intact(None, t, cfg))
        self.assertEqual([k for k in self.kinds() if k != "INFO"], ["SKIP"])
        self.assertIn("did not run", self.said[-1][2])

    # -- download-original
    def _dl(self, row, sha, zero):
        md = {"Media": [{"Part": [{"key": "/p", "size": 200 * self.m.MIB, "file": "/a/b.mkv"}]}]}

        def fake(plex, path, params=None, rng=None, limit=None, **kw):
            n = limit if limit is not None else 200 * self.m.MIB
            return {"status": 206 if rng else 200, "content_range": f"bytes 0-1/{200 * self.m.MIB}", "length": n,
                    "n": n, "sha": sha, "secs": 1, "complete": True, "error": "", "zero": zero}
        cfg = {"scn": "x", "end": time.time() + 1000}
        with mock.patch.object(p, "_meta", lambda *a, **k: md), mock.patch.object(p, "_download", fake):
            return p._download_original(None, p.Title("offload", "7", row), cfg)

    def test_download_original_of_a_whole_row_with_a_zero_filled_middle_fails(self):
        row = {"state": "whole", "size": 200 * self.m.MIB, "head_len": 10 * self.m.MIB, "sha256": "aaa",
               "lib_path": "/nowhere"}
        self.assertFalse(self._dl(row, "bbb", 0)["bytes equal the source"].ok)  # whole hash differs
        self.assertTrue(self._dl(row, "aaa", 0)["bytes equal the source"].ok)
        row["sha256"] = ""
        got = self._dl(row, "bbb", 3)["bytes equal the source"]  # sampled, with zero blocks
        self.assertFalse(got.ok)

    def test_download_original_of_a_whole_row_without_a_hash_proves_nothing_about_the_source(self):
        row = {"state": "whole", "size": 200 * self.m.MIB, "head_len": 10 * self.m.MIB, "sha256": "",
               "lib_path": "/nowhere"}
        out = self._dl(row, "bbb", 0)
        self.assertEqual(out["bytes equal the source"].value, p.NOT_COMPARED)  # INFO, not a PASS
        self.assertTrue(out["no zero-filled block"].ok)

    # -- arr-delete
    def test_arr_delete_skips_an_item_with_two_media(self):
        class Plex:
            calls = []

            def call(self, method, path, params=None, **kw):
                Plex.calls.append(method)
                return 200, None

        class Item:
            ids = [1]
        row = {"id": "r", "rating_key": "7", "lib_path": "/lib/Film.mkv"}
        two = {"Media": [{"Part": [{"file": "/m/Film.mkv"}]}, {"Part": [{"file": "/m/Film 4k.mkv"}]}]}
        snap = {"state": "offloaded", "link": "ours", "real_local": 0}
        with mock.patch.object(p, "_arr_row", lambda scn, kind: (Plex(), row, Item(), {})), \
                mock.patch.object(p, "_snapshot", lambda id: snap), mock.patch.object(p, "_meta", lambda *a, **k: two):
            p.sc_arr_delete()
        self.assertEqual(self.kinds(), ["SKIP"])
        self.assertNotIn("DELETE", Plex.calls)

    def test_arr_delete_skips_an_episode_held_by_two_arr_episodes(self):
        class Item:
            ids = [1, 2]
        row = {"id": "r", "rating_key": "7", "lib_path": "/lib/Show.mkv"}
        one = {"Media": [{"Part": [{"file": "/m/Show.mkv"}]}]}
        snap = {"state": "offloaded", "link": "ours", "real_local": 0}
        with mock.patch.object(p, "_arr_row", lambda scn, kind: (None, row, Item(), {})), \
                mock.patch.object(p, "_snapshot", lambda id: snap), mock.patch.object(p, "_meta", lambda *a, **k: one):
            p.sc_arr_delete(kind="episode")
        self.assertEqual(self.kinds(), ["SKIP"])

    # -- rename and move
    def test_a_rename_that_changes_nothing_is_a_fail(self):
        class Item:
            def command(self, which, ids=()):
                return "completed"

            def file(self):
                return 1, "/a/Film.mkv", 5
        self.assertFalse(p._replace("s", None, Item(), "rename", [1], "/l", None, 1, "/a/Film.mkv", {}))
        self.assertEqual(self.kinds(), ["PASS", "FAIL"])

        class Item2(Item):
            def file(self):
                return 1, "/a/Film (new).mkv", 5
        self.said.clear()
        self.assertTrue(p._replace("s", None, Item2(), "rename", [1], "/l", None, 1, "/a/Film.mkv", {}))

    class Reg:
        """The runner's register module: a symlink's tierfs id is the name of the directory it points into."""
        @staticmethod
        def _tierfs_link_id(path):
            return os.path.basename(os.readlink(path)) if os.path.islink(path) else None

    def _undo_world(self, dst_exists=True, dst_id="r", arr_path="/arr/Film.e2e.mkv"):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        link, dst = os.path.join(tmp, "Film.mkv"), os.path.join(tmp, "Film.e2e.mkv")
        if dst_exists:
            os.symlink("/tier/" + dst_id, dst)
        state = {"path": arr_path, "cmds": []}

        class Item:
            kind, ids, c = "movie", [1], None

            def command(self, which, ids=()):
                state["cmds"].append(which)
                state["path"] = "/arr/Film.mkv"
                return "completed"

            def file(self):
                return 1, state["path"], 5
        mods = mock.patch.object(self.m, "_offload_mods", lambda: (None, self.Reg, None))
        mods.start()
        self.addCleanup(mods.stop)
        self.state = state
        return link, dst, Item()

    def test_undo_puts_the_link_back_by_itself_and_the_arr_follows(self):
        link, dst, item = self._undo_world()
        row = {"id": "r"}
        k = p.journal_add({"type": "link"})
        ok = p._undo_replace(FakePlex(), item, row, link, dst, "/arr/Film.mkv", {}, key=k)
        self.assertEqual(ok, (True, ""))
        self.assertTrue(os.path.islink(link))
        self.assertFalse(os.path.lexists(dst))
        self.assertEqual(self.state["cmds"], ["rescan"])
        self.assertEqual(p.journal_read(), [])  # the pending record goes only when it is all read back

    def test_undo_finds_the_one_renamed_link_by_its_tierfs_id_when_dst_is_unknown(self):
        link, dst, item = self._undo_world()
        self.assertEqual(p._undo_replace(FakePlex(), item, {"id": "r"}, link, None, "/arr/Film.mkv", {}), (True, ""))
        self.assertTrue(os.path.islink(link))

    def test_undo_never_moves_another_rows_link_or_overwrites_a_file(self):
        link, dst, item = self._undo_world(dst_id="other")
        ok, why = p._undo_replace(FakePlex(), item, {"id": "r"}, link, dst, "/arr/Film.mkv", {})
        self.assertFalse(ok)
        self.assertFalse(os.path.lexists(link))
        self.assertTrue(os.path.islink(dst))
        open(link, "w").write("a real file")  # not a link at all
        ok, why = p._undo_replace(FakePlex(), item, {"id": "r"}, link, dst, "/arr/Film.mkv", {})
        self.assertFalse(ok)
        self.assertIn("left alone", why)
        self.assertEqual(open(link).read(), "a real file")

    def test_undo_does_not_rescan_the_arr_while_tierfs_is_down_and_keeps_the_record(self):
        link, dst, item = self._undo_world()
        self.tfs[0] = False
        k = p.journal_add({"type": "link"})
        ok, why = p._undo_replace(FakePlex(), item, {"id": "r"}, link, dst, "/arr/Film.mkv", {}, key=k)
        self.assertFalse(ok)
        self.assertIn("tierfs", why)
        self.assertEqual(self.state["cmds"], [])
        self.assertTrue(os.path.islink(link))  # the link itself is back
        self.assertEqual(len(p.journal_read()), 1)

    def test_undo_restores_the_arr_record_it_snapshotted(self):
        link, dst, item = self._undo_world()
        put = []
        with mock.patch.object(p, "_arr_restore", lambda it, snap: put.append(snap) or (True, "")):
            ok = p._undo_replace(FakePlex(), item, {"id": "r"}, link, dst, "/arr/Film.mkv", {},
                                 ctx={"arr": {"monitored": True, "file": {"releaseGroup": "G"}}})
        self.assertEqual((ok, len(put)), ((True, ""), 1))

    def test_arr_restore_puts_the_record_back_and_reads_it_back(self):
        store = {"file": {"id": 4, "releaseGroup": "NEW", "quality": {"q": 1}}, "mov": {"monitored": False}}

        class Client:
            def get(self, path, **kw):
                if "moviefile" in path:
                    return dict(store["file"])
                return {"monitored": store["mov"]["monitored"], "movieFile": dict(store["file"])}

            def put(self, path, body):
                (store["file"] if "moviefile" in path else store["mov"]).update(body)
        item = p._ArrItem("movie", Client(), [1])
        with mock.patch.object(self.m, "_arr_file", lambda c, i: (4, "/a", 1)):
            ok, why = p._arr_restore(item, {"monitored": True, "file": {"releaseGroup": "OLD", "quality": {"q": 1}}})
        self.assertEqual((ok, why), (True, ""))
        self.assertEqual((store["file"]["releaseGroup"], store["mov"]["monitored"]), ("OLD", True))

    def test_undo_reports_a_link_it_cannot_find(self):
        link, dst, item = self._undo_world(dst_exists=False)
        ok, why = p._undo_replace(FakePlex(), item, {"id": "r"}, link, dst, "/arr/Film.mkv", {})
        self.assertFalse(ok)
        self.assertNotIn("/", why)

    def _replace_scn(self, play, undo, mode="rename", kind="movie", report=None, order=None):
        class Item:
            def file(self):
                return 1, "/arr/Film.mkv", 5

            def renames(self, fid):
                return [1]
        row = {"id": "r", "rating_key": "7", "size": 10 ** 9, "head_len": 10 ** 6, "tail_len": 0, "state": "offloaded"}
        cfg = dict(p.parse_config({}, {}), replace_mode=mode)
        calls = []

        def undo_rec(*a, **k):
            calls.append("undo")
            if order is not None:
                order.append("undo")
            return undo
        rrep = report or (lambda *a: True)

        def report_rec(*a):
            if order is not None:
                order.append("report")
            return rrep(*a)
        pl = mock.patch.object
        with pl(p, "_arr_row", lambda scn, kind: (object(), row, Item(), cfg)), \
                pl(self.m, "player_client", lambda plex: True), \
                pl(p, "_meta", lambda *a, **k: {"duration": 7_200_000}), \
                pl(self.m, "_ms_at", lambda md, r, off: off), \
                pl(p, "_our_link", lambda r: "/tmp/x-link"), \
                pl(p, "_read_state", lambda *a: {"count": 0, "offset": 0, "last": 0}), \
                pl(p, "_arr_record", lambda it: {"monitored": True, "file": {}}), \
                pl(p, "_replace_play", play), pl(p, "_stop", lambda pl_: None), \
                pl(p, "_restore_report", report_rec), pl(p, "_undo_replace", undo_rec), \
                pl(p.os.path, "lexists", lambda x: False):
            try:
                p.sc_parity_replace_during_play(kind=kind)
            except BaseException as e:  # noqa: B902
                return calls, e
        return calls, None

    def test_the_undo_runs_after_a_successful_replace(self):
        for mode in ("rename", "move"):
            calls, err = self._replace_scn(lambda *a: None, (True, ""), mode)
            self.assertEqual((calls, err), (["undo"], None))

    def test_the_undo_runs_after_a_failing_replace_and_a_failed_undo_exits_non_zero(self):
        def boom(*a):
            raise RuntimeError("x")
        calls, err = self._replace_scn(boom, (True, ""))
        self.assertEqual(calls, ["undo"])
        self.assertIsInstance(err, RuntimeError)
        calls, err = self._replace_scn(lambda *a: None, (False, "gone"))
        self.assertEqual(calls, ["undo"])
        self.assertIsInstance(err, SystemExit)
        self.assertNotEqual(err.code, 0)

    def test_the_undo_comes_before_the_report_and_each_step_has_its_own_try(self):
        order = []

        def broken_report(*a):
            raise BrokenPipeError()
        calls, err = self._replace_scn(lambda *a: None, (True, ""), order=order, report=broken_report)
        self.assertEqual(order, ["undo", "report"])
        self.assertIsNone(err)  # a report that raises does not turn a good undo into a crash
        order.clear()
        calls, err = self._replace_scn(lambda *a: None, (False, "gone"), order=order)
        self.assertEqual(order, ["undo", "report"])  # the failed undo still lets the watched state be put back
        self.assertIsInstance(err, SystemExit)

    def test_the_pending_records_are_written_before_the_replace_and_cleared_after_the_undo(self):
        seen = []

        def play(*a):
            seen.append(sorted(e["type"] for e in p.journal_read()))
        calls, err = self._replace_scn(play, (True, ""))
        self.assertEqual(seen, [["link", "watched"]])
        self.assertNotIn("watched", [e["type"] for e in p.journal_read()])

    def test_a_replace_on_an_episode_skips_unless_a_series_rescan_is_allowed(self):
        with mock.patch.dict(os.environ, {"E2E_ALLOW_SERIES_RESCAN": ""}):
            calls, err = self._replace_scn(lambda *a: self.fail("ran"), (True, ""), kind="episode")
        self.assertEqual((calls, err, self.kinds()), ([], None, ["SKIP"]))

    def test_a_replace_on_a_watched_test_row_skips(self):
        with mock.patch.object(p, "_touch_blocker", lambda *a: "the test row title is already watched"):
            calls, err = self._replace_scn(lambda *a: self.fail("ran"), (True, ""))
        self.assertEqual((calls, err, self.kinds()), ([], None, ["SKIP"]))

    def test_a_rename_is_not_started_while_tierfs_is_down(self):
        self.tfs[0] = False

        class Item:
            def command(s, *a, **k):
                self.fail("the arr was commanded")
        self.assertIsNone(p._replace("s", None, Item(), "rename", [1], "/l", None, 1, "/a/Film.mkv", {}))
        self.assertIsNone(p._replace("s", None, Item(), "move", [1], "/l", "/d", 1, "/a/Film.mkv", {}))
        self.assertEqual(self.kinds(), ["SKIP", "SKIP"])

    def test_upgrade_has_no_undo(self):
        calls, err = self._replace_scn(lambda *a: None, (True, ""), "upgrade")
        self.assertEqual(calls, [])

    # -- the transcoded download's queue
    def test_the_queue_record_goes_only_when_the_queue_is_removed(self):
        for removed, left in ((True, 0), (False, 1)):
            for f in (self.jfile,):
                if os.path.exists(f):
                    os.unlink(f)
            k = p.journal_add({"type": "queue", "qid": 3, "hdr": {}})

            def drop(plex, qid, item, hdr, out, ok=removed):
                out["queue removed"] = p.Outcome(ok, "x")
            with mock.patch.object(p, "_drop_queue", drop):
                p._finish_queue(None, 3, None, {}, {}, k)
            self.assertEqual(len(p.journal_read()), left)

        def boom(*a):
            raise RuntimeError("x")
        k = p.journal_add({"type": "queue", "qid": 4, "hdr": {}})
        out = {}
        with mock.patch.object(p, "_drop_queue", boom):
            p._finish_queue(None, 4, None, {}, out, k)  # never raises; the record stays for the next run
        self.assertFalse(out["queue removed"].ok)
        self.assertIn(k, [e["key"] for e in p.journal_read()])

    # -- skips
    def test_play_scenarios_skip_on_a_whole_try_row(self):
        row = {"state": "whole", "id": "r", "rating_key": "7"}
        for fn in (p.sc_parity_directplay, p.sc_parity_transcode, p.sc_parity_resume, p.sc_parity_two_streams,
                   p.sc_parity_first_frame):
            self.said.clear()
            with mock.patch.object(p, "_pair", lambda *a, **k: (None, p.Title("offload", "7", row),
                                                                 p.Title("control", "8"), p.parse_config({}, {}))):
                fn()
            self.assertEqual(self.kinds(), ["SKIP"], fn.__name__)

    def test_transcoded_download_without_ffmpeg_is_a_skip(self):
        with mock.patch.object(p.shutil, "which", lambda x: None):
            o = p._plays_through("/x", "scn")
        self.assertEqual(o.value, p.NOT_COMPARED)
        self.assertEqual(self.kinds(), ["SKIP"])

    def test_control_that_is_not_whole_is_refused(self):
        class Db:
            def execute(self, q, a=()):
                return [("offloaded",)]
        with mock.patch.object(self.m, "dbro", lambda: Db()):
            self.assertIn("not whole", p._control_not_whole(None, "9"))
        with mock.patch.object(self.m, "dbro", lambda: mock.Mock(execute=lambda q, a=(): [("whole",)])), \
                mock.patch.object(p, "_disk_file", lambda plex, t: "/lnk"), \
                mock.patch.object(p.os.path, "islink", lambda x: True):
            self.assertIn("link", p._control_not_whole(None, "9"))

    def test_arr_row_refuses_a_pick_entry_without_disposable(self):
        os.environ["E2E_ARR_LIFECYCLE"] = "1"
        self.addCleanup(os.environ.pop, "E2E_ARR_LIFECYCLE", None)
        with mock.patch.object(p, "_pick", lambda: {"arrtest": {"id": "x"}}):
            self.assertIsNone(p._arr_row("arr-rename", "movie"))
        self.assertEqual(self.kinds(), ["SKIP"])
        self.assertIn("disposable", self.said[0][2])


class Harness(unittest.TestCase):
    """The host's kill and closed-pipe handling."""

    def setUp(self):
        os.environ.setdefault("PLEX_URL", "http://127.0.0.1:1")
        os.environ.setdefault("PLEX_TOKEN", "t")
        import plex_e2e
        self.m = plex_e2e

    def test_a_sigterm_raises_into_the_finally_path_once(self):
        import signal
        old = self.m.install_signal_handlers()
        self.addCleanup(lambda: [signal.signal(k, v) for k, v in old.items()])
        ran = []
        with self.assertRaises(self.m.Interrupted):
            try:
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(0.05)
            finally:
                os.kill(os.getpid(), signal.SIGTERM)  # a second one must not cut the cleanup short
                time.sleep(0.05)
                ran.append("cleanup")
        self.assertEqual(ran, ["cleanup"])
        self.assertNotIsInstance(self.m.Interrupted("x"), Exception)  # no `except Exception` swallows it

    def test_sigpipe_is_ignored_and_emit_survives_a_broken_pipe(self):
        import signal
        old = self.m.install_signal_handlers()
        self.addCleanup(lambda: [signal.signal(k, v) for k, v in old.items()])
        self.assertEqual(signal.getsignal(signal.SIGPIPE), signal.SIG_IGN)
        real = sys.stdout
        self.addCleanup(lambda: setattr(sys, "stdout", real))
        self.addCleanup(lambda: self.m._PIPE.update(broken=False))

        class Broken:
            def write(self, s):
                raise BrokenPipeError()

            def flush(self):
                raise BrokenPipeError()
        sys.stdout = Broken()
        self.m.emit("line")  # does not raise
        self.m.emit("another")
        self.assertTrue(self.m._PIPE["broken"])

    def test_say_survives_a_broken_pipe_and_still_counts_the_result(self):
        real = sys.stdout
        self.addCleanup(lambda: setattr(sys, "stdout", real))
        self.addCleanup(lambda: self.m._PIPE.update(broken=False))
        n = len(self.m.RESULTS)

        class Broken:
            def write(self, s):
                raise BrokenPipeError()

            def flush(self):
                raise BrokenPipeError()
        sys.stdout = Broken()
        self.m.say("FAIL", "scn", "text")
        self.assertEqual(self.m.RESULTS[n:], [("FAIL", "scn")])
        del self.m.RESULTS[n:]

    def test_register_hooks_the_replay_of_pending_undos(self):
        p.register(self.m, {})
        self.assertIs(self.m.PRE_RUN, p.replay_pending)


class Registration(unittest.TestCase):
    def setUp(self):
        os.environ.setdefault("PLEX_URL", "http://127.0.0.1:1")
        os.environ.setdefault("PLEX_TOKEN", "t")
        os.environ["E2E_PARITY_FILE"] = os.path.join(os.path.dirname(__file__), "parity.py")
        import plex_e2e
        self.m = plex_e2e

    def test_hook_adds_scenarios(self):
        for k in p.SCENARIOS:
            self.m.SCEN.pop(k, None)
        self.m._load_extras()
        self.assertTrue(set(p.SCENARIOS) <= set(self.m.SCEN))

    def test_arr_scenarios_skip_without_flag(self):
        os.environ.pop("E2E_ARR_LIFECYCLE", None)
        p.register(self.m, {})
        got = []
        orig = self.m.say
        self.m.say = lambda k, s, t: got.append((k, s))
        try:
            for fn in (p.sc_arr_rename, p.sc_arr_upgrade, p.sc_arr_delete):
                fn()
        finally:
            self.m.say = orig
        self.assertEqual([g[0] for g in got], ["SKIP"] * 3)

    def collect(self, fns):
        p.register(self.m, {})
        got = []
        orig = self.m.say
        self.m.say = lambda k, s, t: got.append((k, s, t))
        try:
            for fn in fns:
                fn()
        finally:
            self.m.say = orig
        return got

    def test_every_scenario_has_an_episode_variant(self):
        for k in p.BASE:
            self.assertIn(k + "-episode", p.SCENARIOS)
            self.assertEqual(p.SCENARIOS[k + "-episode"].keywords, {"kind": "episode"})
        self.assertNotIn("arr-orphans-episode", p.SCENARIOS)
        self.assertIn("arr-orphans", p.SCENARIOS)
        for k in ("parity-directplay", "parity-transcode", "parity-resume", "parity-two-streams", "parity-first-frame",
                  "parity-ondeck", "parity-scan-intact", "parity-thumbs-markers", "parity-download-original",
                  "parity-download-transcoded", "parity-replace-during-play"):
            self.assertIn(k, p.BASE)

    def test_lifecycle_and_replace_skip_without_flag(self):
        os.environ.pop("E2E_ARR_LIFECYCLE", None)
        names = ["arr-rename", "arr-upgrade", "arr-delete", "parity-replace-during-play"]
        got = self.collect([p.SCENARIOS[n] for n in names] + [p.SCENARIOS[n + "-episode"] for n in names])
        self.assertEqual([g[0] for g in got], ["SKIP"] * 8)
        self.assertEqual([g[1] for g in got], names + [n + "-episode" for n in names])

    def test_replace_skips_without_a_disposable_row(self):
        os.environ["E2E_ARR_LIFECYCLE"] = "1"
        os.environ["E2E_ARR_EPISODE_ROLE"] = "no-such-role"
        try:
            got = self.collect([p.SCENARIOS["parity-replace-during-play-episode"]])
        finally:
            os.environ.pop("E2E_ARR_LIFECYCLE", None)
            os.environ.pop("E2E_ARR_EPISODE_ROLE", None)
        self.assertEqual(got[0][0], "SKIP")
        self.assertIn("no-such-role", got[0][2])

    def test_episode_variant_without_an_episode_try_row_skips(self):
        got = self.collect([p.SCENARIOS["parity-ondeck-episode"], p.SCENARIOS["parity-download-transcoded-episode"]])
        self.assertEqual([(g[0], g[1]) for g in got], [("SKIP", "parity-ondeck-episode"),
                                                        ("SKIP", "parity-download-transcoded-episode")])
        self.assertIn("try_episode", got[0][2])


if __name__ == "__main__":
    unittest.main()
