"""What happens after the link: Plex keeps the item and its watch state (read back from a fake
Plex over HTTP), and the arr's own file record is checked until it is the new file."""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_substitute as TS  # noqa: E402
from test_substitute_swap import OLD, coherent  # noqa: E402

TOKEN = "tok-for-the-fake"


class FakePlex:
    """A Plex over HTTP: one library listing, per item a viewCount and viewOffset, scrobble and
    progress calls that change them, every request's token header recorded. `listing` maps a
    file path to the ratingKey Plex shows for it."""

    def __init__(self, listing, states):
        self.listing, self.states = dict(listing), {k: dict(v) for k, v in states.items()}
        self.calls, self.tokens, self.listings = [], [], 0
        self.obey = True
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                u = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                fake.tokens.append(self.headers.get("X-Plex-Token"))
                body = {}
                if u.path == "/library/sections":
                    body = {"Directory": [{"key": "1", "type": "movie", "title": "Movies"}]}
                elif u.path == "/library/sections/1/all":
                    fake.listings += 1
                    body = {"totalSize": len(fake.listing), "Metadata": [
                        {"ratingKey": rk, "type": "movie",
                         "Media": [{"Part": [{"file": f}]}]} for f, rk in fake.listing.items()]}
                elif u.path.startswith("/library/metadata/"):
                    rk = u.path.rsplit("/", 1)[-1]
                    s = fake.states.get(rk)
                    body = {"Metadata": [{"ratingKey": rk, **s}]} if s is not None else {}
                elif u.path in ("/:/scrobble", "/:/progress"):
                    fake.calls.append((u.path, q))
                    s = fake.states.setdefault(q["key"], {})
                    if fake.obey and u.path == "/:/scrobble":
                        s["viewCount"] = s.get("viewCount", 0) + 1
                    if fake.obey and u.path == "/:/progress":
                        s["viewOffset"] = int(q["time"])
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"MediaContainer": body}).encode())

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def plex_env(monkeypatch):
    made = []

    def make(listing, states):
        f = FakePlex(listing, states)
        made.append(f)
        monkeypatch.setenv("PLEX_URL", f.url)
        monkeypatch.setenv("PLEX_TOKEN", TOKEN)
        return f
    yield make
    for f in made:
        f.close()


def swapped(tmp_path, monkeypatch, fake_listing_key, states):
    from offload import plex_watch
    w = TS.world(tmp_path, monkeypatch)
    w.st.upsert(w.db, {"id": OLD, "rating_key": "100"})
    w.row = w.st.get(w.db, OLD)
    return w, plex_watch


def run_swap(w, plex_watch, fake):
    w.deps.plex = plex_watch.WatchState
    fake.listing[w.lib] = "100"  # before the swap Plex shows the item under its key
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok


def test_the_same_key_is_read_back_and_nothing_is_written(tmp_path, monkeypatch, plex_env):
    w, pw = swapped(tmp_path, monkeypatch, "100", None)
    fake = plex_env({}, {"100": {"viewCount": 3, "viewOffset": 61000}})
    run_swap(w, pw, fake)
    assert w.sub.settle_plex(w.db, w.deps) == 1
    assert fake.calls == []  # no scrobble, no progress: the item is the same
    assert set(fake.tokens) == {TOKEN}  # the token goes in the header, every call
    ev = [e for e in w.st.events(w.db, TS.new_row(w)["id"]) if e["kind"] == "substitute_plex_kept"]
    assert ev and ev[0]["detail"]["read_back"] is True
    assert TS.new_row(w)["rating_key"] == "100"


def test_a_key_plex_changes_gets_the_state_and_it_is_read_back(tmp_path, monkeypatch, plex_env):
    w, pw = swapped(tmp_path, monkeypatch, "100", None)
    fake = plex_env({}, {"100": {"viewCount": 3, "viewOffset": 61000}, "777": {"viewCount": 0}})
    run_swap(w, pw, fake)
    fake.listing[w.lib] = "777"  # Plex made a new item
    assert w.sub.settle_plex(w.db, w.deps) == 0  # applied; not settled until it reads back
    assert [c[0] for c in fake.calls] == ["/:/scrobble", "/:/progress"]
    assert all(c[1]["key"] == "777" and c[1]["identifier"] == "com.plexapp.plugins.library"
               for c in fake.calls)
    assert fake.calls[1][1]["time"] == "61000"
    assert set(fake.tokens) == {TOKEN}
    assert w.sub.settle_plex(w.db, w.deps) == 1
    assert len(fake.calls) == 2  # the read-back found it right: nothing more is sent
    nid = TS.new_row(w)["id"]
    assert TS.new_row(w)["rating_key"] == "777"
    ev = [e for e in w.st.events(w.db, nid) if e["kind"] == "substitute_plex_migrated"]
    assert ev and ev[0]["detail"]["scope"] == "server owner only"


def test_state_plex_does_not_take_is_reported_not_claimed(tmp_path, monkeypatch, plex_env):
    w, pw = swapped(tmp_path, monkeypatch, "100", None)
    fake = plex_env({}, {"100": {"viewCount": 3, "viewOffset": 61000}, "777": {"viewCount": 0}})
    run_swap(w, pw, fake)
    fake.listing[w.lib] = "777"
    fake.obey = False  # the server accepts the calls and changes nothing
    assert w.sub.settle_plex(w.db, w.deps) == 0
    assert w.sub.settle_plex(w.db, w.deps) == 0
    w.t[0] += w.sub.PLEX_GIVE_UP_S + 1
    assert w.sub.settle_plex(w.db, w.deps) == 1
    nid = TS.new_row(w)["id"]
    assert [e for e in w.st.events(w.db, nid) if e["kind"] == "substitute_plex_unsettled"]
    assert not [e for e in w.st.events(w.db, nid) if e["kind"] == "substitute_plex_migrated"]
    assert TS.new_row(w)["rating_key"] == "100"  # never claims a key it could not carry over


