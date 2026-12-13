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
