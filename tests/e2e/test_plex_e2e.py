"""Unit test of the harness's Plex client and session parsing against a fake server (sandbox or CI only)."""
import array
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(__file__))
PLAYER = "e2e00000-0000-4000-8000-00000000e2e0"
SEEN = []


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        SEEN.append((self.path, self.headers.get("X-Plex-Token"), self.headers.get("X-Plex-Target-Client-Identifier")))
        if self.path.startswith("/status/sessions"):
            doc = {"MediaContainer": {"Metadata": [{"ratingKey": "7", "viewOffset": 5000,
                   "Player": {"machineIdentifier": PLAYER, "state": "playing"},
                   "Media": [{"Part": [{"size": 100, "file": "x"}]}]}]}}
        elif self.path.startswith("/clients"):
            doc = {"MediaContainer": {"Server": [{"machineIdentifier": PLAYER, "protocolCapabilities": "timeline,playback"}]}}
        else:
            self.send_response(404)
            self.end_headers()
            return
        b = json.dumps(doc).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b)


class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        os.environ["PLEX_URL"] = f"http://127.0.0.1:{cls.srv.server_port}"
        os.environ["PLEX_TOKEN"] = "tok"
        import plex_e2e
        cls.m = plex_e2e

    def setUp(self):  # a runner that resets the environment before each test (the repo's pytest setup) undoes the above
        os.environ["PLEX_URL"] = f"http://127.0.0.1:{self.srv.server_port}"
        os.environ["PLEX_TOKEN"] = "tok"

    def test_session_parsed(self):
        s = self.m.my_session(self.m.Plex())
        self.assertEqual((s["rk"], s["state"], s["vo"], s["sizes"]), ("7", "playing", 5000, [100]))

    def test_client_listed_and_token_is_header_only(self):
        c = self.m.player_client(self.m.Plex())
        self.assertIn("playback", c["protocolCapabilities"])
        self.assertTrue(all("tok" not in p for p, _, _ in SEEN))

    def test_http_error_is_not_an_exception(self):
        self.assertEqual(self.m.Plex().call("GET", "/nope")[0], 404)

    def test_target_header(self):
        self.m.Plex().call("GET", "/clients", target=PLAYER)
        self.assertEqual(SEEN[-1][2], PLAYER)


BLOB = bytes(range(256)) * (3 * 4096)  # 3 MiB
DL = {"drop": True, "range": True, "asks": []}