def test_one_library_listing_serves_every_record_of_a_pass(tmp_path, monkeypatch, plex_env):
    w, pw = swapped(tmp_path, monkeypatch, "100", None)
    fake = plex_env({}, {"100": {"viewCount": 1, "viewOffset": 0}, "200": {"viewCount": 1}})
    run_swap(w, pw, fake)
    w.sub._put(w.db, w.sub.PLEX_KEY, "other", {"path": "/x/y.mkv", "rk": "200", "ts": w.t[0],
                                               "state": {"viewCount": 1}})
    before = fake.listings
    w.sub.settle_plex(w.db, w.deps)
    assert fake.listings - before == 1


def test_a_pick_that_would_change_the_name_of_an_item_plex_knows_is_refused(
        tmp_path, monkeypatch, plex_env):
    w, pw = swapped(tmp_path, monkeypatch, "100", None)
    monkeypatch.setattr(w.sub.ops, "_restore_name", lambda remote, lib, keep: "Movie.mp4")
    w.reader.files["/new/Movie.mp4"] = TS.DATA
    w.importer.remote = "/new/Movie.mp4"
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok
    coherent(w, "old")
    # the same row with no ratingKey (Plex does not know it) may change its name
    (tmp_path / "b").mkdir()
    w2 = TS.world(tmp_path / "b", monkeypatch)
    monkeypatch.setattr(w2.sub.ops, "_restore_name", lambda remote, lib, keep: "Movie.mp4")
    w2.reader.files["/new/Movie.mp4"] = TS.DATA
    w2.importer.remote = "/new/Movie.mp4"
    assert w2.sub.substitute_release(w2.db, w2.row, w2.deps).ok


# ---- the arr's own file record

class ArrFake:
    def __init__(self, files, items=None):
        self.files, self.posts = files, []
        self.items = items if items is not None else [{"id": 5, "path": "/data/movies/Movie"}]

    def get(self, path, **params):
        if path == "/api/v3/movie":
            return self.items
        assert path == "/api/v3/moviefile" and params == {"movieId": 5}
        return self.files

    def post(self, path, body):
        self.posts.append(body)
        return {}


def arr_sync(fake):
    from offload import notify
    return notify.ArrSync([fake], [], [])


ROW = {"id": "m1", "kind": "movie"}
SHARE = "/data/movies/Movie/Movie.mkv"


def test_arr_check_is_synced_only_for_the_new_path_and_size():
    f = ArrFake([{"path": SHARE, "size": 111}])
    assert arr_sync(f).check(ROW, SHARE, 111) == "synced"
    assert arr_sync(f).check(ROW, SHARE, 222) == "pending"  # still the old file's record
    assert arr_sync(ArrFake([])).check(ROW, SHARE, 111) == "pending"
    assert arr_sync(ArrFake([{"path": "/data/movies/Movie/Other.mkv", "size": 111}])).check(
        ROW, SHARE, 111) == "pending"
    assert arr_sync(ArrFake([], items=[])).check(ROW, SHARE, 111) == "no_arr"


def test_arr_check_says_unknown_when_the_arr_cannot_be_asked():
    from offload import register

    class Down(ArrFake):
        def get(self, path, **p):
            raise register.ArrError("down")
    assert arr_sync(Down([])).check(ROW, SHARE, 1) == "unknown"


class Arr:
    """Deps.arr: answers from a script, one per call."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), 0

    def check(self, row, share, size):
        self.asked += 1
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def test_the_arr_is_asked_and_the_rescan_sent_again_until_its_record_matches(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    sent = []
    w.deps.notify = lambda row, share: sent.append(share)
    w.deps.arr = Arr("pending", "pending", "pending", "synced")
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    assert len(sent) == 1 and w.sub.arr_all(w.db)
    assert w.sub.original_held(w.db, OLD) is True
    assert w.sub.settle_arr(w.db, w.deps) == 0 and len(sent) == 1  # pending: not again at once
    w.t[0] += w.sub.ARR_RESCAN_EVERY_S + 1
    assert w.sub.settle_arr(w.db, w.deps) == 0 and len(sent) == 2  # the rescan again, hourly
    w.t[0] += w.sub.ARR_RESCAN_EVERY_S + 1
    assert w.sub.settle_arr(w.db, w.deps) == 0 and len(sent) == 3
    assert w.sub.settle_arr(w.db, w.deps) == 1  # synced
    assert w.sub.arr_all(w.db) == {}
    assert [e for e in w.st.events(w.db, nid) if e["kind"] == "substitute_arr_synced"]
    w.bg[0]()
    assert w.sub.original_held(w.db, OLD) is False


def test_an_arr_that_never_matches_is_reported_after_a_day(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    w.deps.arr = Arr("pending")
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    assert w.sub.settle_arr(w.db, w.deps) == 0
    w.t[0] += w.sub.ARR_GIVE_UP_S + 1
    assert w.sub.settle_arr(w.db, w.deps) == 1
    assert [e for e in w.st.events(w.db, nid) if e["kind"] == "substitute_arr_unsettled"]


def test_an_arr_that_is_down_is_asked_again_later(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)

    class Down:
        def check(self, *a):
            raise OSError("down")
    w.deps.arr = Down()
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    assert w.sub.settle_arr(w.db, w.deps) == 0
    assert w.sub.arr_all(w.db)  # the record stays
