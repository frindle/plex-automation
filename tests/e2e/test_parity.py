"""Unit tests of the pure logic in parity.py (verdicts, tolerance math, config parsing, the judges of each
scenario) and of its registration. CI only."""
import os
import stat
import struct
import sys
import unittest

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