class D(http.server.BaseHTTPRequestHandler):
    """A part download that drops the first connection after 1 MiB, and honours Range unless told not to."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        rng = self.headers.get("Range") if DL["range"] else None
        DL["asks"].append(rng)
        start = int(rng.split("=")[1].rstrip("-")) if rng else 0
        body = BLOB[start:]
        self.send_response(206 if rng else 200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if DL["drop"]:
            DL["drop"] = False
            self.wfile.write(body[:1 << 20])
            self.wfile.flush()
            self.connection.shutdown(2)
            return
        self.wfile.write(body)


class Download(unittest.TestCase):
    def setUp(self):
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), D)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        DL.update(drop=True, range=True, asks=[])

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def fetch(self):
        import hashlib
        import plex_e2e as e
        n, sha, _, resumes, _ = e.fetch_resuming(f"http://127.0.0.1:{self.srv.server_port}", "tok", "/library/parts/1/f.mkv",
                                                 len(BLOB), 60, read_timeout_s=10)
        return n, sha == hashlib.sha256(BLOB).hexdigest(), resumes

    def test_a_dropped_download_goes_on_from_the_byte_reached(self):
        self.assertEqual(self.fetch(), (len(BLOB), True, 1))
        self.assertEqual(DL["asks"], [None, "bytes=1048576-"])

    def test_a_server_that_ignores_range_is_read_again_from_the_start(self):
        DL["range"] = False
        self.assertEqual(self.fetch(), (len(BLOB), True, 1))


DQ = {"polls": 0, "status": ["deciding", "processing", "available"], "seen": [], "deleted": []}


class Q(http.server.BaseHTTPRequestHandler):
    """A server download queue: queue 7, item 3 converts in a few polls, then its media is BLOB."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, code, doc):
        b = json.dumps({"MediaContainer": doc}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        DQ["seen"].append(("POST", self.path, self.headers.get("X-Plex-Client-Identifier"), self.headers.get("X-Plex-Token")))
        if self.path == "/downloadQueue":
            return self._json(200, {"DownloadQueue": [{"id": 7, "status": "deciding"}]})
        if self.path.startswith("/downloadQueue/7/add?"):
            return self._json(200, {"AddedQueueItems": [{"key": "/library/metadata/42", "id": 3}]})
        self._json(404, {})

    def do_GET(self):
        DQ["seen"].append(("GET", self.path, self.headers.get("X-Plex-Client-Identifier"), self.headers.get("X-Plex-Token")))
        if self.path == "/downloadQueue/7/items/3":
            st = DQ["status"][min(DQ["polls"], len(DQ["status"]) - 1)]
            DQ["polls"] += 1
            return self._json(200, {"DownloadQueueItem": [{"id": 3, "status": st, "error": "boom" if st == "error" else None,
                                                           "DecisionResult": {"directPlayDecisionCode": 3000},
                                                           "TranscodeSession": {"progress": 50.0, "speed": 4.1}}]})
        if self.path == "/downloadQueue/7/item/3/media":
            self.send_response(200)
            self.send_header("Content-Length", str(len(BLOB)))
            self.end_headers()
            self.wfile.write(BLOB)
            return
        self._json(404, {})

    def do_DELETE(self):
        DQ["deleted"].append(self.path)
        self._json(200, {})


class Convert(unittest.TestCase):
    def setUp(self):
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Q)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        DQ.update(polls=0, status=["deciding", "processing", "available"], seen=[], deleted=[])
        os.environ["PLEX_URL"] = f"http://127.0.0.1:{self.srv.server_port}"
        os.environ["PLEX_TOKEN"] = "tok"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def run_it(self):
        import io
        import plex_e2e as e
        sink = io.BytesIO()
        return e.convert_download(e.Plex(), "42", sink, 60, {"videoQuality": "60"}, poll_s=0.01, read_timeout_s=10), sink

    def test_the_converted_file_is_fetched_once_available_and_the_item_removed(self):
        import hashlib
        import urllib.parse
        out, sink = self.run_it()
        self.assertEqual((out["status"], out["n"], out["fetch_err"]), ("available", len(BLOB), ""))
        self.assertEqual(out["sha"], hashlib.sha256(BLOB).hexdigest())
        self.assertEqual(sink.getvalue(), BLOB)
        self.assertEqual(out["decision"]["directPlayDecisionCode"], 3000)
        self.assertEqual(DQ["deleted"], ["/downloadQueue/7/items/3"])
        add = next(p for m, p, _, _ in DQ["seen"] if "/add?" in p)
        q = dict(urllib.parse.parse_qsl(add.split("?", 1)[1]))
        self.assertEqual((q["keys"], q["path"], q["videoQuality"], q["directStream"], q["videoResolution"]),
                         ("/library/metadata/42", "/library/metadata/42", "60", "0", "1280x720"))
        self.assertTrue(all(c == "e2e-harness-convert" and t == "tok" and "tok" not in p for _, p, c, t in DQ["seen"]))

    def test_a_failed_conversion_is_not_fetched_but_still_removed(self):
        DQ["status"] = ["processing", "error"]
        out, sink = self.run_it()
        self.assertEqual((out["status"], out["error"], out["n"]), ("error", "boom", 0))
        self.assertFalse(any("/media" in p for _, p, _, _ in DQ["seen"]))
        self.assertEqual(DQ["deleted"], ["/downloadQueue/7/items/3"])


class LtRuns(unittest.TestCase):
    def runs(self, **env):
        import plex_e2e as e
        return e.lt_runs(env)

    def test_unset_is_one_ipad_download_of_the_row(self):
        self.assertEqual(self.runs(E2E_LT_ID="abc"), [{"id": "abc", "label": "720p-4M", "params": {}}])
        self.assertEqual(self.runs(E2E_L_ID="def", E2E_LT_PROFILE="copy-video")[0]["params"]["directStream"], "1")

    def test_profiles_and_own_settings_run_together(self):
        import json
        got = self.runs(E2E_LT_RUNS=json.dumps([{"id": "a", "profile": "1080p-20M"},
                                                {"id": "a", "label": "burn", "params": {"subtitles": "burn", "x": 1}}]))
        self.assertEqual([(r["id"], r["label"]) for r in got], [("a", "1080p-20M"), ("a", "burn")])
        self.assertEqual(got[0]["params"]["maxVideoBitrate"], "20000")
        self.assertEqual(got[1]["params"], {"subtitles": "burn", "x": "1"})

    def test_wrong_settings_are_a_reason_not_a_crash(self):
        import json
        for raw in ("[", "{}", "[]", json.dumps([{"profile": "8k"}]), json.dumps([{"params": {}}]),
                    json.dumps([{"label": "a b", "params": {}}]), json.dumps([{"profile": "720p-4M"}, {"profile": "720p-4M"}])):
            self.assertIsInstance(self.runs(E2E_LT_RUNS=raw), str, raw)


