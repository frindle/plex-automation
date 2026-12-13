"""Unit test of the harness's Plex client and session parsing against a fake server (sandbox or CI only)."""
import http.server
import json
import os
import sys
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


if __name__ == "__main__":
    unittest.main()
