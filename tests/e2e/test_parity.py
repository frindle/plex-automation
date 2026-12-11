"""Unit tests of the pure logic in parity.py (verdicts, tolerance math, config parsing, the judges of each
scenario) and of its registration. CI only."""
import json
import os
import signal
import stat
import struct
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import parity as p  # noqa: E402

GOOD, BAD = p.Outcome(True, 5), p.Outcome(False)


def write_text(path, text):
    with open(path, "w") as f:
        f.write(text)


def read_text(path):
    with open(path) as f:
        return f.read()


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

    def test_our_srt_needs_our_cue_a_regular_small_file_and_the_recorded_inode(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        mine, plain, big, ln = (os.path.join(tmp, n) for n in ("a.srt", "b.srt", "c.srt", "d.srt"))
        write_text(mine, p.make_srt(30_000))
        write_text(plain, "1\n00:00:01,000 --> 00:00:02,000\nhello\n")
        write_text(big, p.MARKER + "x" * (2 << 20))
        os.symlink(mine, ln)
        ino = os.lstat(mine).st_ino
        self.assertTrue(p._our_srt(mine, ino))
        self.assertTrue(p._our_srt(mine))  # no inode recorded: the cue alone
        self.assertFalse(p._our_srt(mine, ino + 1))
        self.assertFalse(p._our_srt(plain, os.lstat(plain).st_ino))  # the same inode, but not our cue
        self.assertFalse(p._our_srt(big, os.lstat(big).st_ino))
        self.assertFalse(p._our_srt(ln, ino))  # a link is never followed
        self.assertFalse(p._our_srt(os.path.join(tmp, "missing.srt")))
        self.assertTrue(stat.S_ISLNK(os.lstat(ln).st_mode))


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

    class FakePlex:
        """Plex as jobs 0881/0885/0890 saw it: the media playlist lists the whole title at once in 8 s segments
        numbered from 0, with #EXT-X-START at the offset (1972 s: segment 246); every segment before that is
        answered at once with a lone 188 B TS packet, for good ("we got started with an offset"); one from there
        not encoded yet is answered the same way, then with 400 kbps of video. `ready(j, k)` says whether the k-th
        ask of the j-th segment from the start is answered with video. `start` None leaves #EXT-X-START out."""
        def __init__(self, n=400, ready=lambda j, k: True, start=1972.0):
            self.n, self.ready, self.start = n, ready, start
            self.i0 = int(start // 8) if start is not None else 0
            self.got, self.tries, self.sid = [], {}, ""

        def raw(self, path, params=None, extra=None, timeout=None):
            self.sid = (extra or {}).get("X-Plex-Session-Identifier", self.sid)
            if path.endswith("start.m3u8"):
                return 200, b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1720000\nsession/s1/base/index.m3u8\n"
            if path.endswith("index.m3u8"):
                head = f"#EXT-X-START:TIME-OFFSET={self.start}\n" if self.start is not None else ""
                return 200, ("#EXTM3U\n#EXT-X-TARGETDURATION:8\n" + head
                             + "".join(f"#EXTINF:8, nodesc\n{i:05d}.ts\n" for i in range(self.n))).encode()
            if path.endswith(".ts"):
                j = int(path.rsplit("/", 1)[1][:5]) - self.i0
                self.got.append(j)
                self.tries[j] = self.tries.get(j, 0) + 1
                ok = j >= 0 and self.ready(j, self.tries[j])
                return 200, bytes(400_000) if ok else b"G" + bytes(187)
            return 200, b""

        def mc(self, path, params=None):
            return {"TranscodeSession": [{"key": "/transcode/sessions/" + self.sid, "videoDecision": "transcode"}]}

    def _pull(self, fp):
        clock = [1000.0]
        with mock.patch.object(p.time, "time", lambda: clock[0]), \
                mock.patch.object(p.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)):
            r = p._hls_pull(fp, 1, 1972, 2000, 600)
        return r, clock[0] - 1000

    def test_pull_waits_out_not_encoded_answers(self):
        fp = self.FakePlex(ready=lambda i, k: k > 2)  # each segment: two 188 B answers, then video
        r, took = self._pull(fp)
        self.assertTrue(r["started"])
        self.assertEqual(fp.got, [0, 0, 0, 1, 1, 1, 2, 2, 2])
        self.assertEqual(r["segs"], [(8.0, 400_000)] * 3)
        self.assertEqual(r["first"], 6.0)  # the first real segment, not the first answer
        self.assertEqual(r["decision"], "transcode")
        self.assertGreater(p.seg_kbps(sum(b for _, b in r["segs"]), 24), p.TRANSCODE_MIN_KBPS)

    def test_pull_gives_up_a_segment_that_never_fills(self):
        fp = self.FakePlex(ready=lambda i, k: i != 1)
        r, took = self._pull(fp)
        self.assertEqual(fp.got[0], 0)
        self.assertEqual(fp.got[-2:], [2, 3])
        self.assertEqual(set(fp.got[1:-2]), {1})
        self.assertEqual(r["segs"], [(8.0, 400_000), (8.0, 0), (8.0, 400_000), (8.0, 400_000)])
        self.assertLess(took, p.HLS_SEG_WAIT_S + 10)  # not the whole 600 s budget

    def test_pull_with_no_video_reads_zero(self):
        fp = self.FakePlex(ready=lambda i, k: False)  # 0881 read these stubs as segments
        r, took = self._pull(fp)
        self.assertEqual([b for _, b in r["segs"]], [0] * (3 + p.HLS_SPARE_SEGS))
        self.assertIsNone(r["first"])
        self.assertLessEqual(took, 600)

    def test_pull_starts_at_the_offset_segment(self):
        # 0890: segment 0 of a transcode started 1299 s in was a blank packet for all 120 s; Plex filled 162 on
        fp = self.FakePlex()
        r, took = self._pull(fp)
        self.assertEqual(r["start_seg"], 246)
        self.assertEqual(fp.got, [0, 1, 2])  # counted from the start segment: nothing before it was asked
        self.assertEqual(r["first"], 0.0)

    def test_start_index(self):
        body = b"#EXTM3U\n#EXT-X-START:TIME-OFFSET=20.5\n#EXTINF:8,\na.ts\n#EXTINF:8,\nb.ts\n#EXTINF:8,\nc.ts\n"
        self.assertEqual(p.hls_start_index(body, p.parse_hls(body)), 2)
        body0 = b"#EXTM3U\n#EXTINF:8,\na.ts\n#EXTINF:8,\nb.ts\n"
        self.assertEqual(p.hls_start_index(body0, p.parse_hls(body0)), 0)  # no #EXT-X-START
        bad = b"#EXTM3U\n#EXT-X-START:TIME-OFFSET=99\n#EXTINF:x,\na.ts\n"
        self.assertEqual(p.hls_start_index(bad, p.parse_hls(bad)), 0)  # a duration it cannot read

    def test_pull_without_start_tag_begins_at_zero(self):
        fp = self.FakePlex(start=None)
        r, took = self._pull(fp)
        self.assertEqual(r["start_seg"], 0)
        self.assertEqual(fp.got, [0, 1, 2])

    def test_lone_ts_packet_is_no_video(self):
        # 0881: three 188 B answers of 8 s read as "ok 0 kbps"; both bounds now apply
        self.assertLess(p.seg_kbps(3 * 188, 24), p.TRANSCODE_MIN_KBPS)
        self.assertGreater(p.seg_kbps(3 * 1_500_000, 24), p.TRANSCODE_MIN_KBPS)
        self.assertEqual(p.HLS_EMPTY_SEG, 376)

    def test_timeline(self):
        j = b'{"MediaContainer": {"Timeline": [{"type": "music", "state": "stopped"}, {"type": "video", "state": "playing", "time": "61000"}]}}'
        self.assertEqual(p.parse_timeline(j), ("playing", 61000))
        x = '<MediaContainer><Timeline type="photo" state="stopped"/><Timeline type="video" state="paused" time="5"/></MediaContainer>'
        self.assertEqual(p.parse_timeline(x), ("paused", 5))
        self.assertEqual(p.parse_timeline('<MediaContainer><Timeline type="video" state="stopped"/></MediaContainer>'),
                         ("stopped", None))
        self.assertEqual(p.parse_timeline(b"<broken"), ("", None))
        self.assertEqual(p.parse_timeline(""), ("", None))

    def test_the_timeline_names_the_title_the_player_holds(self):
        j = b'{"MediaContainer": {"Timeline": [{"type": "video", "state": "paused", "ratingKey": "7", "key": "/library/metadata/9"}]}}'
        self.assertEqual(p.timeline_item(j), ("paused", "7"))
        x = '<MediaContainer><Timeline type="music" state="stopped"/><Timeline type="video" state="playing" key="/library/metadata/12"/></MediaContainer>'
        self.assertEqual(p.timeline_item(x), ("playing", "12"))
        self.assertEqual(p.timeline_item('<MediaContainer><Timeline type="video" state="stopped"/></MediaContainer>'),
                         ("stopped", ""))
        self.assertEqual(p.timeline_item(b""), ("", ""))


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

    def test_mask_paths_masks_a_quoted_path_whose_name_holds_the_quote(self):
        import plex_e2e
        for raw in ("[Errno 2] No such file: '/srv/lib/Alpha 'n' Beta (2001)/x.mkv'",
                    "[Errno 2] No such file: '/srv/lib/Alpha 'n' Beta (2001)/x.mkv' (while scanning)"):
            m = plex_e2e.mask_paths(raw)
            for word in ("Alpha", "Beta", "2001", "srv", "mkv"):
                self.assertNotIn(word, m, raw)
            self.assertIn("No such file", m)

    def test_client_id_is_stable_and_per_role(self):
        import plex_e2e
        self.assertEqual(plex_e2e.client_id("parity-sync"), plex_e2e.client_id("parity-sync"))
        self.assertNotEqual(plex_e2e.client_id("parity-sync"), plex_e2e.client_id("parity-second"))
        self.assertTrue(plex_e2e.client_id("x").startswith("e2e-x-"))


ZERO = {"count": 0, "offset": 0, "last": 0}


class FakePlex:
    """A Plex server as the harness's token sees it: the watched state of one title (rating key RK) for one account
    (ACCOUNT), the history of finished views, the device list and the sandbox player. It does what the server does:
      - /:/scrobble adds one to the view count, clears the offset, sets lastViewedAt and adds a view to the history
        (from the device the call came from, `api_device`); /:/unscrobble clears the state and leaves the history;
        /:/progress sets the offset and lastViewedAt and adds no view;
      - the history lists finished views only, the newest first, and only those of the title and of the account
        that were asked for (metadataItemID, accountID). A play that was not finished is not in it;
      - while the sandbox player plays the title (play()), each read of the title finds the offset moved on to
        where the player is; a play adds a view only when it runs to the title's end (play_ends());
      - a stop sent to the player makes it send its last position, which the server writes into the title's state
        (the offset where the player is, lastViewedAt now), also for a play that was paused. `stops` False is a
        stop that does not take;
      - `session` False is a server that no longer lists the player's session (it drops one that is paused for
        long) while the player still holds the title; `others` are the sessions of other players.
    `fail` is the path, or the paths, whose call answers 500. `calls` are the calls that can change something,
    `reads` the reads of the session list, the history and the device list. A time is time.time() in whole seconds,
    or `clock` when one is given."""

    RK, ACCOUNT, SHARED = "7", 1, 2
    API, SANDBOX, TV, PHONE = 11, 12, 13, 14  # device ids: the harness's calls, its player, the owner's, a shared user's
    READS = ("/status/sessions", "/status/sessions/history/all", "/devices")

    def __init__(self, count=0, offset=0, last=0, fail=None, clock=None):
        self.st = {"count": count, "offset": offset, "last": last}
        self.fail = {fail} if isinstance(fail, str) else set(fail or ())
        self._clock, self.calls, self.reads = clock, [], []
        self.playing, self.paused, self.at, self.stops, self.session = None, False, 0, True, True
        self.views, self.others, self.api_device = [], [], self.API
        self.devices = [{"id": self.API, "clientIdentifier": "e2e-harness"},
                        {"id": self.SANDBOX, "clientIdentifier": p.H.PLAYER},
                        {"id": self.TV, "clientIdentifier": "the-owners-television"},
                        {"id": self.PHONE, "clientIdentifier": "a-shared-users-phone"}]

    @property
    def clock(self):
        return int(time.time()) if self._clock is None else self._clock

    # -- what happens on the server without a call of the harness
    def play(self, rk=None, at=None, paused=False):
        """The sandbox player holds the title `rk`, at `at` ms (where the title's state is, when not given)."""
        self.playing, self.paused = str(rk or self.RK), paused
        self.at = self.st["offset"] if at is None else at

    def view(self, device, account=None, rk=None, ago=0):
        """A finished view in the history."""
        self.views.append({"ratingKey": str(rk or self.RK), "viewedAt": self.clock - ago, "deviceID": device,
                           "accountID": self.ACCOUNT if account is None else account})

    def watch(self, device=None, account=None):
        """Someone watches the title to its end on a device of their own (the owner on the television, when not
        given). Another account's view does not change the state this account reads."""
        self.view(self.TV if device is None else device, account)
        if account in (None, self.ACCOUNT):
            self.st.update(count=self.st["count"] + 1, offset=0, last=self.clock)

    def play_ends(self):
        """The sandbox player's play runs to the title's end: a finished view, from the player's device."""
        self.playing = None
        self.st.update(count=self.st["count"] + 1, offset=0, last=self.clock)
        self.view(self.SANDBOX)

    def md(self):
        if self.playing == self.RK and not self.paused:
            self.at += 10_000
            self.st.update(offset=self.at, last=self.clock)
        d = {"duration": 7_200_000}
        if self.st["count"]:
            d["viewCount"] = self.st["count"]
        if self.st["offset"]:
            d["viewOffset"] = self.st["offset"]
        if self.st["last"]:
            d["lastViewedAt"] = self.st["last"]
        return d

    def _sessions(self):
        mine = [{"ratingKey": self.playing, "viewOffset": self.at,
                 "Player": {"machineIdentifier": p.H.PLAYER, "state": "paused" if self.paused else "playing"}}]
        return (mine if self.playing and self.session else []) + list(self.others)

    def call(self, method, path, params=None, **kw):
        (self.reads if path in self.READS else self.calls).append(path)
        if path in self.fail:
            return 500, None
        params = params or {}
        mine = str(params.get("key") or self.RK) == self.RK
        if path == "/:/unscrobble" and mine:
            self.st.update(count=0, offset=0, last=0)
        elif path == "/:/scrobble":
            if mine:
                self.st.update(count=self.st["count"] + 1, offset=0, last=self.clock)
            self.view(self.api_device, rk=params.get("key"))
        elif path in ("/:/progress", "/:/timeline") and mine:
            self.st.update(offset=int(params["time"]), last=self.clock)
        elif path == "/player/playback/stop" and self.playing and self.stops:
            if self.playing == self.RK:
                self.st.update(offset=self.at, last=self.clock)
            self.playing = None
        elif path == "/status/sessions":
            return 200, {"MediaContainer": {"Metadata": self._sessions()}}
        elif path == "/status/sessions/history/all":
            views = [v for v in self.views
                     if str(params.get("metadataItemID", v["ratingKey"])) == v["ratingKey"]
                     and str(params.get("accountID", v.get("accountID"))) == str(v.get("accountID"))]
            return 200, {"MediaContainer": {"Metadata": sorted(views, key=lambda v: -v["viewedAt"])}}
        elif path == "/devices":
            return 200, {"MediaContainer": {"Device": list(self.devices)}}
        return 200, None

    def mc(self, path, params=None):
        if path != "/status/sessions":
            return {}
        st, doc = self.call("GET", path, params)
        return ((doc or {}).get("MediaContainer") or {}) if st == 200 else {}

    def raw(self, path, params=None, extra=None, **kw):
        if path != "/player/timeline/poll":
            return 404, b""
        tl = {"type": "video", "state": "stopped"}
        if self.playing:
            tl.update(state="paused" if self.paused else "playing", ratingKey=self.playing,
                      key=f"/library/metadata/{self.playing}", time=self.at)
        return 200, json.dumps({"MediaContainer": {"Timeline": [tl]}}).encode()

    def next_cmd(self):
        return 1


class ScanPlex(FakePlex):
    """A Plex that lists, as the parts of its one item, the video files its last scan of the folder found. `deaf`
    is how many scans it is asked for and does not run."""

    def __init__(self, folder, deaf=0):
        super().__init__()
        self.deaf, self.names = deaf, {n for n in os.listdir(folder) if n.endswith(".mkv")}

    def call(self, method, path, params=None, **kw):
        if path.endswith("/refresh") and (params or {}).get("path"):
            if self.deaf:
                self.deaf -= 1
            else:
                self.names = {n for n in os.listdir(params["path"]) if n.endswith(".mkv")}
        return super().call(method, path, params, **kw)

    def md(self):
        return dict(super().md(), Media=[{"Part": [{"file": "/library/" + n, "exists": True, "accessible": True}]}
                                         for n in sorted(self.names)])


def offload_modules():
    """The runner's own offload modules (paths, register, redownload), imported from the repo without leaving
    them in sys.modules."""
    import importlib
    root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tiering"))
    with mock.patch.object(sys, "path", [root] + sys.path), mock.patch.dict(sys.modules):
        return tuple(importlib.import_module(f"offload.{n}") for n in ("paths", "register", "redownload"))


class FakeRadarr:
    """The Radarr v3 API of one movie, as the runner's ArrClient gives it: get/post/put, and its ArrError when
    the arr does not answer (`down`) or a route is unknown. It knows a file only by the exact path it recorded. A
    RescanMovie drops the record of a file that is no longer at its path and imports the first video in the
    movie's folder as a NEW file record, with an unknown quality and no release group, as Radarr does. While
    `hold` is set a command is taken and left queued, as a busy arr does: it runs at run_queued(). `running` are
    the commands it lists as started (its own scheduled refresh of every movie runs for a long time)."""

    def __init__(self, err, folder, path, record):
        self.err, self.folder, self.down, self.cmds, self.next_id = err, folder, False, [], 41
        self.hold, self.queue, self.running = False, [], []
        self.movie = {"id": 5, "tmdbId": 101, "imdbId": "tt0000101", "monitored": True, "path": folder}
        self.file = dict(record, id=40, path=path, size=1000)

    def _answer(self):
        if self.down:
            raise self.err("the arr did not answer")

    def _movie(self):
        return dict(self.movie, hasFile=bool(self.file), **({"movieFile": dict(self.file)} if self.file else {}))

    def get(self, path, **params):
        self._answer()
        if path == "/api/v3/movie":
            return [self._movie()]
        if path == "/api/v3/movie/5":
            return self._movie()
        if self.file and path == f"/api/v3/moviefile/{self.file['id']}":
            return dict(self.file)
        if path == "/api/v3/command":
            return ([dict(c, status="queued") for c in self.queue]
                    + [dict(c, status="started") for c in self.running])
        if path.startswith("/api/v3/command/"):
            cid = int(path.rsplit("/", 1)[1])
            return {"id": cid, "status": "queued" if any(c["id"] == cid for c in self.queue) else "completed"}
        raise self.err("HTTP 404")

    def put(self, path, body):
        self._answer()
        if self.file and path == f"/api/v3/moviefile/{self.file['id']}":
            self.file.update({k: body[k] for k in ("quality", "releaseGroup") if k in body})
            return dict(self.file)
        if path == "/api/v3/movie/5":
            self.movie["monitored"] = body.get("monitored")
            return self._movie()
        raise self.err("HTTP 404")

    def post(self, path, body):
        self._answer()
        if path != "/api/v3/command":
            raise self.err("HTTP 404")
        self.cmds.append(body.get("name"))
        if self.hold:
            self.queue.append({"id": len(self.cmds), "name": body.get("name"), "body": dict(body)})
        else:
            self._run(body)
        return {"id": len(self.cmds)}

    def run_queued(self):
        todo, self.queue = self.queue, []
        for c in todo:
            self._run(c["body"])

    def _run(self, body):
        if body.get("name") == "RescanMovie":
            if self.file and not os.path.lexists(self.file["path"]):
                self.file = None
            vids = sorted(n for n in os.listdir(self.folder) if n.endswith(".mkv"))
            if self.file is None and vids:
                self.file = {"id": self.next_id, "path": os.path.join(self.folder, vids[0]), "size": 1000,
                             "quality": {"quality": {"name": "Unknown"}}, "releaseGroup": None}
                self.next_id += 1


class Live(unittest.TestCase):
    def setUp(self):
        os.environ.setdefault("PLEX_URL", "http://127.0.0.1:1")
        os.environ.setdefault("PLEX_TOKEN", "t")
        import plex_e2e
        self.m = plex_e2e
        p.register(self.m, {})
        p._OWN.clear()
        self.addCleanup(p._OWN.clear)
        self.said = []
        self.tfs = [True]  # whether tierfs answers healthy
        jd = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(jd, ignore_errors=True))
        self.jfile = os.path.join(jd, "pending.json")
        env = mock.patch.dict(os.environ, {"E2E_PENDING_UNDO_FILE": self.jfile})
        env.start()
        self.addCleanup(env.stop)
        self.m.release_run_lock()
        self.assertIsNone(self.m.take_run_lock())  # as main does: no record is written without it
        self.addCleanup(self.m.release_run_lock)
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

    # -- the watched state: an undo is sent only on proof that the change is the harness's own
    def _record(self, ago=0, **fields):
        """The watched record of a run that found the title unwatched and began `ago` seconds ago. Its key."""
        k = p.journal_add(dict({"type": "watched", "rk": "7", "snap": dict(ZERO)}, **fields))
        self.assertTrue(k)
        if ago:
            self.assertTrue(p.journal_update(k, ts=time.time() - ago))
        return k

    def _run_holds(self, plex, ago=0):
        """A run holds the title: its watched record is written and names the title as the run's. The key."""
        self.patch_meta(plex)
        k = self._record(ago)
        p._OWN["7"] = k
        return k

    @staticmethod
    def _killed():
        """SIGKILL: the run is gone and its records stay."""
        p._OWN.clear()

    def _replay_watched(self, plex):
        self.patch_meta(plex)
        with mock.patch.object(self.m, "Plex", lambda: plex):
            return p.replay_pending()

    def _left_for_the_owner(self, plex, k, why, label=None):
        """The replay sends nothing, changes nothing, keeps the record and says FAIL "needs owner"."""
        before, sent = dict(plex.st), list(plex.calls)
        self.said.clear()
        self.assertFalse(self._replay_watched(plex), label)
        self.assertEqual((plex.calls, plex.st, [e["key"] for e in p.journal_read()]), (sent, before, [k]), label)
        self.assertEqual(self.kinds()[-1], "FAIL", label)
        self.assertIn("watched NOT replayed: needs owner", self.said[-1][2], label)
        self.assertIn(why, self.said[-1][2], label)
        self.assertTrue(p.journal_clear(k))

    def test_restore_state_puts_back_the_state_the_harness_noted_as_its_own(self):
        for change in (lambda plex: p._mark(plex, "/:/scrobble", "7"), lambda plex: p._progress(plex, "7", 900_000)):
            plex = FakePlex()
            k = self._run_holds(plex)
            self.assertEqual(change(plex), 200)
            self.assertEqual(p._journal_get(k)["own"], dict(plex.st, play=False))  # noted right after the call
            self.assertEqual(p._restore_state(plex, "7", ZERO, k), (True, ""))
            self.assertEqual((plex.st, plex.calls[-1]), (ZERO, "/:/unscrobble"))
            self.assertTrue(p.journal_clear(k))

    def test_restore_state_sends_nothing_over_a_change_it_has_no_proof_for(self):
        # whenever the change was made: inside the run's time span too
        now = int(time.time())
        for st in ({"count": 1, "last": now}, {"count": 1, "last": now - 3600}, {"count": 1},
                   {"offset": 900_000, "last": now}, {"count": 2, "offset": 900_000, "last": now}):
            for with_record in (True, False):
                plex = FakePlex(**st)
                self.patch_meta(plex)
                k = self._record() if with_record else None
                before = dict(plex.st)
                ok, why = p._restore_state(plex, "7", ZERO, k)
                self.assertFalse(ok, st)
                self.assertTrue(why.startswith(p.NEEDS_OWNER), why)
                self.assertEqual((plex.calls, plex.st), ([], before), "nothing was sent to Plex")
                p.journal_clear(k)

    def test_restore_state_never_scrobbles_a_watched_snapshot(self):
        for snap in ({"count": 0, "offset": 3_000_000, "last": 100}, {"count": 3, "offset": 0, "last": 100}):
            plex = FakePlex(count=0, offset=0, last=0)
            self.patch_meta(plex)
            ok, why = p._restore_state(plex, "7", snap, self._record())
            self.assertFalse(ok)
            self.assertIn("not scrobbled", why)
            self.assertEqual(plex.calls, [], "nothing was sent to Plex")

    def test_restore_state_keeps_a_view_count_of_n(self):
        plex = FakePlex(count=5, offset=0, last=100)
        snap = {"count": 5, "offset": 0, "last": 100}
        self.patch_meta(plex)
        self.assertEqual(p._restore_state(plex, "7", snap), (True, ""))
        self.assertEqual(plex.calls, [])  # nothing to change: nothing was touched

    def test_restore_state_fails_on_a_non_2xx(self):
        plex = FakePlex()
        k = self._run_holds(plex)
        p._mark(plex, "/:/scrobble", "7")
        plex.fail.add("/:/unscrobble")
        ok, why = p._restore_state(plex, "7", ZERO, k)
        self.assertFalse(ok)
        self.assertIn("500", why)

    def test_replay_never_wipes_a_resume_point_that_is_not_shown_to_be_the_harnesss(self):
        # the killed run's record is 2 h old (a 30-minute run), or 2 days. The account holder started the title
        # since, on a device of their own, and stopped 20 minutes in: a play that was not finished is in no history
        for ago, last_ago in ((7200, 600), (2 * 86400, 2 * 86400 - 1800 - 5400), (60, 5)):
            k = self._record(ago, until=time.time() - ago + 1800)
            plex = FakePlex(count=0, offset=1_200_000, last=int(time.time()) - last_ago)
            self._left_for_the_owner(plex, k, "not one this harness noted", ago)
            self.assertEqual(plex.calls, [])
            self.assertIn(f"discard-undo {k}", self.said[-1][2])  # the line names the record to drop

    def test_replay_undoes_the_change_a_killed_run_noted_as_its_own(self):
        for change in (lambda plex: p._mark(plex, "/:/scrobble", "7"), lambda plex: p._progress(plex, "7", 1_200_000)):
            plex = FakePlex()
            self._run_holds(plex)
            change(plex)
            self._killed()
            p.time.sleep(2 * 86400)  # whenever the next run comes
            self.assertTrue(self._replay_watched(plex))
            self.assertEqual((plex.calls[-1], plex.st, p.journal_read()), ("/:/unscrobble", ZERO, []))

    def test_a_change_made_after_the_harnesss_own_is_not_undone(self):
        # the run set a resume point and was killed; the account holder then watched on from there, or to the end
        for after in (lambda plex: plex.st.update(offset=3_000_000, last=plex.clock), lambda plex: plex.watch()):
            plex = FakePlex()
            k = self._run_holds(plex)
            p._progress(plex, "7", 1_200_000)
            self._killed()
            p.time.sleep(3600)
            after(plex)
            self._left_for_the_owner(plex, k, "")

    def test_the_state_of_the_harnesss_own_play_is_noted_before_the_stop_and_undone(self):
        plex = FakePlex()
        k = self._run_holds(plex)
        plex.play(at=60_000)
        plex.md()
        p._stop(plex)  # notes the play's state, then stops the player, whose last position Plex writes
        own = p._journal_get(k)["own"]
        self.assertEqual((own["play"], own["count"], plex.playing), (True, 0, None))
        self.assertGreater(plex.st["offset"], 60_000)
        self._killed()  # after the stop, before the state was put back
        self.assertTrue(self._replay_watched(plex))
        self.assertEqual((plex.calls, plex.st, p.journal_read()),
                         (["/player/playback/stop", "/:/unscrobble"], ZERO, []))

    def test_no_play_is_noted_that_is_not_shown_to_be_the_sandbox_players(self):
        tv = {"ratingKey": "7", "Player": {"machineIdentifier": "the-owners-television"}}
        for label, world in (
                ("the player does not hold the title", lambda x: None),
                ("the player holds another title", lambda x: x.play("8", at=60_000)),
                ("another player plays the title too", lambda x: (x.play(at=60_000), x.others.append(tv))),
                ("the session list cannot be read", lambda x: (x.play(at=60_000), x.fail.add("/status/sessions"))),
                ("the state is not where the player is", lambda x: (x.play(at=60_000, paused=True),
                                                                    x.st.update(offset=3_000_000, last=x.clock))),
                ("the view count is not the harness's", lambda x: (x.play(at=60_000, paused=True), x.watch()))):
            plex = FakePlex()
            k = self._run_holds(plex)
            world(plex)
            self.assertIsNone(p._note_play(plex, "7"), label)
            self.assertNotIn("own", p._journal_get(k), label)
            self._killed()
            self.assertTrue(p.journal_clear(k))
        self.assertIsNone(p._note_play(FakePlex(), "7"), "no record: nothing to note in")

    def test_replay_undoes_a_play_that_ran_to_its_end_after_the_kill(self):
        # SIGKILL: nothing stopped the sandbox player. It played the title to its end, which Plex lists as a
        # finished view from the player's device; the 30-minute run began 2 h ago
        for label, world, undone in (
                ("the play's own view", lambda x: None, True),
                ("and another title's view, from another device", lambda x: x.view(x.TV, rk="8"), True),
                ("and a view of the title from before the run", lambda x: x.view(x.TV, ago=3 * 86400), True),
                ("and a shared user's view, on their own device", lambda x: x.watch(x.PHONE, x.SHARED), True),
                ("and the account holder's view, on another device", lambda x: x.watch(), False),
                ("a view count above the harness's views", lambda x: x.st.update(count=2), False)):
            plex = FakePlex()
            k = self._run_holds(plex, ago=7200)
            plex.play(at=60_000)
            self._killed()
            p.time.sleep(600)
            plex.play_ends()
            world(plex)
            if not undone:
                self._left_for_the_owner(plex, k, "history", label)
                continue
            self.assertTrue(self._replay_watched(plex), label)
            self.assertEqual((plex.calls, plex.st, p.journal_read()), (["/:/unscrobble"], ZERO, []), label)

    def test_a_finished_view_is_undone_only_when_the_history_and_the_devices_show_it_is_the_harnesss(self):
        def no_device_id(x):
            x.views[-1]["deviceID"] = None

        def no_account(x):
            x.views[-1].pop("accountID")
        for label, world, why in (
                ("the history cannot be read", lambda x: x.fail.add("/status/sessions/history/all"),
                 "history cannot be read"),
                ("the device list cannot be read", lambda x: x.fail.add("/devices"), "device list cannot be read"),
                ("the device has no client identifier", lambda x: x.devices[1].pop("clientIdentifier"), "no completed view"),
                ("the device is not in the list", lambda x: x.devices.pop(1), "no completed view"),
                ("the view names no device", no_device_id, "no completed view"),
                ("the view names no account", no_account, "do not name one account"),
                ("the history lists no view at all", lambda x: x.views.clear(), "no completed view"),
                ("the view is of another title", lambda x: x.views[-1].update(ratingKey="8"), "no completed view"),
                ("the view is older than the record", lambda x: x.views[-1].update(viewedAt=x.clock - 86400),
                 "no completed view")):
            plex = FakePlex()
            k = self._run_holds(plex)
            plex.play(at=60_000)
            self._killed()
            plex.play_ends()
            world(plex)
            self._left_for_the_owner(plex, k, why, label)
            self.assertEqual(plex.calls, [], label)

    def test_replay_stops_a_play_the_killed_run_left_before_it_puts_the_state_back(self):
        # the server lists the play; or it dropped a play that was paused for long, and the player still holds the
        # title: the state's time is then that of the pause, and the stop writes the time now
        for session in (True, False):
            plex = FakePlex(count=0, offset=600_000, last=int(time.time()) - (5 if session else 12 * 3600))
            self._record(ago=12 * 3600)
            plex.play(paused=not session)
            plex.session = session
            self.assertTrue(self._replay_watched(plex), session)
            self.assertIsNone(plex.playing, session)
            self.assertEqual((plex.calls, plex.st, p.journal_read()),
                             (["/player/playback/stop", "/:/unscrobble"], ZERO, []), session)

    def test_replay_does_not_stop_a_player_whose_stop_would_write_over_someone_elses_state(self):
        # the killed run left its player paused on the title. The stop would make the player send its position,
        # which Plex writes into the title's state: over what the account holder did since on another device
        tv = {"ratingKey": "7", "Player": {"machineIdentifier": "the-owners-television"}}
        for label, world in (
                ("they watched it to the end", lambda x: x.watch()),
                ("they stopped further on", lambda x: x.st.update(offset=3_000_000, last=x.clock)),
                ("they play it now", lambda x: x.others.append(tv)),
                ("the session list cannot be read", lambda x: x.fail.add("/status/sessions"))):
            plex = FakePlex(count=0, offset=600_000, last=int(time.time()) - 7200)
            k = self._record(ago=7200)
            plex.play(paused=True)
            world(plex)
            self._left_for_the_owner(plex, k, "the sandbox player holds the title", label)
            self.assertEqual((plex.calls, plex.playing), ([], "7"), label)

    def test_a_stop_that_does_not_take_keeps_the_undo_and_a_later_run_still_makes_it(self):
        plex = FakePlex()
        self.patch_meta(plex)
        plex.stops = False
        self.assertEqual(p._guarded(plex, "scn", p.Title("offload", "7"), lambda: plex.play() or {}, True), {})
        # nothing is put back under a running play (it would not hold), and the undo stays on disk
        self.assertNotIn("/:/unscrobble", plex.calls)
        self.assertEqual((self.kinds()[-1], [e["type"] for e in p.journal_read()], p._OWN), ("FAIL", ["watched"], {}))
        self.assertIn("still plays the title", self.said[-1][2])
        with mock.patch.object(self.m, "Plex", lambda: plex):
            self.assertFalse(p.replay_pending())  # the next run cannot stop it either: the undo stays
        self.assertEqual((plex.calls.count("/:/unscrobble"), len(p.journal_read())), (0, 1))
        # the play went on for 40 more minutes and ended by itself: the history gives that view to the player
        p.time.sleep(2400)
        plex.play_ends()
        with mock.patch.object(self.m, "Plex", lambda: plex):
            self.assertTrue(p.replay_pending())
        self.assertEqual((plex.st, p.journal_read()), (ZERO, []))

    def test_restore_state_stops_no_play_of_another_title(self):
        plex = FakePlex()
        k = self._run_holds(plex)
        p._progress(plex, "7", 5_000)
        plex.play("8", at=60_000)
        self.assertEqual(p._restore_state(plex, "7", ZERO, k), (True, ""))
        self.assertEqual((plex.calls, plex.playing), (["/:/progress", "/:/unscrobble"], "8"))

    def test_a_scrobble_is_noted_only_when_the_count_rose_by_the_harnesss_one(self):
        class Both(FakePlex):  # the account holder's own view of the title lands in the same moment
            def call(s, method, path, params=None, **kw):
                if path == "/:/scrobble":
                    s.watch()
                return FakePlex.call(s, method, path, params, **kw)
        plex = Both()
        k = self._run_holds(plex)
        self.assertEqual(p._mark(plex, "/:/scrobble", "7"), 200)
        self.assertEqual((plex.st["count"], "own" in p._journal_get(k)), (2, False))
        self._killed()
        self._left_for_the_owner(plex, k, "not from a harness device")

    def test_the_runs_own_unscrobble_is_sent_only_over_the_state_its_own_scrobble_made(self):
        plex = FakePlex()
        self._run_holds(plex)
        p._mark(plex, "/:/scrobble", "7")
        self.assertEqual((p._unmark_own(plex, "7"), plex.st), (200, ZERO))
        p._mark(plex, "/:/scrobble", "7")
        plex.watch()  # the account holder watched it too, after the run's scrobble
        sent = list(plex.calls)
        self.assertIsNone(p._unmark_own(plex, "7"))
        self.assertEqual((plex.calls, plex.st["count"]), (sent, 2))
        self._killed()
        self.assertIsNone(p._unmark_own(plex, "7"), "a title the run holds no record for")

    def test_no_scenario_unscrobbles_a_title_before_it_changed_it(self):
        # between the look that found the title unwatched and the scenario's first step, its owner started it
        cfg = {"scn": "scn", "kind": "movie", "shared": {}, "tol_ms": 5_000, "end": time.time() + 10_000}
        for fn in (p._watched, p._resume, p._ondeck):
            plex = FakePlex()
            self._run_holds(plex)
            plex.st.update(offset=1_200_000, last=plex.clock)
            with mock.patch.object(p, "_begin", lambda *a, **k: False), mock.patch.object(p, "_stop", lambda pl: None):
                fn(plex, p.Title("offload", "7"), cfg)
            self.assertNotIn("/:/unscrobble", plex.calls, fn.__name__)
            self._killed()
            p.cmd_discard_undo(["all"])

    def test_a_run_does_not_undo_what_the_owner_did_to_the_title_while_it_ran(self):
        plex = FakePlex()
        self.patch_meta(plex)

        def fn():
            p._progress(plex, "7", 1_000_000)
            plex.watch()  # the account holder finishes the title on a device of their own, during the run
            return {}
        self.assertEqual(p._guarded(plex, "scn", p.Title("offload", "7"), fn, True), {})
        self.assertEqual((plex.st["count"], plex.calls.count("/:/unscrobble")), (1, 0))
        self.assertEqual((self.kinds()[-1], [e["type"] for e in p.journal_read()]), ("FAIL", ["watched"]))
        self.assertIn("needs owner", self.said[-1][2])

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
        plex = FakePlex()
        k = self._run_holds(plex)
        self.assertTrue(p.journal_update(k, extra=1))
        self.assertEqual([e["extra"] for e in p.journal_read()], [1])
        self.assertEqual(p._progress(plex, "7", 5_000), 200)
        self._killed()
        self.assertTrue(self._replay_watched(plex))
        self.assertEqual((plex.st, p.journal_read()), (ZERO, []))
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

    def _srts(self, *texts):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        out = []
        for i, text in enumerate(texts):
            f = os.path.join(tmp, f"{i}.srt")
            with open(f, "w") as fh:
                fh.write(text)
            out.append(f)
        return out

    def test_replay_removes_our_srt_by_inode_and_leaves_another_file(self):
        mine, other = self._srts(p.make_srt(60_000), p.make_srt(60_000))
        p.journal_add({"type": "srt", "path": mine, "ino": os.lstat(mine).st_ino})
        p.journal_add({"type": "srt", "path": other, "ino": os.lstat(other).st_ino + 12345})
        with mock.patch.object(self.m, "Plex", lambda: FakePlex()):
            self.assertFalse(p.replay_pending())
        self.assertFalse(os.path.exists(mine))
        self.assertTrue(os.path.exists(other))
        self.assertEqual(len(p.journal_read()), 1)

    def test_replay_leaves_a_file_with_the_recorded_inode_that_is_not_our_subtitle(self):
        # the inode was reused by a file someone else made at that path: no cue of ours in it
        theirs, = self._srts("1\n00:00:01,000 --> 00:00:03,000\nsomeone's own subtitle\n")
        p.journal_add({"type": "srt", "path": theirs, "ino": os.lstat(theirs).st_ino})
        with mock.patch.object(self.m, "Plex", lambda: FakePlex()):
            self.assertFalse(p.replay_pending())
        self.assertTrue(os.path.exists(theirs))
        self.assertEqual(len(p.journal_read()), 1)

    def test_replay_of_a_subtitle_waits_while_tierfs_is_down_and_needs_the_scan_to_clear(self):
        mine, = self._srts(p.make_srt(60_000))
        p.journal_add({"type": "srt", "path": mine, "ino": os.lstat(mine).st_ino, "rk": "7", "sec": 1,
                       "folder": os.path.dirname(mine)})
        plex = FakePlex()
        self.tfs[0] = False
        with mock.patch.object(self.m, "Plex", lambda: plex):
            self.assertFalse(p.replay_pending())
        self.assertTrue(os.path.exists(mine), "no file goes while no scan may tell Plex")
        self.assertEqual((plex.calls, len(p.journal_read())), ([], 1))
        self.tfs[0] = True
        with mock.patch.object(self.m, "Plex", lambda: plex):
            self.assertTrue(p.replay_pending())
        self.assertFalse(os.path.exists(mine))
        self.assertEqual((plex.calls, p.journal_read()), (["/library/sections/1/refresh", "/library/metadata/7/refresh"], []))

    def test_replay_puts_a_selection_back_with_none_selected(self):
        sel = {"v": "55"}

        class P(FakePlex):
            def call(s, method, path, params=None, **kw):
                if path.startswith("/library/parts/"):
                    sel["v"] = str(params.get("audioStreamID", params.get("subtitleStreamID")))
                return FakePlex.call(s, method, path, params, **kw)
        plex = P()
        p.journal_add({"type": "selection", "rk": "7", "pid": "9", "subtitle": "0", "set": ["55"]})
        with mock.patch.object(self.m, "Plex", lambda: plex), \
                mock.patch.object(self.m, "_streams", lambda pl, rk: ("9", [], [])), \
                mock.patch.object(self.m, "_selected", lambda ss: sel["v"]):
            self.assertTrue(p.replay_pending())
        self.assertEqual((sel["v"], plex.calls, p.journal_read()), ("0", ["/library/parts/9"], []))

    def test_a_selection_is_put_back_only_over_the_choice_the_harness_made(self):
        # the account holder picked another stream since, or the record names no choice of the harness's (a run that
        # was killed before it chose, a record of an older harness). Each PUT is stored as the account's own lasting
        # choice, so none is sent over theirs
        for chose, now in ((["55"], "66"), ([], "55"), (None, "55")):
            plex, rec = FakePlex(), {"type": "selection", "rk": "7", "pid": "9", "audio": "0"}
            k = p.journal_add(rec if chose is None else dict(rec, set=chose))
            self.said.clear()
            with mock.patch.object(self.m, "Plex", lambda: plex), \
                    mock.patch.object(self.m, "_streams", lambda pl, rk: ("9", [], [])), \
                    mock.patch.object(self.m, "_selected", lambda ss: now):
                self.assertFalse(p.replay_pending(), (chose, now))
            self.assertEqual((plex.calls, [e["key"] for e in p.journal_read()]), ([], [k]), (chose, now))
            self.assertEqual(self.kinds()[-1], "FAIL")
            self.assertIn("selection NOT replayed: audio: needs owner", self.said[-1][2])
            self.assertTrue(p.journal_clear(k))

    def test_a_selection_is_not_put_back_while_the_titles_streams_cannot_be_read(self):
        # an item that cannot be read is not an item with no stream selected
        plex = FakePlex()
        with mock.patch.object(self.m, "_streams", lambda pl, rk: (None, [], [])):
            ok, why = p._put_selection(plex, "9", "7", "subtitle", "0", ["55"])
        self.assertFalse(ok)
        self.assertIn("cannot be read", why)
        self.assertEqual(plex.calls, [])

    def test_put_selection_checks_status_and_reads_back(self):
        sel, puts = {"v": "55"}, []

        def run(status, stick=True):
            class P(FakePlex):
                def call(s, method, path, params=None, **kw):
                    puts.append(path)
                    if stick and status == 200:
                        sel["v"] = str(params["audioStreamID"])
                    return status, None
            with mock.patch.object(self.m, "_streams", lambda pl, rk: ("9", [], [])), \
                    mock.patch.object(self.m, "_selected", lambda ss: sel["v"]):
                return p._put_selection(P(), "9", "7", "audio", "0", ["55"])
        self.assertEqual(run(200), (True, ""))
        sel["v"] = "55"
        ok, why = run(500)
        self.assertFalse(ok)
        self.assertIn("500", why)
        sel["v"] = "55"
        ok, why = run(200, stick=False)  # 200 but the selection did not change
        self.assertFalse(ok)
        self.assertIn("read back", why)
        # already as wanted: no PUT, which would store the choice as the account's lasting preference
        sel["v"], puts[:] = "0", []
        self.assertEqual((run(200), puts), ((True, ""), []))

    def test_guarded_restores_after_a_failing_run_and_says_fail(self):
        plex = FakePlex(count=0, offset=0, last=0)
        self.patch_meta(plex)

        def play():
            p._progress(plex, "7", 1_000_000)
            raise RuntimeError("boom")
        t = p.Title("offload", "7")
        with mock.patch.object(p, "_stop", lambda pl: None):
            with self.assertRaises(RuntimeError):
                p._guarded(plex, "scn", t, play, True)
        self.assertEqual((plex.st, plex.calls, p.journal_read()), (ZERO, ["/:/progress", "/:/unscrobble"], []))
        plex2 = FakePlex(count=0, last=0, fail="/:/unscrobble")
        self.patch_meta(plex2)
        self.said.clear()
        with mock.patch.object(p, "_stop", lambda pl: None):
            p._guarded(plex2, "scn", t, lambda: p._progress(plex2, "7", 5_000) and {}, True)
        self.assertIn("FAIL", self.kinds())
        self.assertEqual(len(p.journal_read()), 1)  # the undo stays for the next run

    def test_a_kill_during_one_cleanup_step_still_runs_the_next_and_is_raised_after(self):
        plex = FakePlex()
        self.patch_meta(plex)

        def stop(pl):
            raise KeyboardInterrupt()  # a kill (or ^C) that lands in the stop of the play
        with mock.patch.object(p, "_stop", stop), self.assertRaises(KeyboardInterrupt):
            p._guarded(plex, "scn", p.Title("offload", "7"),
                       lambda: p._progress(plex, "7", 5_000) and {}, True)
        self.assertEqual((plex.st, p.journal_read()), ({"count": 0, "offset": 0, "last": 0}, []))

    def test_a_kill_inside_a_cleanup_steps_error_handler_is_held_and_the_next_steps_run(self):
        cl, ran = p._Cleanup(), []

        def step():
            raise RuntimeError("the step failed")

        def on_error(e):  # the first SIGTERM lands while the failure is being reported
            ran.append("handler")
            if len(ran) == 1:
                raise KeyboardInterrupt()
            return "reported"
        try:
            got = cl.run(step, on_error)
        except KeyboardInterrupt:
            self.fail("the kill left the cleanup step: the steps after it would not run")
        self.assertEqual(got, "reported")  # the handler is run once more: the caller gets its answer
        cl.run(lambda: ran.append("the next step"))
        self.assertEqual(ran, ["handler", "handler", "the next step"])
        with self.assertRaises(KeyboardInterrupt):
            cl.done()

    def test_a_kill_in_the_report_of_a_failed_cleanup_step_still_puts_the_state_back(self):
        plex = FakePlex()
        self.patch_meta(plex)
        said = []

        def say(kind, scn, text):  # the kill lands in the first line said after the stop failed
            said.append(kind)
            if len(said) == 1:
                raise KeyboardInterrupt()

        def stop(pl):
            raise RuntimeError("the player did not answer")
        with mock.patch.object(p, "_stop", stop), mock.patch.object(self.m, "say", say), \
                self.assertRaises(KeyboardInterrupt):
            p._guarded(plex, "scn", p.Title("offload", "7"),
                       lambda: p._progress(plex, "7", 5_000) and {}, True)
        self.assertEqual((plex.st, p.journal_read()), ({"count": 0, "offset": 0, "last": 0}, []))

    def test_a_kill_during_the_replay_ends_it_and_the_records_left_stay_for_the_next_run(self):
        p.journal_add({"type": "selection", "rk": "7", "pid": "9", "audio": "1"})
        plex = FakePlex()
        self._run_holds(plex)
        p._mark(plex, "/:/scrobble", "7")  # the killed run's own change, noted in its record
        self._killed()
        del plex.calls[:]

        def put(*a):
            raise KeyboardInterrupt()
        with mock.patch.object(self.m, "Plex", lambda: plex), mock.patch.object(p, "_put_selection", put), \
                self.assertRaises(KeyboardInterrupt):
            p.replay_pending()
        # an undo may wait minutes and a SIGKILL follows the SIGTERM: none is started after the kill
        self.assertEqual((plex.calls, plex.st["count"]), ([], 1))
        self.assertEqual([e["type"] for e in p.journal_read()], ["selection", "watched"])
        self.assertIn("1 undo(s) were not replayed", self.said[-1][2])
        with mock.patch.object(self.m, "Plex", lambda: plex), \
                mock.patch.object(p, "_put_selection", lambda *a: (True, "")):
            self.assertTrue(p.replay_pending())  # the next run replays them all
        self.assertEqual((plex.st["count"], p.journal_read()), (0, []))

    def test_no_undo_record_is_written_changed_dropped_or_replayed_without_the_run_lock(self):
        k = p.journal_add({"type": "watched", "rk": "7", "snap": {"count": 0, "offset": 0, "last": 0}})
        self.m.release_run_lock()  # a run whose lock could not be taken
        self.assertIsNone(p.journal_add({"type": "selection", "rk": "7", "pid": "9", "audio": "1"}))
        self.assertFalse(p.journal_update(k, extra=1))
        self.assertFalse(p.journal_clear(k))
        on_disk = read_text(self.jfile)
        plex = FakePlex(count=1, last=int(time.time()))
        self.patch_meta(plex)
        with mock.patch.object(self.m, "Plex", lambda: plex):
            self.assertFalse(p.replay_pending())  # the records may be those of a run that is still live
        self.assertEqual((plex.calls, self.kinds()), ([], ["FAIL"]))
        self.assertEqual(p.cmd_discard_undo(["all"]), 3)
        self.assertEqual(read_text(self.jfile), on_disk)
        # and a scenario that needs a record makes no change
        idle, ran = FakePlex(), []
        self.patch_meta(idle)
        self.assertIsNone(p._guarded(idle, "scn", p.Title("offload", "7"), lambda: ran.append(1), True))
        self.assertEqual((ran, self.kinds()[-1], read_text(self.jfile)), ([], "SKIP", on_disk))
        # nor is a file that cannot be read moved aside: it may be one a live run is writing
        write_text(self.jfile, "{not a list")
        self.assertEqual(p.cmd_discard_undo(["all"]), 3)
        self.assertEqual(([n for n in os.listdir(os.path.dirname(self.jfile)) if "discarded" in n],
                          read_text(self.jfile)), ([], "{not a list"))

    def test_a_read_only_scenario_reports_a_watched_change_and_never_reverts_it(self):
        # the owner watches the title on another device while a read-only scenario runs on it
        plex = FakePlex(count=0, offset=0, last=0)
        self.patch_meta(plex)
        t = p.Title("offload", "7")
        with mock.patch.object(p, "_stop", lambda pl: None):
            out = p._guarded(plex, "scn", t, lambda: plex.watch() or {"x": 1}, True, strict=False)
        self.assertEqual(out, {"x": 1})
        self.assertNotIn("/:/unscrobble", plex.calls)
        self.assertEqual((plex.st["count"], p.journal_read()), (1, []))
        self.assertEqual(self.kinds(), ["INFO"])
        self.assertIn("left as it is", self.said[0][2])

    def test_a_title_is_the_runs_own_only_while_its_scenario_runs(self):
        plex = FakePlex()
        self.patch_meta(plex)
        seen = []
        with mock.patch.object(p, "_stop", lambda pl: None):
            p._guarded(plex, "scn", p.Title("offload", "7"),
                       lambda: seen.append((dict(p._OWN), [e["key"] for e in p.journal_read()])) or {}, True)
        self.assertEqual(len(seen), 1)
        own, keys = seen[0]
        self.assertEqual((own, len(keys)), ({"7": keys[0]}, 1))  # its changes are noted in this record
        self.assertEqual((p._OWN, p.journal_read()), ({}, []))
        # a read-only scenario changes nothing: the title is never its own
        with mock.patch.object(p, "_stop", lambda pl: None):
            p._guarded(plex, "scn", p.Title("offload", "7"), lambda: seen.append(dict(p._OWN)) or {}, True,
                       strict=False)
        self.assertEqual(seen[-1], {})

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
                mock.patch.object(self.m, "_streams", lambda pl, rk: ("9", [], [])), \
                mock.patch.object(self.m, "_selected", lambda ss: "0"), \
                mock.patch.object(p, "_disk_file", lambda pl, t: media):
            self.assertIsNone(p._subtitle(FakePlex(), p.Title("control", "7"), cfg))
        self.assertEqual(os.listdir(tmp), [])
        self.assertEqual(p.journal_read(), [])
        self.assertEqual(self.kinds(), ["SKIP"])

    def test_the_written_subtitle_stays_with_its_record_when_tierfs_goes_down_during_the_run(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        media = os.path.join(tmp, "Film.mkv")
        cfg = {"scn": "parity-subtitle", "kind": "movie", "end": time.time() + 1000, "shared": {}}
        looks = []

        def ext_subs(pl, rk):  # Plex never lists the new file; tierfs goes down after the write
            looks.append(1)
            if len(looks) > 1:
                self.tfs[0] = False
            return "9", []
        plex = FakePlex()
        with mock.patch.object(p, "_ext_subs", ext_subs), \
                mock.patch.object(self.m, "_streams", lambda pl, rk: ("9", [], [])), \
                mock.patch.object(self.m, "_selected", lambda ss: "0"), \
                mock.patch.object(p, "_meta", lambda *a, **k: {"duration": 60_000, "librarySectionID": 1}), \
                mock.patch.object(p, "_stop", lambda pl: None), \
                mock.patch.object(p, "_disk_file", lambda pl, t: media):
            out = p._subtitle(plex, p.Title("control", "7"), cfg)
        srt = os.path.join(tmp, "Film.en.srt")
        self.assertTrue(os.path.exists(srt), "no file goes while no scan may tell Plex")
        self.assertFalse(out["cleanup"].ok)
        recs = p.journal_read()
        self.assertEqual([(e["type"], e["path"], e["ino"]) for e in recs], [("srt", srt, os.lstat(srt).st_ino)])
        self.assertEqual(plex.calls, ["/library/sections/1/refresh", "/library/metadata/7/refresh"])  # the add only
        self.tfs[0] = True  # the next run removes it and scans
        with mock.patch.object(self.m, "Plex", lambda: plex), mock.patch.object(p, "_ext_subs", ext_subs):
            self.assertTrue(p.replay_pending())
        self.assertEqual((os.listdir(tmp), p.journal_read()), ([], []))
        self.assertEqual(plex.calls[2:], ["/library/sections/1/refresh", "/library/metadata/7/refresh"])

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

    # -- the written subtitle: its record goes only once Plex shows the stream gone; no kill leaves a stray file
    def _sub_scn(self, ext_subs, plex=None, **patches):
        """_subtitle on a title whose folder is an empty temp one. (folder, the subtitle path, plex, run)."""
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        cfg = {"scn": "parity-subtitle", "kind": "movie", "end": time.time() + 1000, "shared": {}}
        plex = plex or FakePlex()

        def run():
            pl = mock.patch.object
            with pl(p, "_ext_subs", ext_subs), pl(self.m, "_streams", lambda *a: ("9", [], [])), \
                    pl(self.m, "_selected", lambda ss: "0"), pl(p, "_stop", lambda *a: None), \
                    pl(p, "_meta", lambda *a, **k: {"duration": 60_000, "librarySectionID": 1}), \
                    pl(p, "_play_with_sub", lambda *a: p.Outcome(True)), \
                    pl(p, "_disk_file", lambda *a: os.path.join(tmp, "Film.mkv")):
                for name, fn in patches.items():
                    self.enterContext(pl(p.os, name, fn))
                return p._subtitle(plex, p.Title("control", "7"), cfg)
        return tmp, os.path.join(tmp, "Film.en.srt"), plex, run

    def test_the_subtitle_record_goes_only_once_plex_no_longer_lists_the_stream(self):
        for scan_takes in (True, False):
            seen = []

            def ext_subs(pl, rk, seen=seen, takes=scan_takes):  # the written file's stream, once Plex saw the file
                if os.path.exists(srt):
                    seen.append(1)
                return "9", [{"id": 12, "key": "/library/streams/12"}] if seen and (os.path.exists(srt) or not takes) else []
            tmp, srt, plex, run = self._sub_scn(ext_subs)
            out = run()
            self.assertTrue(out["external subtitle listed"].ok)
            self.assertEqual(os.listdir(tmp), [], "the written file is removed")
            self.assertEqual((out["cleanup"].ok, [e["type"] for e in p.journal_read()]),
                             (scan_takes, [] if scan_takes else ["srt"]), scan_takes)
        # the cleanup scan did not take: the next run scans again, and clears the record when the stream is gone
        with mock.patch.object(self.m, "Plex", lambda: plex), mock.patch.object(p, "_ext_subs", ext_subs):
            n = len(plex.calls)
            self.assertFalse(p.replay_pending())
            self.assertIn("still lists a stream", self.said[-1][2])
            self.assertEqual((plex.calls[n:], len(p.journal_read())),
                             (["/library/sections/1/refresh", "/library/metadata/7/refresh"], 1))
            seen.clear()
            self.assertTrue(p.replay_pending())
        self.assertEqual(p.journal_read(), [])

    def test_replay_does_not_take_an_item_it_cannot_read_for_a_stream_that_is_gone(self):
        mine, = self._srts(p.make_srt(60_000))
        p.journal_add({"type": "srt", "path": mine, "ino": os.lstat(mine).st_ino, "rk": "7", "sec": 1,
                       "folder": os.path.dirname(mine), "known": []})
        with mock.patch.object(self.m, "Plex", lambda: FakePlex()), \
                mock.patch.object(p, "_ext_subs", lambda pl, rk: (None, [])):
            self.assertFalse(p.replay_pending())
        self.assertEqual(len(p.journal_read()), 1)

    def test_the_subtitle_undo_waits_for_the_stream_its_run_saw_and_for_no_other(self):
        # a subtitle someone else added since (a subtitle manager, the owner) is another stream: its record's undo
        # is done once the stream of the written file is gone, however long the other one stays
        other = {"id": 31, "key": "/library/streams/31", "codec": "srt", "languageTag": "en"}
        listed = [other, {"id": 12, "key": "/library/streams/12"}]
        mine, = self._srts(p.make_srt(60_000))
        k = p.journal_add({"type": "srt", "path": mine, "ino": os.lstat(mine).st_ino, "rk": "7", "sec": 1,
                           "folder": os.path.dirname(mine), "known": [], "sid": "12"})
        with mock.patch.object(self.m, "Plex", lambda: FakePlex()), \
                mock.patch.object(p, "_ext_subs", lambda pl, rk: ("9", list(listed))):
            self.assertFalse(p.replay_pending())  # Plex still lists the written file's stream
            self.assertEqual(([e["key"] for e in p.journal_read()], os.path.exists(mine)), ([k], False))
            self.assertIn("still lists a stream", self.said[-1][2])
            listed[:] = [other]
            self.assertTrue(p.replay_pending())
        self.assertEqual(p.journal_read(), [])

    def test_a_subtitle_record_that_never_saw_its_stream_waits_only_for_one_that_can_be_the_files(self):
        tmp, rec, k0 = self._srt_rec()
        self.assertTrue(p.journal_clear(k0))
        base = {"type": "srt", "path": rec["path"], "rk": "7", "sec": 1, "folder": tmp, "known": ["5"]}
        for label, stream, waits in (
                ("another language", {"id": 31, "codec": "srt", "languageTag": "de"}, False),
                ("another codec", {"id": 31, "codec": "ass", "languageTag": "en"}, False),
                ("another file", {"id": 31, "codec": "srt", "languageTag": "en", "file": "/m/Film.en.forced.srt"}, False),
                ("a stream that was there before the write", {"id": 5, "codec": "srt", "languageTag": "en"}, False),
                ("the file's language and codec", {"id": 31, "codec": "srt", "languageTag": "en-US"}, True),
                ("the file itself", {"id": 31, "file": "/m/Film.en.srt"}, True),
                ("a stream that says nothing of itself", {"id": 31}, True)):
            k = p.journal_add(dict(base))
            with mock.patch.object(self.m, "Plex", lambda: FakePlex()), \
                    mock.patch.object(p, "_ext_subs", lambda pl, rk, s=stream: ("9", [s])):
                self.assertEqual(p.replay_pending(), not waits, label)
            self.assertEqual([e["key"] for e in p.journal_read()], [k] if waits else [], label)
            self.assertTrue(p.journal_clear(k))

    def test_the_stream_is_named_in_both_records_before_it_is_chosen(self):
        at_put = []

        class P(FakePlex):
            def call(s, method, path, params=None, **kw):
                if path.startswith("/library/parts/"):
                    at_put.append({e["type"]: e for e in p.journal_read()})
                return FakePlex.call(s, method, path, params, **kw)

        def ext_subs(pl, rk):  # the written file's stream, while the file is there
            return "9", [{"id": 12, "key": "/library/streams/12"}] if os.path.exists(srt) else []
        tmp, srt, plex, run = self._sub_scn(ext_subs, plex=P())
        run()
        self.assertEqual(len(at_put), 1)  # the choice; nothing is sent to put back a selection that reads as found
        self.assertEqual((at_put[0]["srt"]["sid"], at_put[0]["selection"]["set"]), ("12", ["12"]))
        self.assertEqual((os.listdir(tmp), p.journal_read()), ([], []))

    def test_no_stream_is_chosen_when_more_than_one_new_stream_appears(self):
        def ext_subs(pl, rk):  # another subtitle of the title is listed by the same scan
            new = [{"id": 12, "key": "/library/streams/12"}, {"id": 13, "key": "/library/streams/13"}]
            return "9", new if os.path.exists(srt) else []
        tmp, srt, plex, run = self._sub_scn(ext_subs)
        out = run()
        self.assertFalse(out["external subtitle listed"].ok)
        self.assertEqual([c for c in plex.calls if c.startswith("/library/parts/")], [])
        self.assertEqual((os.listdir(tmp), p.journal_read()), ([], []))

    def test_a_kill_while_the_subtitle_is_written_leaves_no_file_at_the_subtitle_path(self):
        at_kill = []

        def killed(fd, *a, **k):  # the file is made and still empty
            os.close(fd)
            at_kill.extend(os.listdir(tmp))
            raise KeyboardInterrupt()
        tmp, srt, plex, run = self._sub_scn(lambda pl, rk: ("9", []), fdopen=killed)
        with self.assertRaises(KeyboardInterrupt):
            run()
        # what the kill found was a hidden name of the harness's own, which its record names: never an empty .srt
        self.assertEqual([n.startswith(".e2e-") and n.endswith(".srt.tmp") for n in at_kill], [True])
        self.assertEqual((os.listdir(tmp), p.journal_read()), ([], []))  # and the cleanup removed it

    def _srt_rec(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        rec = {"type": "srt", "path": os.path.join(tmp, "Film.en.srt"),
               "tmp": os.path.join(tmp, p.SRT_TMP.format("0123456789ab")), "ino": None}
        return tmp, rec, p.journal_add(rec)

    def test_a_sigkill_at_any_step_of_the_subtitle_write_leaves_only_what_the_replay_removes(self):
        real = {n: getattr(os, n) for n in ("fdopen", "link", "unlink", "rename")}

        def kill_at(name, first=False):
            def step(*a, **k):
                if first:
                    real[name](*a, **k)
                elif name == "fdopen":
                    os.close(a[0])
                raise KeyboardInterrupt()
            return step

        def no_hard_links(*a, **k):
            raise PermissionError(1, "Operation not permitted")
        for label, patches, at_path in (
                ("the first name is made, nothing is in it yet", {"fdopen": kill_at("fdopen")}, None),
                ("the file has both names", {"unlink": kill_at("unlink")}, "whole"),
                ("no hard links: an empty file of ours took the name", {"link": no_hard_links, "rename": kill_at("rename")}, "empty"),
                ("no hard links: the file was moved to the name", {"link": no_hard_links, "rename": kill_at("rename", True)}, "whole")):
            tmp, rec, k = self._srt_rec()
            with mock.patch.multiple(p.os, **patches), self.assertRaises(KeyboardInterrupt):
                p._write_srt(rec, p.make_srt(60_000), k)
            srt, on_disk = rec["path"], p.journal_read()[-1]
            self.assertEqual(on_disk, dict(rec, key=k, ts=on_disk["ts"]), label)  # the record says each step made
            if at_path is None:
                self.assertFalse(os.path.lexists(srt), label)
            elif at_path == "empty":
                self.assertEqual((os.path.getsize(srt), on_disk.get("direct")), (0, True), label)
            else:
                self.assertTrue(p._our_srt(srt, on_disk["ino"]), label)
            with mock.patch.object(self.m, "Plex", lambda: FakePlex()):
                self.assertTrue(p.replay_pending(), label)
            self.assertEqual((os.listdir(tmp), p.journal_read()), ([], []), label)

    def test_the_subtitle_write_ends_with_one_file_and_never_replaces_another(self):
        def no_hard_links(*a, **k):
            raise PermissionError(1, "Operation not permitted")
        for patches in ({"link": os.link}, {"link": no_hard_links}):
            tmp, rec, k = self._srt_rec()
            with mock.patch.multiple(p.os, **patches):
                p._write_srt(rec, p.make_srt(60_000), k)
            self.assertEqual(os.listdir(tmp), ["Film.en.srt"])
            self.assertTrue(p._our_srt(rec["path"], p.journal_read()[-1]["ino"]))
            self.assertEqual(p._remove_srt(p.journal_read()[-1]), (True, ""))
            self.assertTrue(p.journal_clear(k))
            # a file someone made at the name after the scenario looked: it is not replaced, and it is not removed
            tmp, rec, k = self._srt_rec()
            write_text(rec["path"], "someone's own subtitle")
            with mock.patch.multiple(p.os, **patches), self.assertRaises(FileExistsError):
                p._write_srt(rec, p.make_srt(60_000), k)
            ok, why = p._remove_srt(p.journal_read()[-1])
            self.assertFalse(ok)
            self.assertIn("left alone", why)
            self.assertEqual((os.listdir(tmp), read_text(rec["path"])), (["Film.en.srt"], "someone's own subtitle"))
            self.assertTrue(p.journal_clear(k))

    def test_the_replay_removes_nothing_at_a_subtitle_record_that_is_not_the_harnesss_own(self):
        # an empty file at the path of a record that never said it took the name; a link at the first name
        tmp, rec, k = self._srt_rec()
        write_text(rec["path"], "")
        self.assertFalse(p._remove_srt(rec)[0])
        os.unlink(rec["path"])
        os.symlink(os.path.join(tmp, "elsewhere"), rec["tmp"])
        self.assertFalse(p._remove_srt(rec)[0])
        self.assertTrue(os.path.islink(rec["tmp"]))

    def test_a_record_that_never_gave_a_file_the_subtitle_name_takes_none_from_it(self):
        # the record has a first name and no inode: its run ended before a finished file got the name. A file there
        # is not this record's, even one that holds the harness's cue (another run's, or a copy someone kept)
        tmp, rec, k = self._srt_rec()
        write_text(rec["path"], p.make_srt(60_000))
        self.assertTrue(p._our_srt(rec["path"]))
        ok, why = p._remove_srt(p.journal_read()[-1])
        self.assertFalse(ok)
        self.assertIn("left alone", why)
        self.assertEqual(os.listdir(tmp), ["Film.en.srt"])

    def test_an_empty_file_someone_made_at_the_subtitle_name_is_not_taken_for_the_harnesss_own(self):
        # no hard links: the name is taken by an empty file of the harness's own. One that someone made there first
        # is as empty, and the record must not say the harness made it
        def no_hard_links(*a, **k):
            raise PermissionError(1, "Operation not permitted")
        tmp, rec, k = self._srt_rec()
        write_text(rec["path"], "")
        with mock.patch.object(p.os, "link", no_hard_links), self.assertRaises(FileExistsError):
            p._write_srt(rec, p.make_srt(60_000), k)
        on_disk = p.journal_read()[-1]
        self.assertEqual((bool(on_disk.get("direct")), bool(rec.get("direct"))), (False, False))
        ok, why = p._remove_srt(on_disk)
        self.assertFalse(ok)
        self.assertIn("left alone", why)
        self.assertEqual((os.listdir(tmp), os.path.getsize(rec["path"])), (["Film.en.srt"], 0))

    def test_discard_undo_says_when_a_dropped_subtitle_record_still_has_its_file(self):
        tmp, rec, k = self._srt_rec()
        write_text(rec["tmp"], "")
        self.assertEqual(p.cmd_discard_undo([k]), 0)
        self.assertEqual((os.listdir(tmp), p.journal_read()), ([os.path.basename(rec["tmp"])], []))
        self.assertIn("still on disk", self.said[-1][2])

    # -- arr-move-follow: the runner, running, follows a moved link; the move is always undone
    def _follow_world(self, follows=True, undo_ok=True, paused=False, state="offloaded"):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        link = os.path.join(tmp, "Film.mkv")
        os.symlink("/tier/r.mkv", link)
        dst = p.moved_name(link)
        pause = os.path.join(tmp, "runner.paused")
        if paused:
            write_text(pause, "")
        passes, calls = [0], {"undo": 0, "emit": [], "end": 0}

        def health():  # each look finds one more pass, ended
            passes[0] += 1
            return {"passes": passes[0], "last_pass_ts": float(passes[0]), "last_ok_pass_ts": float(passes[0]),
                    "apply": True}

        def row_of(id):  # the runner's follow: the row's path is where the link is, when it follows at all
            at = dst if follows and os.path.islink(dst) else link
            return {"id": "r", "state": state, "rating_key": "7", "lib_path": at}

        class Item:
            kind, ids = "movie", [1]

            def command(self, which, ids=()):
                return "completed"

            def file(self, strict=False):
                return 1, dst if os.path.islink(dst) else link, 5

        def undo(plex, item, row, lk, d, path0, md, ctx=None, key=None):
            calls["undo"] += 1
            if undo_ok and os.path.islink(d):
                os.rename(d, lk)
            return (True, "") if undo_ok else (False, "the arr cannot be read")
        row = row_of("r")
        for patcher in (mock.patch.dict(os.environ, {"SUPERVISE_PAUSE_FILE": pause}),
                        mock.patch.object(self.m, "health", health),
                        mock.patch.object(self.m, "row_of", row_of),
                        mock.patch.object(self.m, "event_kinds", lambda id, t: ["l_moved"] if follows else []),
                        mock.patch.object(self.m, "events_size", lambda: 0),
                        mock.patch.object(self.m, "emit", lambda t: calls["emit"].append(t)),
                        mock.patch.object(self.m, "_end", lambda *a: calls.__setitem__("end", calls["end"] + 1)),
                        mock.patch.object(p, "_arr_row", lambda scn, kind: (FakePlex(), row, Item(), {})),
                        mock.patch.object(p, "_our_link", lambda r: link),
                        mock.patch.object(p, "_touch_blocker", lambda *a: None),
                        mock.patch.object(p, "_meta", lambda *a, **k: {}),
                        mock.patch.object(p, "_arr_record", lambda item: {"quality": 1}),
                        mock.patch.object(p, "_arr_ref", lambda item: {"tmdb": 1}),
                        mock.patch.object(p, "_undo_replace", undo)):
            patcher.start()
            self.addCleanup(patcher.stop)
        return link, dst, calls

    def test_move_follow_skips_while_the_runner_is_paused_and_touches_nothing(self):
        link, dst, calls = self._follow_world(paused=True)
        p.sc_arr_move_follow()
        self.assertEqual(self.kinds(), ["SKIP"])
        self.assertIn("paused", self.said[-1][2])
        self.assertEqual((os.path.islink(link), os.path.lexists(dst), calls["undo"]), (True, False, 0))

    def test_runner_on_needs_no_pause_file_and_a_healthz_with_apply(self):
        self._follow_world()
        self.assertTrue(p._runner_on())
        with mock.patch.object(self.m, "health", lambda: None):
            self.assertFalse(p._runner_on())
        with mock.patch.object(self.m, "health", lambda: {"apply": False}):
            self.assertFalse(p._runner_on())

    def test_after_a_pass_waits_for_a_pass_that_began_later_and_ended(self):
        seen = iter([{"passes": 4, "last_pass_ts": 9.0, "last_ok_pass_ts": 9.0},  # the pass before the call
                     {"passes": 5, "last_pass_ts": 10.0, "last_ok_pass_ts": 9.0},  # a new one, still running
                     {"passes": 5, "last_pass_ts": 10.0, "last_ok_pass_ts": 10.0}])
        with mock.patch.object(self.m, "health", lambda: next(seen)):
            self.assertTrue(p._after_a_pass())
        with mock.patch.object(self.m, "health", lambda: {"passes": 4, "last_pass_ts": 9.0, "last_ok_pass_ts": 9.0}):
            self.assertFalse(p._after_a_pass(timeout=10))
        with mock.patch.object(self.m, "health", lambda: None):
            self.assertFalse(p._after_a_pass(timeout=10))

    def test_move_follow_passes_when_the_row_follows_there_and_back(self):
        link, dst, calls = self._follow_world()
        p.sc_arr_move_follow()
        self.assertNotIn("FAIL", self.kinds())
        passed = " | ".join(t for k, _, t in self.said if k == "PASS")
        for want in ("lists the link under its new name", "follows the moved link", "l_moved", "follows the link back"):
            self.assertIn(want, passed)
        self.assertEqual((os.path.islink(link), os.path.lexists(dst)), (True, False))
        self.assertEqual((calls["undo"], calls["emit"], calls["end"], p.journal_read()), (1, [], 1, []))

    def test_move_follow_passes_when_a_read_at_the_new_name_promotes_the_row(self):
        link, dst, calls = self._follow_world(state="promoting")
        p.sc_arr_move_follow()
        self.assertNotIn("FAIL", self.kinds())
        self.assertTrue(any(k == "INFO" and "is promoting after the move" in t for k, _, t in self.said))
        self.assertEqual((os.path.islink(link), os.path.lexists(dst), calls["undo"]), (True, False, 1))

    def test_move_follow_fails_when_the_row_failed_even_at_the_new_name(self):
        link, dst, calls = self._follow_world(state="failed")
        p.sc_arr_move_follow()
        fails = [t for k, _, t in self.said if k == "FAIL"]
        self.assertTrue(fails and "follows the moved link" in fails[0])
        self.assertEqual((os.path.islink(link), os.path.lexists(dst), calls["undo"]), (True, False, 1))

    def test_move_follow_fails_when_the_row_stays_and_still_undoes_the_move(self):
        link, dst, calls = self._follow_world(follows=False)
        p.sc_arr_move_follow()
        fails = [t for k, _, t in self.said if k == "FAIL"]
        self.assertEqual(len(fails), 2)
        self.assertIn("follows the moved link", fails[0])
        self.assertIn("l_moved", fails[1])
        self.assertEqual((os.path.islink(link), os.path.lexists(dst), calls["undo"], p.journal_read()),
                         (True, False, 1, []))
        self.assertEqual(calls["emit"], [])

    def test_move_follow_whose_undo_cannot_be_shown_keeps_its_record_and_exits_non_zero(self):
        link, dst, calls = self._follow_world(undo_ok=False)
        with self.assertRaises(SystemExit) as e:
            p.sc_arr_move_follow()
        self.assertEqual(e.exception.code, 3)
        self.assertEqual(calls["emit"], ["RESTORE FAILED row r"])
        self.assertEqual([r["type"] for r in p.journal_read()], ["link"])
        self.assertIn("the arr cannot be read", [t for k, _, t in self.said if k == "FAIL"][-1])

    def test_move_follow_does_not_move_while_tierfs_is_down_and_drops_its_record(self):
        link, dst, calls = self._follow_world()
        self.tfs[0] = False
        p.sc_arr_move_follow()
        self.assertNotIn("FAIL", self.kinds())
        self.assertEqual((os.path.islink(link), os.path.lexists(dst), calls["undo"], p.journal_read()),
                         (True, False, 0, []))

    def test_row_follows_is_not_judged_while_the_runner_is_paused(self):
        checks = {"same item": (True, "yes"), "row follows": (False, "row offloaded, its path has the new name: False")}
        p.report_replace("s", checks, runner_on=False)
        self.assertEqual(self.kinds(), ["PASS", "INFO"])
        self.assertIn("not judged", self.said[-1][2])
        self.said.clear()
        p.report_replace("s", checks, runner_on=True)
        self.assertEqual(self.kinds(), ["PASS", "FAIL"])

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

            def busy(self, sweeps=False):
                return False

            def file(self, strict=False):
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
        # the name the link was taken from went into the record before the move; the caller clears the record
        self.assertEqual([e.get("back") for e in p.journal_read()], [dst])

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
        write_text(link, "a real file")  # not a link at all
        ok, why = p._undo_replace(FakePlex(), item, {"id": "r"}, link, dst, "/arr/Film.mkv", {})
        self.assertFalse(ok)
        self.assertIn("left alone", why)
        self.assertEqual(read_text(link), "a real file")

    def test_undo_does_not_rescan_the_arr_while_tierfs_is_down_and_keeps_the_record(self):
        link, dst, item = self._undo_world()
        self.tfs[0] = False
        k = p.journal_add({"type": "link"})
        ok, why = p._undo_replace(FakePlex(), item, {"id": "r"}, link, dst, "/arr/Film.mkv", {}, key=k)
        self.assertFalse(ok)
        self.assertIn("tierfs", why)
        self.assertEqual(self.state["cmds"], [])
        # the link is not moved back either: the arr, which lists the moved name, could not be told
        self.assertTrue(os.path.islink(dst))
        self.assertFalse(os.path.lexists(link))
        self.assertEqual(len(p.journal_read()), 1)

    def test_move_link_never_replaces_what_stands_at_the_new_name(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        src, dst = os.path.join(tmp, "a.mkv"), os.path.join(tmp, "b.mkv")
        os.symlink("/tier/0123456789abcdef.mkv", src)
        write_text(dst, "made in between")
        with self.assertRaises(FileExistsError):
            p._move_link(src, dst)
        self.assertEqual((os.readlink(src), read_text(dst)), ("/tier/0123456789abcdef.mkv", "made in between"))
        os.unlink(dst)
        p._move_link(src, dst)
        self.assertEqual((os.path.lexists(src), os.readlink(dst)), (False, "/tier/0123456789abcdef.mkv"))

    def test_the_move_does_not_overwrite_a_file_made_at_the_new_name(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        link, dst = os.path.join(tmp, "Film.mkv"), os.path.join(tmp, "Film.e2e.mkv")
        os.symlink("/tier/0123456789abcdef.mkv", link)
        write_text(dst, "made after the check")

        class Item:
            def command(s, *a, **k):
                self.fail("the arr was commanded")
        self.assertFalse(p._replace("s", None, Item(), "move", [], link, dst, 1, "/arr/Film.mkv", {}))
        self.assertEqual((os.path.islink(link), read_text(dst)), (True, "made after the check"))
        self.assertEqual(self.kinds(), ["FAIL"])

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

    # -- the replay of a link record, against the runner's own modules and an arr that knows files by path only
    ID = "0123456789abcdef"
    FILE = {"quality": {"quality": {"name": "Bluray-1080p"}}, "releaseGroup": "GRP"}  # the arr's record of it

    def _arr_world(self):
        """A movie folder holding the test row's tierfs link, a fake Radarr that lists it, and the runner's real
        offload modules (path maps empty: an arr path is the path here)."""
        paths, register, redownload = offload_modules()
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        link = os.path.join(tmp, "Film (2001).mkv")
        os.symlink(f"/tier/{self.ID}.mkv", link)
        arr = FakeRadarr(register.ArrError, tmp, link, dict(self.FILE))
        reg = types.SimpleNamespace(_tierfs_link_id=register._tierfs_link_id, clients_from_env=lambda: ([arr], []))
        env = {k: v for k, v in os.environ.items() if k not in ("TIERING_ARR_PATH_MAP", "TIERING_PATH_MAP")}
        for patcher in (mock.patch.object(self.m, "_offload_mods", lambda: (paths, reg, redownload)),
                        mock.patch.dict(os.environ, env, clear=True),
                        mock.patch.object(self.m, "row_of", lambda id: None)):
            patcher.start()
            self.addCleanup(patcher.stop)
        rec = {"type": "link", "id": self.ID, "link": link, "dst": p.moved_name(link), "path0": link,
               "lib_path": link, "arr": {"monitored": True, "file": dict(self.FILE)},
               "arr_ref": {"kind": "movie", "client": 0, "ids": [5], "series": None,
                           "ident": {"tmdb": 101, "imdb": "tt0000101"}},
               "sec": 1, "folder": tmp}
        return arr, link, rec["dst"], rec

    def _replay(self, plex=None):
        with mock.patch.object(self.m, "Plex", lambda: plex or FakePlex()):
            return p.replay_pending()

    def test_the_arr_item_found_by_path_gives_a_reference_that_finds_it_again(self):
        arr, link, dst, rec = self._arr_world()
        item = p._arr_item({"lib_path": link})
        self.assertEqual(p._arr_ref(item), rec["arr_ref"])
        p._move_link(link, dst)
        arr.post("/api/v3/command", {"name": "RescanMovie", "movieId": 5})  # the arr follows the move
        self.assertIsNone(p._arr_item({"lib_path": link}), "an exact-path lookup finds nothing now")
        again, why = p._arr_item_by_ref(rec["arr_ref"])
        self.assertEqual((again.kind, again.ids, again.file()[1]), ("movie", [5], dst))

    def test_replay_of_a_link_record_after_the_arr_followed_the_move(self):
        arr, link, dst, rec = self._arr_world()
        p.journal_add(rec)
        p._move_link(link, dst)  # the move, then the arr's rescan: it now lists the new name, as a new import
        arr.post("/api/v3/command", {"name": "RescanMovie", "movieId": 5})
        self.assertEqual((arr.file["path"], arr.file["releaseGroup"]), (dst, None))
        plex = FakePlex()  # the run is killed here; the next one replays
        self.assertTrue(self._replay(plex))
        self.assertTrue(os.path.islink(link))
        self.assertFalse(os.path.lexists(dst))
        self.assertEqual((arr.file["path"], arr.file["quality"], arr.file["releaseGroup"]),
                         (link, self.FILE["quality"], "GRP"))
        self.assertEqual(plex.calls, ["/library/sections/1/refresh"])
        self.assertEqual(p.journal_read(), [])

    def test_replay_after_a_kill_that_came_after_the_undos_rescan(self):
        for rescanned in (True, False):  # the arr re-imported the file already, or not yet
            if os.path.exists(self.jfile):
                os.unlink(self.jfile)
            arr, link, dst, rec = self._arr_world()
            p.journal_add(rec)
            p._move_link(link, dst)
            arr.post("/api/v3/command", {"name": "RescanMovie", "movieId": 5})
            p._move_link(dst, link)  # the undo put the link back and sent the rescan; the kill came then
            if rescanned:
                arr.post("/api/v3/command", {"name": "RescanMovie", "movieId": 5})
                self.assertEqual((arr.file["path"], arr.file["releaseGroup"]), (link, None))
            self.assertTrue(self._replay())
            self.assertEqual((arr.file["path"], arr.file["quality"], arr.file["releaseGroup"]),
                             (link, self.FILE["quality"], "GRP"), rescanned)
            self.assertEqual(p.journal_read(), [])

    def test_replay_leaves_the_link_where_it_is_while_the_arr_cannot_be_told(self):
        for why in ("arr down", "tierfs down", "another item"):
            if os.path.exists(self.jfile):
                os.unlink(self.jfile)
            self.tfs[0] = True
            arr, link, dst, rec = self._arr_world()
            p.journal_add(rec)
            p._move_link(link, dst)
            arr.post("/api/v3/command", {"name": "RescanMovie", "movieId": 5})
            n = len(arr.cmds)
            if why == "arr down":
                arr.down = True
            elif why == "tierfs down":
                self.tfs[0] = False
            else:  # the arrs were set up again: another movie sits at the recorded place
                arr.movie.update(tmdbId=999, imdbId="tt0000999")
            plex = FakePlex()
            self.assertFalse(self._replay(plex), why)
            self.assertTrue(os.path.islink(dst), why)
            self.assertFalse(os.path.lexists(link), why)
            self.assertEqual((len(arr.cmds), plex.calls, len(p.journal_read())), (n, [], 1), why)
            arr.down, self.tfs[0] = False, True
            arr.movie.update(tmdbId=101, imdbId="tt0000101")
            self.assertTrue(self._replay(), why)  # the next run, with the arr and tierfs back, does it all
            self.assertTrue(os.path.islink(link), why)
            self.assertEqual((arr.file["path"], arr.file["releaseGroup"], p.journal_read()), (link, "GRP", []), why)

    def test_a_link_record_from_an_older_harness_is_kept_and_left(self):
        arr, link, dst, rec = self._arr_world()
        p.journal_add({k: v for k, v in rec.items() if k != "arr_ref"})
        p._move_link(link, dst)
        self.assertFalse(self._replay())
        self.assertTrue(os.path.islink(dst))
        self.assertIn("discard-undo", self.said[-1][2])

    # -- the link undo against a kill inside a move, a rescan that runs late, and a Plex that did not scan
    def _fresh(self):
        if os.path.exists(self.jfile):
            os.unlink(self.jfile)

    def test_move_link_holds_a_kill_back_until_both_of_its_steps_are_made(self):
        import threading
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        src, dst = os.path.join(tmp, "a.mkv"), os.path.join(tmp, "b.mkv")
        os.symlink("/tier/0123456789abcdef.mkv", src)

        class Killed(BaseException):
            pass

        def on_term(signum, frame):
            raise Killed()
        self.addCleanup(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, on_term))
        real_link = os.link

        def link_then_sigterm(*a, **k):  # the SIGTERM arrives right after the second name is made
            real_link(*a, **k)
            signal.pthread_kill(threading.main_thread().ident, signal.SIGTERM)
        with mock.patch.object(p.os, "link", link_then_sigterm), self.assertRaises(Killed):
            p._move_link(src, dst)
        self.assertEqual((os.listdir(tmp), os.readlink(dst)), (["b.mkv"], "/tier/0123456789abcdef.mkv"))
        self.assertEqual(signal.pthread_sigmask(signal.SIG_BLOCK, []), set())  # and no signal stays held back

    def test_drop_twins_removes_only_a_second_name_of_the_same_link(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        at = {n: os.path.join(tmp, n + ".mkv") for n in "abcdef"}
        os.symlink("/tier/0123456789abcdef.mkv", at["a"])  # the link
        os.link(at["a"], at["b"], follow_symlinks=False)  # its second name
        os.symlink("/tier/0123456789abcdef.mkv", at["c"])  # a copy of it at a name the record holds
        os.symlink("/tier/0123456789abcdef.mkv", at["d"])  # the same target at a name no record holds
        os.symlink("/tier/fedcba9876543210.mkv", at["e"])  # another row's link at a recorded name
        write_text(at["f"], "a real file at a recorded name")
        self.assertEqual(p._drop_twins(at["a"], [at["c"], at["e"], at["f"], None, at["a"]]), 2)
        self.assertEqual(sorted(os.listdir(tmp)), ["a.mkv", "d.mkv", "e.mkv", "f.mkv"])

    def test_replay_removes_the_second_name_a_sigkill_inside_the_move_left(self):
        for hard in (True, False):  # a second name of the link itself, or (no such on the file system) a copy of it
            self._fresh()
            arr, link, dst, rec = self._arr_world()
            p.journal_add(dict(rec, rk="7"))
            if hard:
                os.link(link, dst, follow_symlinks=False)
            else:
                os.symlink(os.readlink(link), dst)
            plex = ScanPlex(os.path.dirname(link))
            self.patch_meta(plex)
            self.assertTrue(self._replay(plex), hard)
            self.assertEqual(os.listdir(os.path.dirname(link)), [os.path.basename(link)], hard)
            self.assertEqual((plex.names, arr.file["path"], arr.file["releaseGroup"], p.journal_read()),
                             ({os.path.basename(link)}, link, "GRP", []), hard)

    def test_replay_after_a_sigkill_inside_the_undos_own_move(self):
        for hard, mode in ((True, "move"), (False, "move"), (False, "rename")):
            self._fresh()
            arr, link, dst, rec = self._arr_world()
            if mode == "rename":  # the arr gave the link a name of its own: only the undo's record knows it
                dst = os.path.join(os.path.dirname(link), "Film (2001) Renamed.mkv")
                rec = dict(rec, dst=None)
            k = p.journal_add(dict(rec, rk="7"))
            p._move_link(link, dst)
            arr.post("/api/v3/command", {"name": "RescanMovie", "movieId": 5})
            self.assertEqual(arr.file["path"], dst)
            # the undo wrote the name it takes the link from, made the link's second name, and was killed
            self.assertTrue(p.journal_update(k, back=dst))
            if hard:
                os.link(dst, link, follow_symlinks=False)
            else:
                os.symlink(os.readlink(dst), link)
            plex = ScanPlex(os.path.dirname(link))
            self.patch_meta(plex)
            self.assertTrue(self._replay(plex), (hard, mode))
            self.assertEqual(os.listdir(os.path.dirname(link)), [os.path.basename(link)], (hard, mode))
            self.assertEqual((plex.names, arr.file["path"], arr.file["releaseGroup"], p.journal_read()),
                             ({os.path.basename(link)}, link, "GRP", []), (hard, mode))

    def test_the_undo_reads_the_arr_after_the_link_is_back_and_follows_a_rescan_that_ran_late(self):
        # the forward rescan was still queued when the undo began (the wait for it can end on "queued"). It runs
        # after the undo's first look at the arr and imports the moved name, which the undo then moves away
        arr, link, dst, rec = self._arr_world()
        p.journal_add(rec)
        p._move_link(link, dst)
        arr.hold = True
        arr.post("/api/v3/command", {"name": "RescanMovie", "movieId": 5})
        arr.hold = False
        self.assertEqual(arr.file["path"], link)  # the arr has not looked yet

        def healthy():  # the undo's tierfs check comes after its first look at the arr and before the move
            arr.run_queued()
            return True
        with mock.patch.object(self.m, "tierfs_healthy", healthy):
            self.assertTrue(self._replay())
        self.assertEqual(os.listdir(os.path.dirname(link)), [os.path.basename(link)])
        self.assertEqual((arr.file["path"], arr.file["quality"], arr.file["releaseGroup"]),
                         (link, self.FILE["quality"], "GRP"))
        self.assertEqual(p.journal_read(), [])

    def test_the_undo_is_not_done_while_a_rescan_of_the_item_is_still_queued(self):
        arr, link, dst, rec = self._arr_world()
        p.journal_add(rec)
        p._move_link(link, dst)
        arr.hold = True
        arr.post("/api/v3/command", {"name": "RescanMovie", "movieId": 5})  # queued, and not run for minutes
        n = len(arr.cmds)
        self.assertFalse(self._replay())
        self.assertIn("still has a rescan or rename of the item queued", self.said[-1][2])
        self.assertTrue(os.path.islink(link))  # the link is back, so the queued rescan finds the original name
        self.assertEqual((len(arr.cmds), len(p.journal_read())), (n, 1))
        arr.hold = False
        arr.run_queued()
        self.assertTrue(self._replay())
        self.assertEqual((arr.file["path"], arr.file["releaseGroup"], p.journal_read()), (link, "GRP", []))

    def test_the_arrs_own_refresh_of_all_its_items_holds_the_undo_only_until_it_runs(self):
        arr, link, dst, rec = self._arr_world()
        p.journal_add(rec)
        p._move_link(link, dst)
        arr.post("/api/v3/command", {"name": "RescanMovie", "movieId": 5})
        sweep = {"id": 90, "name": "RefreshMovie", "body": {}}  # the scheduled refresh of every movie
        arr.queue.append(sweep)  # not begun: it will read this folder, so what it lists then is waited for
        self.assertFalse(self._replay())
        self.assertIn("queued or running", self.said[-1][2])
        self.assertEqual((os.path.islink(link), len(p.journal_read())), (True, 1))
        arr.queue.remove(sweep)
        arr.running.append(sweep)  # it runs now, and for longer than any wait here
        self.assertTrue(self._replay())
        self.assertEqual((arr.file["path"], arr.file["releaseGroup"], p.journal_read()), (link, "GRP", []))

    def test_a_path_the_running_refresh_lists_late_is_seen_by_the_second_look_and_rescanned(self):
        # the arr's own refresh of every movie runs. It read this folder while the link had its other name, and
        # lists that name a moment after the undo's first look found the original one
        arr, link, dst, rec = self._arr_world()
        p.journal_add(rec)
        p._move_link(link, dst)  # the arr still lists the original path: it has not looked
        arr.running.append({"id": 90, "name": "RefreshMovie", "body": {}})
        late, fake_sleep = [], p.time.sleep

        def sleep(s):
            if s == p.ARR_SETTLE_S and not late:
                late.append(1)
                arr.file = {"id": 77, "path": dst, "size": 1000, "quality": {"quality": {"name": "Unknown"}},
                            "releaseGroup": None}
            fake_sleep(s)
        n = len(arr.cmds)
        with mock.patch.object(p.time, "sleep", sleep):
            self.assertTrue(self._replay())
        self.assertEqual((late, arr.cmds[n:]), ([1], ["RescanMovie"]))
        self.assertEqual((arr.file["path"], arr.file["releaseGroup"], p.journal_read()), (link, "GRP", []))

    def test_an_arr_whose_item_cannot_be_read_is_sent_no_rescan(self):
        # its command list answers and the item does not: "no path listed" is not known, so nothing is sent
        arr, link, dst, rec = self._arr_world()
        item, _ = p._arr_item_by_ref(rec["arr_ref"])
        real_get = arr.get

        def get(path, **kw):
            if path.startswith("/api/v3/movie"):
                raise arr.err("HTTP 500")
            return real_get(path, **kw)
        n = len(arr.cmds)
        with mock.patch.object(arr, "get", get):
            ok, why = p._arr_follows(item, link)
        self.assertEqual((ok, arr.cmds[n:]), (False, []))
        self.assertIn("the arr cannot be read", why)

    def test_the_arr_item_is_busy_while_a_command_that_reads_its_folder_is_queued_or_running(self):
        class Client:
            cmds = []

            def get(self, path, **kw):
                return list(self.cmds)
        c = Client()
        movie, episode = p._ArrItem("movie", c, [5]), p._ArrItem("episode", c, [70, 71], series_id=9)
        for item, name, status, body, want, sweep in (
                (movie, "RescanMovie", "queued", {"movieId": 5}, True, False),
                (movie, "RescanMovie", "started", {"movieId": 5}, True, False),
                (movie, "RescanMovie", "completed", {"movieId": 5}, False, False),
                (movie, "RescanMovie", "queued", {"movieId": 6}, False, False),
                (movie, "RefreshMovie", "queued", {"movieIds": [4, 5]}, True, False),
                (movie, "RefreshMovie", "started", {"movieIds": [4, 5]}, True, False),
                (movie, "RefreshMovie", "queued", {"movieIds": []}, True, False),  # every movie, still to begin
                (movie, "RefreshMovie", "started", {"movieIds": []}, False, True),  # and running: not waited for
                (movie, "RefreshMovie", "started", {}, False, True),
                (movie, "RefreshMovie", "completed", {}, False, False),
                (movie, "RenameFiles", "started", {"movieId": 5, "files": [40]}, True, False),
                (movie, "RssSync", "started", {}, False, False),
                (episode, "RescanSeries", "queued", {"seriesId": 9}, True, False),
                (episode, "RescanSeries", "queued", {"seriesId": 8}, False, False),
                (episode, "RenameSeries", "queued", {"seriesIds": [9]}, True, False),
                (episode, "RefreshSeries", "queued", {}, True, False),
                (episode, "RefreshSeries", "started", {}, False, True)):
            c.cmds = [{"name": name, "status": status, "body": body}, "not a command"]
            self.assertEqual((item.busy(), item.busy(sweeps=True)), (want, sweep), (name, status, body))

    def test_the_link_is_not_moved_back_while_the_arr_does_not_answer(self):
        # the scenario's own undo has the arr item in hand: an arr that went down during the run is not left
        # listing a name the link no longer has
        arr, link, dst, rec = self._arr_world()
        item, _ = p._arr_item_by_ref(rec["arr_ref"])
        k = p.journal_add(rec)
        p._move_link(link, dst)
        arr.post("/api/v3/command", {"name": "RescanMovie", "movieId": 5})
        arr.down = True
        plex = FakePlex()
        ok, why = p._undo_replace(plex, item, {"id": self.ID}, link, dst, link, {}, ctx={"arr": rec["arr"]}, key=k)
        self.assertFalse(ok)
        self.assertIn("the arr cannot be read", why)
        self.assertEqual(os.listdir(os.path.dirname(link)), [os.path.basename(dst)])
        self.assertEqual((plex.calls, [e.get("back") for e in p.journal_read()]), ([], [None]))

    def test_the_link_record_goes_only_once_plex_lists_the_original_name_alone(self):
        arr, link, dst, rec = self._arr_world()
        p.journal_add(dict(rec, rk="7"))
        p._move_link(link, dst)
        arr.post("/api/v3/command", {"name": "RescanMovie", "movieId": 5})
        plex = ScanPlex(os.path.dirname(link), deaf=99)  # it saw the moved name, and runs no scan it is asked for
        self.patch_meta(plex)
        self.assertFalse(self._replay(plex))
        self.assertIn("Plex was not shown to list the file", self.said[-1][2])
        self.assertEqual((arr.file["path"], len(p.journal_read())), (link, 1))
        self.assertGreater(plex.calls.count("/library/sections/1/refresh"), 1)  # asked again while it waited
        plex.deaf = 1  # the next run: one more scan that does not run, then one that does
        self.assertTrue(self._replay(plex))
        self.assertEqual((plex.names, p.journal_read()), ({os.path.basename(link)}, []))

    REF = {"kind": "movie", "client": 0, "ids": [1], "series": None, "ident": {"tmdb": 1, "imdb": None}}

    def _replace_scn(self, play, undo, mode="rename", kind="movie", report=None, order=None, ref=REF):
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
                pl(p, "_arr_ref", lambda it: ref), \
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

    def test_the_pending_records_are_written_before_the_replace_and_go_only_after_a_shown_undo(self):
        seen = []

        def play(*a):
            seen.extend(p.journal_read())
        calls, err = self._replace_scn(play, (True, ""))
        self.assertEqual(sorted(e["type"] for e in seen), ["link", "watched"])
        link = next(e for e in seen if e["type"] == "link")
        self.assertEqual((link["arr_ref"]["kind"], link["arr_ref"]["ids"], link["rk"]), ("movie", [1], "7"))
        self.assertNotIn("lib_path", link)  # an exact path finds nothing once the arr followed the move
        self.assertEqual(p.journal_read(), [])  # the undo was shown done: both records are gone
        calls, err = self._replace_scn(lambda *a: None, (False, "the arr did not follow"))
        self.assertIsInstance(err, SystemExit)
        self.assertEqual([e["type"] for e in p.journal_read()], ["link"])  # an undo not shown done keeps its record

    def test_the_replace_is_not_started_without_the_arr_items_identity(self):
        calls, err = self._replace_scn(lambda *a: self.fail("ran"), (True, ""), ref=None)
        self.assertEqual((calls, err, self.kinds(), p.journal_read()), ([], None, ["SKIP"], []))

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

    class Queue:
        """A server's download queue 3 holding item 11. Its items go only by their own DELETE (`item_delete` the
        status it answers; anything but 2xx removes nothing); the queue itself has no DELETE call (404)."""

        def __init__(self, item_delete=200):
            self.items, self.item_delete = [11], item_delete

        def req(self, plex, method, path, params=None, headers=None, timeout=30):
            if path == "/downloadQueue/3/items" and method == "GET":
                return 200, {"MediaContainer": {"DownloadQueueItem": [{"id": i} for i in self.items]}}
            if path.startswith("/downloadQueue/3/items/"):
                i = int(path.rsplit("/", 1)[1])
                if i not in self.items:
                    return 404, None
                if method == "DELETE":
                    if 200 <= self.item_delete < 300:
                        self.items.remove(i)
                    return self.item_delete, None
                return 200, {"MediaContainer": {"DownloadQueueItem": [{"id": i, "status": "available"}]}}
            return 404, None

    def test_a_queue_record_without_an_item_id_removes_every_item_the_queue_lists(self):
        q = self.Queue()
        p.journal_add({"type": "queue", "qid": 3, "hdr": {}})  # a kill before the item id was recorded
        with mock.patch.object(p, "_req", q.req), mock.patch.object(self.m, "Plex", lambda: FakePlex()):
            self.assertTrue(p.replay_pending())
        self.assertEqual((q.items, p.journal_read()), ([], []))

    def test_a_queue_record_stays_while_its_item_is_not_shown_gone(self):
        for rec in ({"type": "queue", "qid": 3, "hdr": {}, "item": 11}, {"type": "queue", "qid": 3, "hdr": {}}):
            if os.path.exists(self.jfile):
                os.unlink(self.jfile)
            q = self.Queue(item_delete=405)  # the item's DELETE is refused, and a read shows it still there
            p.journal_add(rec)
            with mock.patch.object(p, "_req", q.req), mock.patch.object(self.m, "Plex", lambda: FakePlex()):
                self.assertFalse(p.replay_pending())
            self.assertEqual((q.items, len(p.journal_read())), ([11], 1))
            out = {}
            k = p.journal_read()[0]["key"]
            with mock.patch.object(p, "_req", q.req):
                p._finish_queue(None, 3, rec.get("item"), {}, out, k)
            self.assertFalse(out["queue item removed"].ok)
            self.assertEqual(len(p.journal_read()), 1)
            q.item_delete = 200
            with mock.patch.object(p, "_req", q.req):
                p._finish_queue(None, 3, rec.get("item"), {}, out, k)
            self.assertEqual((q.items, p.journal_read()), ([], []))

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
        self.restore_stdout()

        class Broken:
            def write(self, s):
                raise BrokenPipeError()

            def flush(self):
                raise BrokenPipeError()
        sys.stdout = Broken()
        self.m.emit("line")  # does not raise
        self.m.emit("another")
        self.assertTrue(self.m._PIPE["broken"])

    def restore_stdout(self):
        real = sys.stdout

        def put_back():
            if sys.stdout is not real and hasattr(sys.stdout, "close"):
                sys.stdout.close()  # the devnull emit swapped in
            sys.stdout = real
        self.addCleanup(put_back)
        self.addCleanup(lambda: self.m._PIPE.update(broken=False))

    def test_say_survives_a_broken_pipe_and_still_counts_the_result(self):
        self.restore_stdout()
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
        self.assertEqual(self.m.UNDO_CMDS, {"pending-undo": p.cmd_pending_undo, "discard-undo": p.cmd_discard_undo})


class RunLock(unittest.TestCase):
    """plex_e2e.main: one run at a time, the replay of a killed run's undos on every start, and the commands that
    list and drop them."""

    def setUp(self):
        os.environ.setdefault("PLEX_URL", "http://127.0.0.1:1")
        os.environ.setdefault("PLEX_TOKEN", "t")
        import plex_e2e
        self.m = m = plex_e2e
        p.register(m, {})  # whatever ran before: the records these tests write go through this module's host
        jd = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(jd, ignore_errors=True))
        self.jfile = os.path.join(jd, "pending.json")
        self.out, self.ran = [], []
        for patcher in (mock.patch.dict(os.environ, {"E2E_PENDING_UNDO_FILE": self.jfile}),
                        mock.patch.object(m, "install_signal_handlers", lambda: {}),
                        mock.patch.object(m, "emit", self.out.append),
                        mock.patch.object(m, "PRE_RUN", None), mock.patch.object(m, "UNDO_CMDS", {}),
                        mock.patch.dict(m.SCEN, {"noop": lambda: self.ran.append("noop")}),
                        mock.patch.object(m, "RESULTS", [])):
            patcher.start()
            self.addCleanup(patcher.stop)

    def records(self, *types):
        import json
        with open(self.jfile, "w") as f:
            json.dump([{"key": f"k{i}", "type": t, "ts": time.time()} for i, t in enumerate(types)], f)

    def test_a_second_run_exits_at_once_and_never_replays_the_live_runs_records(self):
        import fcntl
        replays = []
        self.m.PRE_RUN = lambda: replays.append(1) or True
        with mock.patch.object(self.m, "_load_extras", lambda quiet=False: None):
            held = os.open(self.jfile + ".lock", os.O_RDWR | os.O_CREAT)  # the live run's lock
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                self.assertEqual(self.m.main(["noop"]), 4)
            finally:
                os.close(held)
            self.assertEqual((replays, self.ran), ([], []))
            self.assertTrue(self.out[-1].startswith("BUSY"))
            self.assertEqual(self.m.main(["noop"]), 0)  # the live run ended: the lock is free
            self.assertEqual((replays, self.ran), ([1], ["noop"]))
            self.assertEqual(self.m.main(["noop"]), 0)  # and a run gives it back when it ends
        self.assertIsNone(self.m._LOCK["fd"])

    def test_the_run_lock_is_taken_on_a_lock_file_this_user_cannot_write(self):
        # a lock file another user made (a root shell in the container): it can be read, not written
        import fcntl
        path = self.jfile + ".lock"
        write_text(path, "")
        real_open = os.open

        def no_write(file, flags, *a, **k):
            if file == path and flags & (os.O_WRONLY | os.O_RDWR):
                raise PermissionError(13, "Permission denied")
            return real_open(file, flags, *a, **k)
        self.addCleanup(self.m.release_run_lock)
        with mock.patch.object(self.m.os, "open", no_write):
            self.assertIsNone(self.m.take_run_lock())
        self.assertTrue(self.m.run_lock_held())
        other = os.open(path, os.O_RDONLY)  # a second run
        self.addCleanup(os.close, other)
        with self.assertRaises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.m.release_run_lock()
        self.assertFalse(self.m.run_lock_held())
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)  # free again once the run ended

    def test_a_run_whose_lock_cannot_be_taken_replays_and_drops_nothing_and_writes_no_record(self):
        self.records("watched")
        on_disk = read_text(self.jfile)

        def no_plex():
            raise AssertionError("a record was replayed without the run lock")
        with mock.patch.object(self.m, "take_run_lock", lambda: "unavailable"), \
                mock.patch.object(self.m, "Plex", no_plex):
            self.assertEqual(self.m.main(["noop"]), 3)  # the records may be a live run's: nothing replayed or run
            self.assertEqual(self.ran, [])
            self.assertTrue(any("the run lock is not held" in ln for ln in self.out))
            self.assertEqual(self.m.main(["discard-undo", "all"]), 3)
            self.assertEqual(read_text(self.jfile), on_disk)
            os.unlink(self.jfile)
            del self.m.RESULTS[:]
            self.assertEqual(self.m.main(["noop"]), 0)  # nothing pending: the run goes on, and can write no record
            self.assertEqual(self.ran, ["noop"])
            self.assertIsNone(p.journal_add({"type": "watched"}))
        self.assertFalse(os.path.exists(self.jfile))

    def test_a_run_of_built_in_scenarios_replays_the_pending_undos_first(self):
        self.records("an unknown kind")  # cannot be replayed: the run must stop before its scenarios
        self.assertEqual(self.m.main(["noop"]), 3)
        self.assertEqual(self.ran, [])
        self.assertIn("RESTORE FAILED", self.out[-1])
        self.assertTrue(any(ln.startswith("FAIL pending-undo") for ln in self.out))

    def test_without_the_module_that_replays_them_a_run_with_pending_undos_refuses(self):
        self.records("watched")
        with mock.patch.object(self.m, "_load_extras", lambda quiet=False: None):
            self.assertEqual(self.m.main(["noop"]), 3)
            self.assertEqual(self.ran, [])
            self.assertIn("RESTORE FAILED", self.out[-1])
            os.unlink(self.jfile)
            self.assertEqual(self.m.main(["noop"]), 0)  # nothing pending: nothing to replay
        self.assertEqual(self.ran, ["noop"])

    def test_pending_undo_lists_and_discard_undo_drops_without_replaying(self):
        import json
        self.records("an unknown kind", "watched")
        self.assertEqual(self.m.main(["pending-undo"]), 0)
        self.assertEqual(sum("k0 an unknown kind written" in ln for ln in self.out), 1)
        self.assertEqual(self.m.main(["discard-undo", "k0"]), 0)
        self.assertEqual([e["key"] for e in json.loads(read_text(self.jfile))], ["k1"])
        self.assertEqual(self.m.main(["discard-undo", "nope"]), 1)
        self.assertEqual(self.m.main(["discard-undo"]), 2)
        self.assertEqual(self.m.main(["discard-undo", "all"]), 0)
        self.assertEqual(json.loads(read_text(self.jfile)), [])
        self.assertEqual(self.ran, [])
        with open(self.jfile, "w") as f:
            f.write("{broken")
        self.assertEqual(self.m.main(["pending-undo"]), 3)
        self.assertEqual(self.m.main(["discard-undo", "all"]), 0)  # moved aside, kept
        self.assertFalse(os.path.exists(self.jfile))
        self.assertEqual(len([n for n in os.listdir(os.path.dirname(self.jfile)) if ".discarded-" in n]), 1)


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
        names = ["arr-rename", "arr-upgrade", "arr-delete", "parity-replace-during-play", "arr-move-follow"]
        got = self.collect([p.SCENARIOS[n] for n in names] + [p.SCENARIOS[n + "-episode"] for n in names])
        self.assertEqual([g[0] for g in got], ["SKIP"] * 10)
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


class TestAudioRestart(unittest.TestCase):
    """parity-audio on a player that does not act on setStreams: after the harness's own part update, the play is
    started again where it was and the new play has to list the new audio stream. Before, the step was a SKIP."""

    def run_audio(self, player_switches, restart_ok=True, vos=(600_000,), rk="7"):
        sel = {"a": "1"}
        begins, calls = [], []
        seq = list(vos)

        def streams(plex, rk):
            audio = [{"id": i, "streamType": 2, "selected": str(i) == sel["a"]} for i in (1, 2)]
            return "p9", audio, []

        def player_cmd(plex, path, args):
            if player_switches:
                sel["a"] = args["audioStreamID"]
                playing["a"] = args["audioStreamID"]
            return 200

        def call(method, path, args):
            sel["a"] = str(args["audioStreamID"])
            return 200, None, None

        def begin(scn, plex, t, offset_ms=None):
            begins.append(offset_ms)
            if offset_ms is not None and not restart_ok:
                return False
            # Plex: a play that starts takes the part's selection; the first one is under way before the switch
            playing["a"] = sel["a"] if offset_ms is not None else "1"
            return True

        def my_session(plex):  # one position per read, the last one repeated
            vo = seq.pop(0) if len(seq) > 1 else seq[0]
            return {"rk": rk, "state": "playing", "vo": vo}

        playing = {"a": "1"}
        md = lambda plex: {"Media": [{"Part": [{"Stream": [{"id": playing["a"], "streamType": 2, "selected": 1}]}]}]}  # noqa: E731
        plex = types.SimpleNamespace(call=call)
        t = types.SimpleNamespace(rk="7", label="offloaded", row=None)
        cfg = {"scn": "parity-audio", "tol_ms": 5000, "end": time.time() + 600}
        with mock.patch.object(p.H, "_streams", streams), \
                mock.patch.object(p.H, "player_cmd", player_cmd), \
                mock.patch.object(p.H, "my_session", my_session), \
                mock.patch.object(p.H, "wait_advancing", lambda plex, rk, w: 12), \
                mock.patch.object(p.H, "say", lambda *a: None), \
                mock.patch.object(p, "_begin", begin), \
                mock.patch.object(p, "_session_md", md), \
                mock.patch.object(p, "_poll", lambda fn, timeout, gap=3: fn()), \
                mock.patch.object(p, "journal_add", lambda rec: "k1"), \
                mock.patch.object(p, "journal_clear", lambda k: calls.append("journal_clear") or True), \
                mock.patch.object(p, "_stop", lambda plex: calls.append("stop")), \
                mock.patch.object(p, "_put_selection", lambda *a, **k: calls.append(("put", a[1:])) or (True, "")):
            return p._audio(plex, t, cfg), begins, calls

    def assert_cleaned_up(self, calls):
        self.assertIn("stop", calls)
        self.assertIn(("put", ("p9", "7", "audio", "1", ["2"])), calls)

    def test_a_player_that_ignores_setstreams_is_restarted_where_it_was_and_must_play_the_new_track(self):
        out, begins, calls = self.run_audio(player_switches=False, vos=(600_000, 601_000, 603_000))
        self.assertEqual(begins, [None, 601_000])
        self.assertTrue(out["play restarted on the new track"].ok)
        self.assertTrue(out["session lists the new track"].ok)
        self.assertTrue(out["server shows new track"].ok)
        self.assertIn("part update", out["server shows new track"].value)
        self.assertTrue(out["position kept"].ok)
        self.assert_cleaned_up(calls)

    def test_a_restart_that_lands_far_from_where_it_was_fails_position_kept(self):
        out, _, _ = self.run_audio(player_switches=False, vos=(600_000, 601_000, 30_000))
        self.assertTrue(out["play restarted on the new track"].ok)
        self.assertFalse(out["position kept"].ok)

    def test_a_restart_that_does_not_start_fails_the_step(self):
        out, begins, calls = self.run_audio(player_switches=False, restart_ok=False)
        self.assertFalse(out["play restarted on the new track"].ok)
        self.assertFalse(out["session lists the new track"].ok)
        self.assert_cleaned_up(calls)

    def test_a_player_that_acts_on_setstreams_is_not_restarted(self):
        out, begins, calls = self.run_audio(player_switches=True)
        self.assertEqual(begins, [None])
        self.assertNotIn("play restarted on the new track", out)
        self.assertIn("player's command", out["server shows new track"].value)
        self.assertTrue(out["session lists the new track"].ok)
        self.assert_cleaned_up(calls)

    def test_a_session_without_a_position_is_a_skip_not_a_restart_at_the_head(self):
        out, begins, calls = self.run_audio(player_switches=False, vos=(0,))
        self.assertIsNone(out)
        self.assertEqual(begins, [None])
        self.assert_cleaned_up(calls)

    def test_a_session_of_another_title_is_a_skip(self):
        out, begins, _ = self.run_audio(player_switches=False, rk="8")
        self.assertIsNone(out)
        self.assertEqual(begins, [None])


if __name__ == "__main__":
    unittest.main()