class Pure(unittest.TestCase):
    def test_first_segment_of_a_whole_file_playlist(self):
        import plex_e2e as e
        segs = [(1.0, "s%d" % k) for k in range(6600)]
        self.assertEqual(e.first_segment(segs, 6600.0, 1278.0), (1278, 1278.0))

    def test_first_segment_of_a_playlist_from_the_offset(self):
        import plex_e2e as e
        segs = [(2.0, "s%d" % k) for k in range(2661)]
        self.assertEqual(e.first_segment(segs, 6600.0, 1278.0), (0, 0.0))

    def test_waits_over(self):
        import plex_e2e as e
        m = {'tierfs_wait_seconds_bucket{le="10"}': 4.0, 'tierfs_wait_seconds_bucket{le="30"}': 5.0,
             'tierfs_wait_seconds_bucket{le="60"}': 5.0, 'tierfs_wait_seconds_bucket{le="+Inf"}': 6.0}
        self.assertEqual(e.waits_over(m, 30), (1.0, 30.0))
        self.assertEqual(e.waits_over(m, 5), (2.0, 10.0))
        self.assertEqual(e.waits_over({}, 30), (None, None))

    def test_a_seam_may_give_only_the_decode_errors_the_original_gives_too(self):
        import tempfile
        from unittest import mock
        import plex_e2e as e
        out = {"ours": ["[null @ 0x1] dts 2 >= 2", "[null @ 0x2] dts 2 >= 2", "[aac @ 0x3] bad frame"],
               "orig": ["[null @ 0x9] dts 2 >= 2", "[null @ 0x8] dts 2 >= 2"]}

        def run(a, **k):
            return mock.Mock(returncode=0, stderr="\n".join(out[os.path.basename(a[a.index("-i") + 1])]))

        with tempfile.TemporaryDirectory() as d, mock.patch.object(e.subprocess, "run", run):
            ours, orig = os.path.join(d, "ours"), os.path.join(d, "orig")
            open(orig, "w").close()
            self.assertEqual(e._decode_errors(ours, 0, 10)[0], 3)
            self.assertEqual(e._decode_errors(ours, 0, 10, orig), (1, "[aac] bad frame"))
            self.assertEqual(e._decode_errors(ours, 0, 10, os.path.join(d, "gone"))[0], 3)
            out["ours"] = ["libva info: VA-API version 1.22.0", "libva info: Found init function __vaDriverInit_1_22", "[aac @ 0x3] bad frame"]
            self.assertEqual(e._decode_errors(ours, 0, 10), (1, "[aac] bad frame"))

    def test_the_seam_decode_runs_on_vaapi_and_a_failure_keeps_its_reason(self):
        # "-hwaccel qsv" decodes in software with ffmpeg's own decoders: live 3227 ran on the CPU until ulimit -t killed it
        from unittest import mock
        import plex_e2e as e
        seen = []

        def run(a, **k):
            seen.append(a)
            return mock.Mock(returncode=1, stderr="libva info: VA-API version 1.22.0\nImpossible to convert between the formats")

        with mock.patch.object(e.subprocess, "run", run):
            n, why = e._decode_errors("/x/a.avi", 0, 10)
        a = seen[0]
        self.assertEqual(a[a.index("-hwaccel") + 1], "vaapi")
        self.assertTrue(any(x.startswith("scale_vaapi=w=128:h=128") for x in a))  # the scale may carry a download chain
        self.assertNotIn("qsv", " ".join(a))
        self.assertIsNone(n)
        self.assertTrue(why.startswith("OSError: GPU decode rc=1: Impossible to convert"), why)


