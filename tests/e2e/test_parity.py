"""Unit tests of the pure logic in parity.py (verdicts, tolerance math, config parsing). CI only."""
import os
import stat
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


if __name__ == "__main__":
    unittest.main()
