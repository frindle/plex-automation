"""Every Plex account counts: Continue Watching, On Deck and in-progress of all users, a new
import that survives an arr upgrade, a promote that starts at the playing episode, and items
that share one file."""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from fakes_intake import FakeArr, FakeState  # noqa: E402
from offload import hotset, plex_watch  # noqa: E402
from offload import register as rg  # noqa: E402
from offload.hotset import DAY  # noqa: E402
from test_runner import NIGHT, World  # noqa: E402

OWNER, ALICE, BOB = "tok-owner", "tok-alice", "tok-bob"
# per token: what the server answers for that account
DECK = {OWNER: [{"ratingKey": 1}], ALICE: [{"ratingKey": 2}], BOB: [{"ratingKey": 3}]}
PROG = {OWNER: [], ALICE: [{"ratingKey": 20, "viewOffset": 9000, "lastViewedAt": 700}],
        BOB: [{"ratingKey": 20, "viewOffset": 4000, "lastViewedAt": 800},
              {"ratingKey": 21, "viewOffset": 1000, "lastViewedAt": 500}]}
SEEN = []
NOACCESS = {BOB: {"2"}}  # sections a token may not read (the server answers 401)
SHARED_CALLS = []


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        tok = self.headers.get("X-Plex-Token")
        SEEN.append((u.path, tok))
        p = u.path
        if p == "/accounts":
            body = {"MediaContainer": {"Account": [{"id": 0}, {"id": 1}, {"id": 2}, {"id": 3}]}}
        elif p == "/":
            body = {"MediaContainer": {"machineIdentifier": "mid"}}
        elif p == "/library/sections":
            dirs = [{"key": "1", "type": "movie", "title": "M"},
                    {"key": "2", "type": "movie", "title": "Adult"}]
            body = {"MediaContainer": {"Directory": [
                d for d in dirs if d["key"] not in NOACCESS.get(tok, set())]}}
        elif p == "/library/sections/2/all":
            if "2" in NOACCESS.get(tok, set()):
                self.send_response(401)
                self.end_headers()
                return
            body = {"MediaContainer": {"totalSize": 0, "Metadata": []}}
        elif p == "/library/sections/1/all":
            rows = PROG.get(tok, []) if qs.get("inProgress") else []
            body = {"MediaContainer": {"totalSize": len(rows), "Metadata": rows}}
        elif p == "/library/onDeck":
            rows = DECK.get(tok, [])
            body = {"MediaContainer": {"totalSize": len(rows), "Metadata": rows}}
        elif p == "/api/servers/mid/shared_servers":
            SHARED_CALLS.append(tok)
            xml = ("<MediaContainer><SharedServer accessToken='%s'/>"
                   "<SharedServer accessToken='%s'/></MediaContainer>" % (ALICE, BOB)).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(xml)))
            self.end_headers()
            self.wfile.write(xml)
            return
        else:
            self.send_response(404)
            self.end_headers()
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture()
def plex(monkeypatch):
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    monkeypatch.setenv("PLEX_URL", url)
    monkeypatch.setenv("PLEX_TV_URL", url)
    monkeypatch.setenv("PLEX_TOKEN", OWNER)
    monkeypatch.delenv("PLEX_USER_TOKENS", raising=False)
    monkeypatch.delenv("PLEX_IGNORE_ACCOUNTS", raising=False)
    SEEN.clear()
    SHARED_CALLS.clear()
    plex_watch._reset_cache()
    yield srv
    srv.shutdown()
    srv.server_close()


# ---- C16: every account

def test_on_deck_covers_every_account(plex):
    assert sorted(d["ratingKey"] for d in plex_watch.on_deck()) == ["1", "2", "3"]


def test_in_progress_covers_every_account_and_merges(plex):
    got = {r["ratingKey"]: r for r in plex_watch.in_progress()}
    assert sorted(got) == ["20", "21"]
    assert got["20"]["viewOffset"] == 9000 and got["20"]["viewedAt"] == 800