class LtSourceBytes(unittest.TestCase):
    def test_a_stretch_served_differently_from_the_rebuilt_file_is_named(self):
        import tempfile
        import plex_e2e as e
        mib = e.MIB
        good, old = b"g" * mib, b"o" * mib
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "f.mkv")
            with open(p, "wb") as f:
                f.write(good + good)
            row = {"state": "whole", "lib_path": p}
            h = lambda b: __import__("hashlib").sha256(b).hexdigest()  # noqa: E731
            self.assertEqual(e.torn_blocks(row, {0: [h(good)], mib: [h(good), h(good)]}, 2 * mib), [])
            # a read of the second block served the bytes of the dead stretch, not the rebuilt ones
            self.assertEqual(e.torn_blocks(row, {0: [h(good)], mib: [h(good), h(old)]}, 2 * mib), [mib])
            self.assertIsNone(e.torn_blocks({"state": "offloaded", "lib_path": p}, {0: [h(good)]}, 2 * mib))

    def test_the_sampler_reads_every_block_through_the_server_once_the_rebuild_started(self):
        import hashlib
        from unittest import mock
        import plex_e2e as e
        mib = e.MIB
        data = b"a" * (2 * mib + 10)
        calls, go = [], threading.Event()

        def fake_read(plex, key, start, length, out, client):  # the server answers a range of the part
            calls.append((key, start, length))
            b = data[start:start + length]
            out.update(status=206, n=len(b), sha=hashlib.sha256(b).hexdigest())

        halt, blocks, errs = threading.Event(), {}, []
        with mock.patch.object(e, "_range_read", fake_read):
            t = threading.Thread(target=e.sample_stretch, args=(None, "/library/parts/1/2/file.mkv", 0, len(data), halt,
                                                                blocks, errs, go.is_set, mib, 0.01))
            t.start()
            halt.wait(0.05)
            self.assertEqual(calls, [])  # nothing is read before the rebuild started
            go.set()
            for _ in range(500):
                if len(blocks) == 3:
                    break
                halt.wait(0.01)
            halt.set()
            t.join(10)
        self.assertEqual(sorted(blocks), [0, mib, 2 * mib])
        self.assertEqual(blocks[2 * mib][0], hashlib.sha256(b"a" * 10).hexdigest())
        self.assertTrue(all(k == "/library/parts/1/2/file.mkv" for k, _, _ in calls))
        self.assertEqual(errs, [])

    def test_a_sampler_read_the_server_did_not_answer_with_the_range_is_an_error_not_a_block(self):
        from unittest import mock
        import plex_e2e as e
        mib = e.MIB

        def whole_file(plex, key, start, length, out, client):  # range ignored: 200 from byte 0
            out.update(status=200, n=length, sha="x")

        halt, blocks, errs = threading.Event(), {}, []
        with mock.patch.object(e, "_range_read", whole_file):
            t = threading.Thread(target=e.sample_stretch, args=(None, "k", 0, mib, halt, blocks, errs, lambda: True,
                                                                mib, 0.01))
            t.start()
            for _ in range(500):
                if errs:
                    break
                halt.wait(0.01)
            halt.set()
            t.join(10)
        self.assertEqual(blocks, {})
        self.assertIn("200", errs[0])

    def test_picture_like_uses_the_cpu_only_when_the_gpu_cannot_decode_the_original(self):
        import subprocess
        from unittest import mock
        import plex_e2e as e

        def run(bad):  # bad: the files the GPU cannot decode
            calls = []

            def ff(cmd, **kw):
                calls.append(cmd)
                fails = "vaapi" in cmd and any(b in cmd for b in bad)
                return subprocess.CompletedProcess(cmd, 251 if fails else 0, "" if fails else "n:1 Y:0.98 U:1\n" * 120, "x" if fails else "")
            with mock.patch.object(e.subprocess, "run", ff), mock.patch.object(e, "_qsv_dev", lambda: "/dev/x"):
                try:
                    return round(e._picture_like("/new", "/orig", 1304)[0], 2), len(calls)
                except OSError:
                    return "refused", len(calls)
        self.assertEqual(run([]), (0.98, 1))
        self.assertEqual(run(["/new"]), ("refused", 2))
        self.assertEqual(run(["/orig"]), (0.98, 3))

    def test_a_refilled_stretch_is_compared_with_the_original(self):
        import random
        from unittest import mock
        import plex_e2e as e
        rnd = random.Random(1)
        orig = array.array("h", (rnd.randint(-9000, 9000) for _ in range(40000)))
        late = array.array("h", [0] * 80) + orig[:-80]  # 80 samples at 8 kHz = 10 ms late
        like, ms, db = e._sound_like(late, orig, n=120)
        self.assertGreater(like, 0.99)
        self.assertEqual(ms, 10.0)
        self.assertLess(abs(db), 0.1)
        self.assertIsNone(e._sound_like(array.array("h", [0] * 40000), orig, n=120))
        self.assertIsNone(e._sound_like(orig[:100], orig, n=120))

        def run(pic, snd):
            said = []
            with tempfile.NamedTemporaryFile() as f, mock.patch.object(e, "_picture_like", pic), mock.patch.object(e, "_pcm", lambda p, t: None), \
                    mock.patch.object(e, "_sound_like", lambda a, b: snd), mock.patch.object(e, "say", lambda k, scn, x: said.append(k)):
                e._likeness("L", "/x", 100, 200, f.name)
                e._likeness("L", "/x", 100, 200, "/gone")  # no original: says nothing
            return said

        def broken(*a):
            raise OSError("rc=1")
        good = lambda *a: (0.95, 0.94)
        self.assertEqual(run(good, (0.97, 2.0, 0.1)), ["PASS"] * 6)
        self.assertEqual(run(good, None), ["PASS"] * 6)            # a quiet scene is no fault
        self.assertEqual(run(good, (0.97, 45.0, 0.1)), ["FAIL"] * 6)
        self.assertEqual(run(lambda *a: (0.65, 0.6), (0.97, 2.0, 0.1)), ["FAIL"] * 6)
        self.assertEqual(run(broken, None), ["FAIL"] * 6)          # not compared is never a pass


def _el(eid, payload=b""):
    return eid + b"\x01" + len(payload).to_bytes(7, "big") + payload


def _mkv(points, scale=1_000_000):
    """A minimal Matroska file: header, SeekHead to the Cues, Info with the timecode scale, a dummy cluster, the Cues."""
    uint = lambda n: n.to_bytes(4, "big")  # noqa: E731
    info = _el(b"\x15\x49\xa9\x66", _el(b"\x2a\xd7\xb1", uint(scale)))
    clusters = _el(b"\x1f\x43\xb6\x75", b"c" * 50)
    seek = lambda at: _el(b"\x11\x4d\x9b\x74", _el(b"\x4d\xbb", _el(b"\x53\xab", b"\x1c\x53\xbb\x6b") + _el(b"\x53\xac", uint(at))))  # noqa: E731
    at = len(seek(0)) + len(info) + len(clusters)
    cues = _el(b"\x1c\x53\xbb\x6b", b"".join(
        _el(b"\xbb", _el(b"\xb3", uint(t)) + _el(b"\xb7", _el(b"\xf7", b"\x01") + _el(b"\xf1", uint(pos)))) for t, pos in points))
    seg = seek(at) + info + clusters + cues
    return _el(b"\x1a\x45\xdf\xa3") + b"\x18\x53\x80\x67\x01" + len(seg).to_bytes(7, "big") + seg, len(_el(b"\x1a\x45\xdf\xa3")) + 12


class Clock:
    def __init__(self):
        self.t = 1000.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