def test_env_tokens_work_without_discovery(plex, monkeypatch):
    monkeypatch.setenv("PLEX_DISCOVER_USERS", "0")
    monkeypatch.setenv("PLEX_USER_TOKENS", f"{ALICE}, {BOB}")
    assert sorted(d["ratingKey"] for d in plex_watch.on_deck()) == ["1", "2", "3"]


def test_several_accounts_and_no_tokens_fails_closed(plex, monkeypatch):
    monkeypatch.setenv("PLEX_DISCOVER_USERS", "0")
    with pytest.raises(plex_watch.PlexError):
        plex_watch.on_deck()
    with pytest.raises(plex_watch.PlexError):
        plex_watch.in_progress()


def test_history_rows_carry_the_account(plex, monkeypatch):
    monkeypatch.setattr(plex_watch, "_paged", lambda *a, **k: [
        {"ratingKey": 5, "viewedAt": 900, "accountID": 3}])
    assert plex_watch.play_history(100)[0]["accountID"] == "3"


def test_another_users_on_deck_item_is_never_demoted(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.row("a", 1, w.movie(1), "whole")
    w.row("b", 2, w.movie(2), "whole")
    w.deck = [{"ratingKey": "2"}]  # what the merged per-user answer holds
    w.progress = [{"ratingKey": "1", "viewedAt": None, "viewOffset": 5}]
    w.run()
    assert w.ops("demote") == []


# ---- C28: promote order

def test_promote_order_starts_at_playing_episode():
    items = {str(rk): {"ratingKey": str(rk), "type": "episode", "grandparentRatingKey": "7",
                       "parentIndex": 2, "index": i} for i, rk in enumerate(range(100, 110), 1)}
    acts = [hotset.Action("promote", rk, "season", 1) for rk in items]
    from offload.runner import Runner
    out = Runner._order_promotes(acts, items, [{"ratingKey": "107"}])  # E07 playing
    assert [a.rating_key for a in out] == ["107", "108", "109", "100", "101", "102", "103",
                                           "104", "105", "106"]


# ---- C15: new-import protection follows the file

def test_with_imports_raises_added_at():
    items = [{"ratingKey": "1", "addedAt": 100}, {"ratingKey": "2", "addedAt": 100}]
    out = hotset.with_imports(items, {"1": 5000.0})
    assert out[0]["addedAt"] == 5000.0 and out[1]["addedAt"] == 100
    assert items[0]["addedAt"] == 100  # the input is untouched


def test_upgraded_file_stays_whole_for_the_new_import_window(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.movie(1, added=NIGHT - 700 * DAY)  # Plex's addedAt is two years old
    w.row("a", 1, w.items[0]["files"][0], "whole", imported_ts=NIGHT - 2 * DAY)
    w.row("b", 2, w.movie(2, added=NIGHT - 700 * DAY), "whole", imported_ts=NIGHT - 200 * DAY)
    w.run()
    assert w.ops("demote") == ["b"]  # the fresh import is protected, the old file is not


def test_register_stamps_import_time_on_a_changed_file(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    f = lib / "m.mkv"
    f.write_bytes(b"x" * 100)
    mv = {"title": "T", "year": 2020, "imdbId": "tt1",
          "movieFile": {"path": "/data/m.mkv", "size": 100,
                        "dateAdded": "2020-01-01T00:00:00Z"}}
    arr = FakeArr(movies=[mv])
    try:
        st = FakeState()
        pm = f"/data={lib}"

        def go():
            return rg.register(None, True, state=st, radarrs=[rg.ArrClient(arr.url, arr.key)],
                               sonarrs=[], arr_map=pm)
        go()
        (row,) = st.rows.values()
        assert row["imported_ts"] == 1577836800.0
        f.write_bytes(b"y" * 200)  # the arr upgraded the file
        mv["movieFile"]["dateAdded"] = "2026-03-09T00:00:00Z"
        go()
        (row,) = st.rows.values()
        assert row["imported_ts"] == 1773014400.0
    finally:
        arr.close()


# ---- U8 / U13: items that share one file

def test_two_items_on_one_path_second_one_protects(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    path = w.movie(5)
    w.movie(6, path=path)  # a second Plex item points to the same file
    w.row("f", 5, path, "whole")
    w.sessions = [{"ratingKey": "6"}]  # only the second item is playing
    w.run()
    assert w.ops("demote") == []


def test_multi_episode_file_any_episode_deck_entry_protects(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    path = w.episode(10, 7, 1, 1)
    w.episode(11, 7, 1, 2, path=path)  # E01 and E02 are one file
    w.row("f", 10, path, "whole")
    w.deck = [{"ratingKey": "11"}]
    w.run()
    assert w.ops("demote") == []


def test_shared_file_is_promoted_once(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    path = w.episode(10, 7, 1, 1)
    w.episode(11, 7, 1, 2, path=path)
    w.row("f", 10, path, "offloaded")
    w.deck = [{"ratingKey": "11"}]
    w.run()
    assert w.ops("promote") == ["f"]


def test_share_file_helper():
    d = {"2": ("on-deck", 500.0)}
    out = hotset.share_file(d, [{"1", "2"}, {"8", "9"}])
    assert out["1"] == out["2"] == ("on-deck", 500.0) and "8" not in out


# ---- round 2

def test_user_without_access_to_a_section_does_not_fail_in_progress(plex):
    # BOB cannot read section 2 (401 on it); his own section list leaves it out
    got = {r["ratingKey"] for r in plex_watch.in_progress()}
    assert got == {"20", "21"}


def test_partial_tokens_fail_closed(plex, monkeypatch):
    # 3 accounts, one token (plex.tv unreachable): a missing user must not read as idle
    monkeypatch.setenv("PLEX_DISCOVER_USERS", "0")
    monkeypatch.setenv("PLEX_USER_TOKENS", ALICE)
    with pytest.raises(plex_watch.PlexError):
        plex_watch.on_deck()
    with pytest.raises(plex_watch.PlexError):
        plex_watch.in_progress()


def test_ignored_account_is_left_out(plex, monkeypatch):
    monkeypatch.setenv("PLEX_DISCOVER_USERS", "0")
    monkeypatch.setenv("PLEX_USER_TOKENS", ALICE)
    monkeypatch.setenv("PLEX_IGNORE_ACCOUNTS", "3")
    assert sorted(d["ratingKey"] for d in plex_watch.on_deck()) == ["1", "2"]


def test_plex_tv_is_asked_once_an_hour(plex, monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(plex_watch, "_clock", lambda: t[0])
    for _ in range(3):
        plex_watch.on_deck()
        plex_watch.in_progress()
    assert len(SHARED_CALLS) == 1
    t[0] += 3601
    plex_watch.on_deck()
    assert len(SHARED_CALLS) == 2


def test_plex_tv_owner_token_is_not_sent_to_a_redirect(plex, monkeypatch):
    seen = []

    class Target(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            seen.append(self.headers.get("X-Plex-Token"))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
    target = HTTPServer(("127.0.0.1", 0), Target)
    threading.Thread(target=target.serve_forever, daemon=True).start()
    turl = f"http://127.0.0.1:{target.server_address[1]}/x"

    class Tv(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", turl)
            self.send_header("Content-Length", "0")
            self.end_headers()
    tv = HTTPServer(("127.0.0.1", 0), Tv)
    threading.Thread(target=tv.serve_forever, daemon=True).start()
    monkeypatch.setenv("PLEX_TV_URL", f"http://127.0.0.1:{tv.server_address[1]}")
    try:
        toks, ok = plex_watch._discover()
    finally:
        tv.shutdown()
        target.shutdown()
        tv.server_close()
        target.server_close()
    assert not ok and toks == [] and seen == []


def test_in_progress_item_viewed_long_ago_is_not_demoted(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.row("a", 1, w.movie(1, added=0), "whole")
    w.progress = [{"ratingKey": "1", "viewedAt": NIGHT - 90 * DAY, "viewOffset": 5}]
    w.run()
    assert w.ops("demote") == []


def test_first_item_on_a_shared_path_playing_protects_it(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    path = w.movie(5)
    w.movie(6, path=path)
    w.row("f", 5, path, "whole")
    w.deck = [{"ratingKey": "5"}]  # the first item, not the last
    w.run()
    assert w.ops("demote") == []


def test_session_on_first_item_of_shared_path(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    path = w.movie(5)
    w.movie(6, path=path)
    w.row("f", 6, path, "whole")
    w.sessions = [{"ratingKey": "5"}]
    w.run()
    assert w.ops("demote") == []


def test_live_session_on_first_episode_of_a_multi_episode_file_is_a_want(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    path = w.episode(10, 7, 1, 1)
    w.episode(11, 7, 1, 2, path=path)  # one file for E01 and E02
    w.row("f", 11, path, "offloaded")
    w.sessions = [{"ratingKey": "10"}]  # E01 plays, the row is filed under E02
    w.run()
    assert "f" in w.runner.want_last


def test_chained_shared_files_carry_protection():
    d = {"3": ("on-deck", 900.0)}
    out = hotset.share_file(d, [{"1", "2"}, {"2", "3"}])
    assert "1" in out and out["1"] == out["3"]


def test_chained_shared_files_in_the_runner(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    f1 = w.movie(1)
    f2 = w.movie(3)
    w.items = [w.items[0], {**w.items[0], "ratingKey": "2", "files": [f1, f2]}, w.items[1]]
    w.items[2]["files"] = [f2]
    w.row("a", 1, f1, "whole")
    w.row("b", 3, f2, "whole")
    w.deck = [{"ratingKey": "3"}]  # only item 3 is on deck; item 2 links f1 to f2
    w.run()
    assert w.ops("demote") == []


def test_promote_order_runs_into_next_season_after_the_finale():
    items = {}
    for rk, (sn, i) in {100: (1, 1), 101: (1, 2), 102: (1, 3), 200: (2, 1), 201: (2, 2),
                        202: (2, 3)}.items():
        items[str(rk)] = {"ratingKey": str(rk), "type": "episode", "grandparentRatingKey": "7",
                          "parentIndex": sn, "index": i}
    acts = [hotset.Action("promote", rk, "season", 1) for rk in items]
    from offload.runner import Runner
    out = Runner._order_promotes(acts, items, [{"ratingKey": "102"}])  # the finale plays
    assert [a.rating_key for a in out] == ["102", "200", "201", "202", "100", "101"]


def test_lost_replaced_reimport_without_date_gets_the_clock(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    lib.mkdir()
    f = lib / "m.mkv"
    f.write_bytes(b"x" * 100)
    mv = {"title": "T", "year": 2020, "imdbId": "tt1",
          "movieFile": {"path": "/data/m.mkv", "size": 100}}  # no dateAdded
    arr = FakeArr(movies=[mv])
    monkeypatch.setattr(rg, "_now", lambda: 4242.0)
    try:
        st = FakeState()
        st.rows["old"] = {"id": "old", "lib_path": str(f), "state": "failed",
                          "restore_note": "lost: gone", "size": 1}
        rg.register(None, True, state=st, radarrs=[rg.ArrClient(arr.url, arr.key)],
                    sonarrs=[], arr_map=f"/data={lib}")
        new = [r for r in st.rows.values() if r["id"] != "old"]
        assert new and new[0]["imported_ts"] == 4242.0
    finally:
        arr.close()