class DirectViewer(unittest.TestCase):
    MIBS = 1 << 20
    CUES = [(float(i * 4), i * 4 * (1 << 20)) for i in range(100)]  # 1 MiB per second of play, a cue every 4 s

    def run_viewer(self, read, end_s=60.0, start_s=20.0):
        import plex_e2e as e
        c, v = Clock(), e._Viewer()
        end = self.CUES[-1][1]
        pos, got = e._direct_play(v, self.CUES, int(start_s * self.MIBS), end, end_s, lambda a, n: read(c, a, n), c.now, c.sleep, 300)
        return c, v, pos, got

    def test_the_cues_of_the_file_give_the_seconds_of_its_bytes(self):
        import plex_e2e as e
        data, seg = _mkv([(0, 0), (4000, 900), (8000, 5000)])
        self.assertEqual(e._mkv_cues(lambda a, n: data[a:a + n]), [(0.0, seg), (4.0, seg + 900), (8.0, seg + 5000)])
        with self.assertRaises((ValueError, IndexError, KeyError, StopIteration)):
            e._mkv_cues(lambda a, n: b"\0" * n)  # no index: no mapping, and the harness fails instead of guessing

    def test_it_reads_the_bytes_of_the_start_on_at_1x_with_a_small_read_ahead(self):
        calls = []

        def read(c, a, n):
            calls.append((c.now() - 1000, a, n))
            return n, "x"
        c, v, pos, got = self.run_viewer(read)
        self.assertEqual(got[0][0], 20 * self.MIBS)  # the byte of second 20, not of the start of the file
        self.assertTrue(all(g[0] + g[1] == h[0] for g, h in zip(got, got[1:])))  # one run of bytes, no gaps
        for at, a, _ in calls:  # byte a is second a/MiB (1 MiB per second): never read more than 10 s + a piece ahead of the play
            self.assertLessEqual(a / self.MIBS - 20, (at + 10 if at > 0 else 0) + 10 + 2 + 1e-6)
        self.assertGreaterEqual(c.now() - 1000, 60 - 20 - 10 - 2 - 10)  # 1x: 40 s of play cannot be read in a flash
        self.assertEqual(v.stalls, [])
        self.assertLessEqual(pos, 72 * self.MIBS)  # end 60 s + 10 s ahead + one piece

    def test_a_source_that_hangs_inside_the_lost_stretch_is_a_stall_and_the_play_does_not_get_through(self):
        def late(c, a, n):  # the stretch from second 40: the first read of it comes 30 s late
            if a >= 40 * self.MIBS and not getattr(late, "done", 0):
                late.done = 1
                c.sleep(30)
            return n, "x"
        _, v, _, _ = self.run_viewer(late)
        self.assertTrue(v.stalls and max(w for _, w in v.stalls) > 5)  # the harness's limit is 5 s

        def dead(c, a, n):
            return (n, "x") if a < 40 * self.MIBS else (0, "")
        _, v, pos, got = self.run_viewer(dead)
        self.assertEqual(pos, 40 * self.MIBS)  # gave up at the stretch: playback never passes it, the check on "reached" fails
        self.assertLess(20 + v.played, 40 + 1)

    def test_bytes_that_are_not_those_of_the_file_are_named(self):
        import hashlib
        import tempfile
        import plex_e2e as e
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "f.mkv")
            with open(f, "wb") as fh:
                fh.write(b"a" * 100 + b"b" * 100)
            row = {"state": "whole", "lib_path": f}
            h = lambda b: hashlib.sha256(b).hexdigest()  # noqa: E731
            self.assertEqual(e._unlike_reads(row, [(0, 100, h(b"a" * 100)), (100, 100, h(b"b" * 100))]), [])
            self.assertEqual(e._unlike_reads(row, [(0, 100, h(b"a" * 100)), (100, 100, h(b"z" * 100))]), [100])  # the dead stretch's bytes
            self.assertEqual(e._unlike_reads({"state": "offloaded", "lib_path": f}, [(0, 100, h(b"a" * 100))]), [0])  # not whole: not proven


class LDirect(unittest.TestCase):
    def run_l(self, direct, cues_fail=False):
        from unittest import mock
        import plex_e2e as e
        calls = []

        class FakePlex:
            base = "http://x"
            token = "t"

            def raw(self, path, params=None, hdr=None, timeout=0):
                calls.append((path, dict(params or {})))
                return 404, b""

            def mc(self, path):
                return {}
        md = {"duration": 3_600_000, "Media": [{"Part": [{"key": "/library/parts/1/2/f.mkv", "size": 1000}]}]}
        row = {"id": "r", "state": "offloaded", "rating_key": "5", "size": 1000, "head_len": 100}
        env = {"E2E_L_ID": "r", "E2E_L_DIRECT": str(direct), "E2E_L_FROM_S": "100", "E2E_L_TO_S": "200"}
        with mock.patch.dict(os.environ, env), mock.patch.object(e, "Plex", FakePlex), mock.patch.object(e, "row_of", lambda i: row), \
                mock.patch.object(e, "_meta", lambda p, rk: md), mock.patch.object(e, "_dead_span", lambda i: (10, 20)), \
                mock.patch.object(e, "events_size", lambda: 0), mock.patch.object(e, "_mkv_cues", mock.Mock(side_effect=ValueError)), \
                mock.patch.object(e, "_range_read", lambda *a: None):
            e.RESULTS.clear()
            e.sc_l()
        return calls, list(e.RESULTS)

    def test_mode_1_asks_for_the_stream_copy_transcode_as_before(self):
        calls, _ = self.run_l(1)
        path, params = calls[0]
        self.assertTrue(path.endswith("/transcode/universal/decision"))
        self.assertEqual((params["directPlay"], params["directStream"], params["directStreamAudio"], params["protocol"], "maxVideoBitrate" in params),
                         (0, 1, 1, "hls", False))
        self.assertTrue(calls[1][0].endswith("start.m3u8"))

    def test_mode_2_sends_no_transcode_request_and_fails_without_an_index(self):
        calls, results = self.run_l(2)
        self.assertFalse([c for c in calls if "transcode" in c[0] and not c[0].endswith("/stop")])
        self.assertIn(("FAIL", "L"), results)


class LDirectChecks(unittest.TestCase):
    """sc_l in mode 2 with the play itself scripted (`script(e, v, read, plex)`) and the server faked: what the harness checks and sends."""
    class Stop(Exception):
        pass

    def run_l(self, script, answers, sessions=True, timeline_answer=b"", cues=None, start="0", slow=0):
        import time
        from unittest import mock
        import plex_e2e as e
        calls, lines, reads = [], [], []
        real_sleep = time.sleep

        class FakePlex:
            base, token = "http://x", "t"
            hdr = None

            def raw(self, path, params=None, hdr=None, timeout=0):
                calls.append((path, dict(params or {}), dict(hdr or {})))
                self.hdr = hdr or self.hdr
                return 200, (timeline_answer if path == "/:/timeline" else b"")

            def mc(self, path):
                cid = (self.hdr or {}).get("X-Plex-Client-Identifier")
                real_sleep(slow)
                on = sessions.pop(0) if isinstance(sessions, list) else sessions
                return {"Metadata": [{"Player": {"machineIdentifier": cid}}]} if on and cid else {}
        plex = FakePlex()
        md = {"duration": 3_600_000, "Media": [{"Part": [{"key": "/library/parts/1/2/f.mkv", "size": 1000}]}]}
        row = {"id": "r", "state": "offloaded", "rating_key": "5", "size": 1000, "head_len": 100}
        answers = list(answers)

        def fake_range(pl, key, start, length, out, client, *rest):
            reads.append((start, length, client, rest))
            out.update(answers.pop(0)(length) if answers else dict(status=206, n=length, sha="s"))

        def fake_play(v, cues, a, b, end_s, read, **kw):
            while not plex.hdr:
                real_sleep(0.01)
            return script(v, read)

        def stop(*a):
            raise self.Stop

        env = {"E2E_L_ID": "r", "E2E_L_DIRECT": "2", "E2E_L_FROM_S": "100", "E2E_L_TO_S": "200", "E2E_L_START_S": start}
        with mock.patch.dict(os.environ, env), mock.patch.object(e, "Plex", lambda: plex), mock.patch.object(e, "row_of", lambda i: row), \
                mock.patch.object(e, "_meta", lambda p, rk: md), mock.patch.object(e, "_dead_span", lambda i: (10, 20)), \
                mock.patch.object(e, "events_size", lambda: 0), mock.patch.object(e, "tierfs_metrics", lambda: {}), \
                mock.patch.object(e, "_mkv_cues", lambda r: cues or [(0.0, 0), (3600.0, 1000)]), mock.patch.object(e, "_range_read", fake_range), \
                mock.patch.object(e, "_direct_play", fake_play), mock.patch.object(e, "waits_over", stop), mock.patch.object(e, "emit", lines.append), \
                mock.patch.object(e.time, "sleep", lambda s: real_sleep(min(s, 0.02))):
            with self.assertRaises(self.Stop):
                e.sc_l()
        return calls, lines, reads

    @staticmethod
    def good(v, read):  # a play that went well: first picture at once, a read over the lost bytes
        import time
        n, _ = read(0, 100)
        v.got(time.time(), 30)
        return 0, [(0, 100, "s")]

    def failed(self, lines, what):
        return [ln for ln in lines if ln.startswith("FAIL L") and what in ln]

    def test_a_good_play_fails_nothing(self):
        _, lines, _ = self.run_l(self.good, [])
        for what in ("answered every read", "first picture", "covered the lost", "listed the viewer", "did not end"):
            self.assertFalse(self.failed(lines, what), what)

    def test_a_read_that_was_refused_once_is_a_fail_though_the_second_try_worked(self):
        def script(v, read):
            self.good(v, read)
            read(0, 100)
            return 0, [(0, 100, "s")]
        _, lines, _ = self.run_l(script, [lambda n: dict(status=404, n=0, sha="")])
        self.assertTrue(self.failed(lines, "answered every read"))

    def test_a_cut_body_is_a_fail(self):
        _, lines, _ = self.run_l(self.good, [lambda n: dict(status=206, n=n - 1, sha="x")])
        self.assertTrue(self.failed(lines, "answered every read"))

    def test_reads_that_die_at_the_end_are_a_stall(self):
        import time

        def script(v, read):
            v.got(time.time() - 60, 12)  # 12 s of media came a minute ago: the buffer ran out 48 s ago
            return 0, [(0, 100, "s")]
        _, lines, _ = self.run_l(script, [])
        self.assertTrue(self.failed(lines, "no wait longer than"))

    def test_a_late_first_picture_is_a_fail(self):
        import time

        def script(v, read):
            read(0, 100)
            v.got(time.time() + 100, 30)
            return 0, [(0, 100, "s")]
        _, lines, _ = self.run_l(script, [])
        self.assertTrue(self.failed(lines, "first picture"))

    def test_no_session_listed_is_a_fail(self):
        _, lines, _ = self.run_l(self.good, [], sessions=False)
        self.assertTrue(self.failed(lines, "listed the viewer"))

    def test_no_read_over_the_lost_bytes_is_a_fail(self):
        import time

        def script(v, read):
            v.got(time.time(), 30)
            return 0, [(500, 100, "s")]
        _, lines, _ = self.run_l(script, [])
        self.assertTrue(self.failed(lines, "covered the lost"))

    def test_a_session_plex_ended_is_a_fail(self):
        _, lines, _ = self.run_l(self.good, [], timeline_answer=b'<Response terminationCode="2006" terminationText="ended"/>')
        self.assertTrue(self.failed(lines, "did not end"))

    def test_the_stopped_report_comes_before_the_resume_point_reset_and_no_transcode_stop_is_sent(self):
        calls, _, _ = self.run_l(self.good, [])
        paths = [c[0] for c in calls]
        stopped = [i for i, c in enumerate(calls) if c[0] == "/:/timeline" and c[1].get("state") == "stopped"]
        self.assertEqual(len(stopped), 1)
        self.assertEqual(calls[stopped[0]][1]["duration"], 3_600_000)
        self.assertIn("time", calls[stopped[0]][1])
        reset = [i for i, p in enumerate(paths) if p in ("/:/progress", "/:/unscrobble")]
        self.assertTrue(reset and stopped[0] < reset[0])
        self.assertTrue(all(i < stopped[0] for i, c in enumerate(calls) if c[0] == "/:/timeline" and c[1].get("state") != "stopped"))
        self.assertFalse([p for p in paths if p.endswith("/stop")])

    def test_the_reads_and_the_reports_come_from_one_player_and_one_session(self):
        calls, _, reads = self.run_l(self.good, [])
        hdr = next(c[2] for c in calls if c[0] == "/:/timeline")
        self.assertEqual(reads[0][2], hdr["X-Plex-Client-Identifier"])
        self.assertEqual(reads[0][3], (hdr["X-Plex-Session-Identifier"],))

    def test_a_session_gone_at_the_last_look_is_a_fail(self):
        _, lines, _ = self.run_l(self.good, [], sessions=[True, False])
        self.assertTrue(self.failed(lines, "listed the viewer"))
        _, lines, _ = self.run_l(self.good, [], sessions=[False, True])  # found at the last look: enough
        self.assertFalse(self.failed(lines, "listed the viewer"))

    def test_a_start_inside_the_lost_stretch_may_wait_for_its_first_picture_but_must_get_one(self):
        import time
        cues = [(0.0, 0), (5.0, 15), (3600.0, 1000)]  # a start at 6 s is byte 15: inside the lost bytes 10 to 20

        def late(v, read):
            read(15, 5)
            v.got(time.time() + 100, 30)
            return 0, [(15, 5, "s")]
        _, lines, _ = self.run_l(late, [], cues=cues, start="6")
        self.assertFalse(self.failed(lines, "first picture"))

        def never(v, read):
            read(15, 5)
            return 0, [(15, 5, "s")]
        _, lines, _ = self.run_l(never, [], cues=cues, start="6")
        self.assertTrue(self.failed(lines, "first picture"))

    def test_a_slow_session_list_at_the_end_is_no_stall(self):
        import time

        def script(v, read):
            read(0, 100)
            v.got(time.time() - 11.8, 12)  # 0.2 s of media left when the play ends
            return 0, [(0, 100, "s")]
        _, lines, _ = self.run_l(script, [], slow=0.6)
        self.assertTrue([ln for ln in lines if "stalls (play second, seconds): none" in ln], lines)


if __name__ == "__main__":
    unittest.main()
