"""The torrent twin: bencode, matching by piece hashes, seeding the held bytes, the reader."""
import dataclasses
import errno
import hashlib
import json
import random
import time
import types

import pytest

from tiering.offload import state as st
from tiering.offload import torrent as tt

PL = 256 * 1024
MIB = 1024 * 1024


def benc(o):
    if isinstance(o, int):
        return b"i%de" % o
    if isinstance(o, str):
        o = o.encode()
    if isinstance(o, bytes):
        return b"%d:%s" % (len(o), o)
    if isinstance(o, list):
        return b"l" + b"".join(benc(x) for x in o) + b"e"
    return b"d" + b"".join(benc(k) + benc(v) for k, v in sorted(
        (k.encode() if isinstance(k, str) else k, v) for k, v in o.items())) + b"e"


def blob(n, seed=1):
    return random.Random(seed).randbytes(n)


def make_torrent(name, files, pl=PL):
    """files: [(path parts, bytes)]; one file with no dir -> a single-file torrent."""
    data = b"".join(d for _, d in files)
    pieces = b"".join(hashlib.sha1(data[i:i + pl]).digest() for i in range(0, len(data), pl))
    info = {"name": name, "piece length": pl, "pieces": pieces}
    if len(files) == 1 and files[0][0] is None:
        info["length"] = len(data)
    else:
        info["files"] = [{"length": len(d), "path": list(p)} for p, d in files]
    return benc({"announce": "http://t/a", "info": info}), benc(info), data


def cfg_for(tmp_path, **kw):
    return tt.Cfg(torrent_dir=str(tmp_path / "torrents"), save_dir_local=str(tmp_path / "dl"),
                  save_dir_deluge="/data/dl", search_gap_s=0, **kw)


def reader_of(data):
    return lambda off, n: data[off:off + n]


def res(title, size, link="l", seeders=1):
    return tt.Result(title, size, link, seeders, "TL")


# --- bencode ---

def test_parse_single_and_multi(tmp_path):
    d = blob(3 * PL + 100)
    raw, info, _ = make_torrent("movie.mkv", [(None, d)])
    m = tt.parse_torrent(raw)
    assert m.info_hash == hashlib.sha1(info).hexdigest()
    assert m.files == [tt.TFile(("movie.mkv",), len(d), 0)] and m.total == len(d)
    assert len(m.pieces) == 4 * 20 and m.single
    a, b = blob(1000, 2), blob(PL + 5, 3)
    raw, info, _ = make_torrent("Show", [(("a.nfo",), a), (("sub", "b.mkv"), b)])
    m = tt.parse_torrent(raw)
    assert [f.offset for f in m.files] == [0, 1000] and m.files[1].path == ("sub", "b.mkv")
    assert m.info_hash == hashlib.sha1(info).hexdigest() and not m.single
    assert tt.bdecode(b"d1:ai1e1:bl1:xee") == {b"a": 1, b"b": [b"x"]}


def test_info_hash_uses_raw_bytes_not_a_reencode():
    d = blob(PL)
    raw, info, _ = make_torrent("m.mkv", [(None, d)])
    # same info dict with the keys out of order: re-encoding would change the hash
    odd = (b"d4:infod" + b"6:lengthi%de4:name5:m.mkv12:piece lengthi%de6:pieces20:%s" % (
        len(d), PL, hashlib.sha1(d).digest()) + b"ee")
    assert tt.parse_torrent(odd).info_hash == hashlib.sha1(odd[7:-1]).hexdigest()
    assert raw


@pytest.mark.parametrize("raw", [
    b"", b"garbage", b"i12", b"d3:abe", b"5:ab", b"le" + b"x", b"d1:ai1ee" + b"e",
    b"de", b"d4:infod4:name1:xee", b"l" * 100,
])
def test_malformed_is_value_error(raw):
    with pytest.raises(ValueError):
        tt.parse_torrent(raw)


def test_unsafe_names_rejected():
    raw, _, _ = make_torrent("Show", [(("..", "x.mkv"), blob(PL))])
    with pytest.raises(ValueError):
        tt.parse_torrent(raw)


# --- matching ---

ROW_NAME = "The.Hunger.Games.2012.2160p.UHD.BluRay.TrueHD.7.1.HDR.x265-CtrlHD"


def _setup(tmp_path, n=6 * PL + 123, name=ROW_NAME + ".mkv"):
    d = blob(n)
    raw, _, _ = make_torrent(name, [(None, d)])
    have = [(0, 3 * PL), (n - 2 * PL, n)]
    row = {"id": "r1", "size": n, "release_name": ROW_NAME}
    return d, raw, have, row


def test_exact_title_accepted_and_saved(tmp_path):
    d, raw, have, row = _setup(tmp_path)
    cfg = cfg_for(tmp_path)
    queries = []

    def search(c, q):
        queries.append(q)
        return [res("Other.Thing", len(d)), res(ROW_NAME.lower(), len(d), "good")]

    tw = tt.find_twin(cfg, row, reader_of(d), have, search=search, fetch=lambda c, link: raw)
    assert queries == [ROW_NAME]
    assert tw["info_hash"] == tt.parse_torrent(raw).info_hash
    assert tw["verified"] == 3 + 2  # 3 head pieces; 2 tail pieces, the last one short
    assert tw["file_path"] == [ROW_NAME + ".mkv"] and tw["file_offset"] == 0
    assert tw["num_pieces"] == 7 and tw["multi"] is False
    with open(tw["torrent_file"], "rb") as f:
        assert f.read() == raw


def test_mismatched_piece_rejected(tmp_path):
    d, raw, have, row = _setup(tmp_path)
    bad = bytearray(d)
    bad[PL + 7] ^= 1
    tw = tt.find_twin(cfg_for(tmp_path), row, reader_of(bytes(bad)), have,
                      search=lambda c, q: [res(ROW_NAME, len(d))], fetch=lambda c, link: raw)
    assert tw is None


def test_too_little_held_rejected(tmp_path):
    d, raw, _, row = _setup(tmp_path)
    tw = tt.find_twin(cfg_for(tmp_path), row, reader_of(d), [(0, 2 * PL)],
                      search=lambda c, q: [res(ROW_NAME, len(d))], fetch=lambda c, link: raw)
    assert tw is None


def test_fallback_by_title_and_year_with_size_filter(tmp_path):
    n = 5 * PL
    d = blob(n)
    raw, _, _ = make_torrent("Fatman.2020.1080p.WEB-DL.mkv", [(None, d)])
    row = {"id": "r2", "size": n, "release_name": "Fatman (2020) WEBDL-1080p"}
    queries = []

    def search(c, q):
        queries.append(q)
        if q == row["release_name"]:
            return []
        return [res("Fatman.2020.small", n - 1, "small", 99), res("Fatman.2020.huge", n * 2, "huge", 99),
                res("Fatman.2020.1080p", n + 10, "ok", 1)]

    got = []

    def fetch(c, link):
        got.append(link)
        return raw

    tw = tt.find_twin(cfg_for(tmp_path), row, reader_of(d), [(0, n)], search=search, fetch=fetch)
    assert queries == ["Fatman (2020) WEBDL-1080p", "fatman 2020"]
    assert got == ["ok"] and tw["verified"] == 5


def test_scan_does_not_store_a_search_that_could_not_be_asked_as_no_twin(tmp_path, monkeypatch):
    db = st.open_db(str(tmp_path / "s.db"))
    stub = tmp_path / "stub"
    stub.write_bytes(bytes(10))
    rows = [{"id": i, "state": "offloaded", "release_name": f"N{i}", "stub_path": str(stub),
             "size": 10, "head_len": 5, "tail_len": 5} for i in "abc"]
    monkeypatch.setattr(tt.st, "list_files", lambda db, state=None: rows)
    asked = []

    def down(c, q):
        asked.append(q)
        raise OSError("jackett request failed: URLError")

    # the search is down: no row waits a week for it, and the run still ends at its limit
    assert tt.scan(db, cfg_for(tmp_path), limit=2, now=1e9, search=down) == {}
    assert asked == ["Na", "Nb"] and st.kv_list(db, "torrent:none:") == {}

    def one_fails(c, q):
        if q == "Na":
            raise OSError("jackett answered with invalid XML")
        return []

    # it answers, but never for one row: that one is not asked again at every run
    assert tt.scan(db, cfg_for(tmp_path), now=1e9, search=one_fails) == {"b": None, "c": None}
    assert set(st.kv_list(db, "torrent:none:")) == {"a", "b", "c"}


def test_multifile_second_file_unaligned(tmp_path):
    a, b = blob(PL + 1000, 5), blob(4 * PL + 77, 6)
    raw, _, _ = make_torrent("Pack", [(("a.nfo",), a), (("b.mkv",), b)])
    row = {"id": "r3", "size": len(b), "release_name": "Pack"}
    tw = tt.find_twin(cfg_for(tmp_path), row, reader_of(b), [(0, len(b))],
                      search=lambda c, q: [res("Pack", len(b))], fetch=lambda c, link: raw)
    assert tw["file_index"] == 1 and tw["file_offset"] == len(a) and tw["multi"]
    assert tw["verified"] == 4  # pieces 2..5; piece 1 straddles into the first file
    assert tw["file_path"] == ["b.mkv"]


# --- seeding the held bytes ---

def _twin(d, name="m.mkv", multi=False, path=None):
    return {"name": name, "file_path": path or [name], "file_length": len(d), "multi": multi}


def test_seed_file_writes_held_ranges_only(tmp_path):
    cfg = cfg_for(tmp_path)
    d = blob(3 * MIB)
    p = tt.seed_file(cfg, _twin(d), reader_of(d), [(0, 100), (3 * MIB - 50, 3 * MIB)])
    assert p == str(tmp_path / "dl" / "m.mkv")
    got = open(p, "rb").read()
    assert len(got) == len(d) and got[:100] == d[:100] and got[-50:] == d[-50:]
    assert got[100:-50] == bytes(len(d) - 150)


def test_seed_file_multifile_path_and_no_clobber(tmp_path):
    cfg = cfg_for(tmp_path)
    d = blob(1000)
    tw = _twin(d, "Pack", True, ["sub", "b.mkv"])
    p = tt.seed_file(cfg, tw, reader_of(d), [(0, 1000)])
    assert p == str(tmp_path / "dl" / "Pack" / "sub" / "b.mkv")
    other = bytearray(open(p, "rb").read())
    other[500:] = b"\0" * 500
    other[10] ^= 0xFF  # differing data in the first half
    open(p, "wb").write(other)
    tt.seed_file(cfg, tw, reader_of(d), [(0, 1000)])
    assert open(p, "rb").read() == bytes(other)  # nothing overwritten: the one range is not all zero



def test_seed_file_hands_the_file_and_its_folders_to_deluge(tmp_path, monkeypatch):
    # a file Deluge cannot write puts the torrent in upload mode: no seed is ever kept (smoke 2205)
    cfg = cfg_for(tmp_path, deluge_uid=99, deluge_gid=100)
    calls = []
    monkeypatch.setattr(tt.os, "geteuid", lambda: 0)
    monkeypatch.setattr(tt.os, "chown", lambda p, u, g: calls.append((p, u, g)))
    d = blob(1000)
    p = tt.seed_file(cfg, _twin(d, "Pack", True, ["sub", "b.mkv"]), reader_of(d), [(0, 1000)])
    dl = str(tmp_path / "dl")
    assert calls == [(p, 99, 100), (dl + "/Pack/sub", 99, 100), (dl + "/Pack", 99, 100), (dl, 99, 100)]


# --- reader ---

class FakeDeluge:
    def __init__(self, status=None):
        self.s, self.calls, self.added = status, 0, []

    def status(self, tid, keys, wait=True):
        self.calls += 1
        return self.s or {}

    def add(self, raw, opts=None):
        self.added.append(raw)
        self.s = self.s or {"state": "Downloading"}
        return "x"


def _reader_setup(tmp_path, pieces, **extra):
    d = blob(4 * PL)
    cfg = cfg_for(tmp_path)
    tw = {"name": "m.mkv", "file_path": ["m.mkv"], "file_offset": 0, "piece_length": PL,
          "file_length": len(d), "multi": False}
    (tmp_path / "dl").mkdir()
    (tmp_path / "dl" / "m.mkv").write_bytes(d)
    dl = FakeDeluge({"pieces": pieces, "progress": 50, "state": "Downloading",
                     "save_path": "/data/dl", **extra})
    t = [0.0]
    return d, dl, tt.TorrentReader(dl, cfg, {"ih": tw}, clock=lambda: t[0]), t


def test_reader_reads_complete_pieces_only(tmp_path):
    d, dl, r, _ = _reader_setup(tmp_path, [3, 3, 0, 3])
    assert r.read_range("torrent:ih", 10, PL) == d[10:10 + PL]  # pieces 0 and 1
    with pytest.raises(tt.NotYet) as e:
        r.read_range("torrent:ih", PL, PL + 1)  # reaches piece 2
    assert e.value.errno == errno.EAGAIN
    with pytest.raises(tt.NotYet):
        r.read_range("torrent:other", 0, 1)


def test_reader_pieces_none_seeding_and_cache(tmp_path):
    d, dl, r, t = _reader_setup(tmp_path, None, state="Seeding")
    assert r.read_range("torrent:ih", 0, len(d)) == d
    r.read_range("torrent:ih", 5, 5)
    assert dl.calls == 1
    t[0] += 1.5
    r.read_range("torrent:ih", 5, 5)
    assert dl.calls == 2
    dl.s = {"pieces": None, "progress": 10, "state": "Downloading", "save_path": "/data/dl"}
    t[0] += 2
    with pytest.raises(tt.NotYet):
        r.read_range("torrent:ih", 0, 1)
    dl.s = {}
    t[0] += 2
    with pytest.raises(tt.NotYet):  # not in the session
        r.read_range("torrent:ih", 0, 1)


def test_a_finished_piece_it_cannot_read_is_an_error_not_a_wait(tmp_path):
    # done pieces are on disk: a file short of them, or not where this container looks, will not
    # change by waiting, so the fill drops the torrent instead of asking it forever
    d, dl, r, _ = _reader_setup(tmp_path, [3, 3, 3, 3])
    (tmp_path / "dl" / "m.mkv").write_bytes(d[:100])
    with pytest.raises(OSError) as e:
        r.read_range("torrent:ih", 0, 200)
    assert not isinstance(e.value, tt.NotYet)
    (tmp_path / "dl" / "m.mkv").unlink()
    with pytest.raises(OSError) as e:
        r.read_range("torrent:ih", 0, 200)
    assert not isinstance(e.value, tt.NotYet)


def test_remote_path():
    assert tt.parse_remote(tt.remote_path("abc")) == "abc" and tt.parse_remote("nzb:x") is None


# --- ensure_started, seed_done, kv ---

def test_ensure_started_idempotent(tmp_path):
    db = st.open_db(str(tmp_path / "s.db"))
    d = blob(2 * PL)
    raw, _, _ = make_torrent("m.mkv", [(None, d)])
    cfg = cfg_for(tmp_path)
    tf = tmp_path / "x.torrent"
    tf.write_bytes(raw)
    tw = dict(_twin(d), info_hash="ih", torrent_file=str(tf))
    dl = FakeDeluge()
    assert tt.ensure_started(db, cfg, "r1", tw, dl, reader_of(d), [(0, PL)])
    assert tt.ensure_started(db, cfg, "r1", tw, dl, reader_of(d), [(0, PL)])
    assert dl.added == [raw]
    assert st.kv_get(db, "torrent:started:r1")["info_hash"] == "ih"
    assert [e["kind"] for e in st.events(db, "r1")] == ["torrent_started"]
    dl.s = None  # Deluge lost it: added again
    assert tt.ensure_started(db, cfg, "r1", tw, dl, reader_of(d), [(0, PL)])
    assert len(dl.added) == 2


def test_a_torrent_deluge_already_holds_is_read_but_never_taken_over(tmp_path):
    # the same torrent is in Deluge already (the owner's own download): no seed copy, no add and no
    # started key, so the janitor can never remove it with its data
    db = st.open_db(str(tmp_path / "s.db"))
    d = blob(2 * PL)
    raw, _, _ = make_torrent("m.mkv", [(None, d)])
    tf = tmp_path / "x.torrent"
    tf.write_bytes(raw)
    tw = dict(_twin(d), info_hash="ih", torrent_file=str(tf))
    dl = FakeDeluge({"state": "Seeding"})
    assert tt.ensure_started(db, cfg_for(tmp_path), "r1", tw, dl, reader_of(d), [(0, PL)])
    assert dl.added == [] and not (tmp_path / "dl").exists()
    assert st.kv_list(db, "torrent:started:") == {} and st.events(db, "r1") == []
    dl = FakeDeluge()
    dl.add = lambda raw, opts=None: None  # it came in between the look and the add
    assert tt.ensure_started(db, cfg_for(tmp_path), "r1", tw, dl, reader_of(d), [(0, PL)])
    assert st.kv_list(db, "torrent:started:") == {}


def test_ensure_started_failure_returns_false(tmp_path):
    db = st.open_db(str(tmp_path / "s.db"))
    tw = dict(_twin(b"x" * 10), info_hash="ih", torrent_file=str(tmp_path / "missing"))
    assert not tt.ensure_started(db, cfg_for(tmp_path), "r1", tw, FakeDeluge(), reader_of(b""), [])


def test_seed_done():
    cfg = tt.Cfg()
    limit = 21 * 86400 + 43200
    assert not tt.seed_done({"progress": 100, "ratio": 0.5, "seeding_time": limit - 1}, cfg)
    assert tt.seed_done({"progress": 100, "ratio": 1.0, "seeding_time": 0}, cfg)
    assert tt.seed_done({"progress": 100, "ratio": 0.0, "seeding_time": limit}, cfg)
    assert not tt.seed_done({"progress": 99.9, "ratio": 5, "seeding_time": limit}, cfg)
    assert not tt.seed_done({"progress": 100}, cfg) and not tt.seed_done({}, cfg)


def test_kv_helpers(tmp_path):
    db = st.open_db(str(tmp_path / "s.db"))
    assert tt.twin_of(db, "a") is None and tt.search_due(db, "a", 1e9)
    tt.set_twin(db, "a", {"info_hash": "h"})
    assert tt.twin_of(db, "a") == {"info_hash": "h"}
    tt.mark_no_twin(db, "b")
    ts = st.kv_get(db, "torrent:none:b")
    assert not tt.search_due(db, "b", ts + 100)
    assert tt.search_due(db, "b", ts + 7 * 86400)


# --- Deluge wrapper ---

class FakeClient:
    def __init__(self, fail=None, add_result="ih"):
        self.log, self.fail, self.add_result = [], fail, add_result

    def connect(self):
        self.log.append("connect")

    def call(self, m, *a):
        self.log.append(m)
        if self.fail and m == self.fail[0]:
            raise self.fail[1]
        return self.add_result if m == "core.add_torrent_file" else None


def test_deluge_add_already_in_session_and_label_failure(tmp_path):
    raw, _, _ = make_torrent("m.mkv", [(None, blob(PL))])
    c = FakeClient()
    dl = tt.Deluge(cfg_for(tmp_path), client_factory=lambda cfg: c)
    assert dl.add(raw) == "ih"
    assert "label.set_torrent" in c.log
    # already in Deluge (either way it says so): not added by this call, so its label stays as it is
    for c in (FakeClient(add_result=None),
              FakeClient(fail=("core.add_torrent_file", Exception("Torrent already in session")))):
        assert tt.Deluge(cfg_for(tmp_path), client_factory=lambda cfg: c).add(raw) is None
        assert "label.set_torrent" not in c.log
    c = FakeClient(fail=("label.set_torrent", Exception("boom")))
    assert tt.Deluge(cfg_for(tmp_path), client_factory=lambda cfg: c).add(raw) == "ih"


def test_deluge_reconnects_once(tmp_path):
    clients = []

    def factory(cfg):
        c = FakeClient(fail=("core.get_torrent_status", ConnectionResetError()) if not clients else None)
        clients.append(c)
        return c

    dl = tt.Deluge(cfg_for(tmp_path), client_factory=factory)
    assert dl.status("ih", ["state"]) == {}
    assert len(clients) == 2


def test_a_deluge_that_did_not_answer_is_not_asked_again_at_once(tmp_path, monkeypatch):
    # the fill asks every pass: a down Deluge must not cost a connect timeout each time
    now = [100.0]
    monkeypatch.setattr(tt.time, "monotonic", lambda: now[0])
    made = []

    def factory(cfg):
        c = FakeClient(fail=("core.get_torrent_status", ConnectionRefusedError()))
        made.append(c)
        return c

    dl = tt.Deluge(cfg_for(tmp_path), client_factory=factory)
    with pytest.raises(ConnectionRefusedError):
        dl.status("ih", ["state"])
    n = len(made)
    with pytest.raises(OSError):
        dl.status("ih", ["state"], wait=False)
    assert len(made) == n  # not tried
    now[0] += tt.DOWN_S + 1
    with pytest.raises(ConnectionRefusedError):
        dl.status("ih", ["state"])
    assert len(made) > n


def test_a_busy_socket_does_not_hold_the_fill(tmp_path):
    dl = tt.Deluge(cfg_for(tmp_path), client_factory=lambda cfg: FakeClient())
    dl._lock.acquire()  # the start thread is in a long call
    try:
        t0 = time.monotonic()
        with pytest.raises(OSError):
            dl.status("ih", ["state"], wait=False)
        assert time.monotonic() - t0 < 3
    finally:
        dl._lock.release()


# --- config and Jackett ---

def test_load_cfg(tmp_path, monkeypatch):
    p = tmp_path / "t.json"
    assert tt.load_cfg(str(p)) is None
    p.write_text("{not json")
    assert tt.load_cfg(str(p)) is None
    p.write_text(json.dumps({"enabled": False}))
    assert tt.load_cfg(str(p)) is None
    p.write_text(json.dumps({"enabled": True, "label": "x", "bogus": 1}))
    c = tt.load_cfg(str(p))
    assert c.label == "x" and c.deluge_port == 58846
    monkeypatch.setenv("TIERING_TORRENT_FILE", str(p))
    assert tt.load_cfg() == c
    assert dataclasses.is_dataclass(c)


XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:torznab="http://torznab.com/schemas/2015/feed" version="2.0"><channel>
<item><title>Fatman.2020.1080p</title><jackettindexer id="tl">TorrentLeech</jackettindexer>
<link>http://j/dl/1?x=y</link><size>1234</size>
<torznab:attr name="seeders" value="7"/></item>
<item><title>No.Link</title><size>5</size></item>
<item><title>Bare</title><link>http://j/dl/2</link><size>9</size></item>
</channel></rss>"""


def test_search_parses_and_throttles(tmp_path, monkeypatch):
    key = tmp_path / "ServerConfig.json"
    key.write_bytes(b"\xef\xbb\xbf" + json.dumps({"APIKey": "SECRET"}).encode())
    cfg = tt.Cfg(jackett_config=str(key), search_gap_s=30)
    urls, slept, now = [], [], [1000.0]
    monkeypatch.setattr(tt, "_clock", lambda: now[0])
    monkeypatch.setattr(tt, "_sleep", lambda s: (slept.append(s), now.__setitem__(0, now[0] + s)))
    monkeypatch.setattr(tt, "_last_search", -1e18)

    def get(url, timeout):
        urls.append(url)
        return XML.encode()

    out = tt.search(cfg, "Fatman 2020", get=get)
    assert out == [tt.Result("Fatman.2020.1080p", 1234, "http://j/dl/1?x=y", 7, "TorrentLeech"),
                   tt.Result("Bare", 9, "http://j/dl/2", None, "")]
    assert "t=search" in urls[0] and "q=Fatman+2020" in urls[0] and "apikey=SECRET" in urls[0]
    assert slept == []
    now[0] += 10
    tt.search(cfg, "again", get=get)
    assert slept == [20.0]


def test_failures_do_not_leak_the_key(tmp_path):
    key = tmp_path / "k.json"
    key.write_text(json.dumps({"APIKey": "SECRET"}))
    cfg = tt.Cfg(jackett_config=str(key), search_gap_s=0)

    def get(url, timeout):
        raise RuntimeError(url)

    with pytest.raises(OSError) as e:
        tt.search(cfg, "q", get=get)
    assert "SECRET" not in str(e.value)
    with pytest.raises(ValueError):
        tt.fetch_torrent(cfg, "l", get=lambda u, t: b"x" * (tt.MAX_FETCH + 1))


@pytest.mark.parametrize("torrent_only,free_delta,started", [(True, -1, False), (True, 0, True), (False, -1, True)])
def test_a_torrent_only_row_needs_room_for_the_whole_torrent_and_the_rest_of_its_fill(
        tmp_path, monkeypatch, torrent_only, free_delta, started):
    db = st.open_db(str(tmp_path / "s.db"))
    st.upsert(db, {"id": "r1", "lib_path": "/l/m.mkv", "stub_path": "/s/m.mkv", "state": "offloaded", "size": 1000,
                   "remote_path": "/torrent/ih" if torrent_only else "/r/m.mkv"})
    d = blob(2 * PL)
    raw, _, _ = make_torrent("m.mkv", [(None, d)])
    tf = tmp_path / "x.torrent"
    tf.write_bytes(raw)
    tw = dict(_twin(d), info_hash="ih", torrent_file=str(tf), total=len(d))
    need = tw["total"] + tw["file_length"] - PL  # the torrent, and what the fill does not hold yet
    monkeypatch.setattr(tt.shutil, "disk_usage", lambda p: types.SimpleNamespace(free=need + free_delta))
    dl = FakeDeluge()
    assert tt.ensure_started(db, cfg_for(tmp_path), "r1", tw, dl, reader_of(d), [(0, PL)]) is started
    assert bool(dl.added) is started


# --- the daily seeder check ---

DAY = 86400.0
IH = "ab" * 20


def _item(title, ix, size, seeders=None, ih=None):
    a = f'<torznab:attr name="seeders" value="{seeders}"/>' if seeders is not None else ""
    a += f'<torznab:attr name="infohash" value="{ih}"/>' if ih else ""
    return (f"<item><title>{title}</title><jackettindexer>{ix}</jackettindexer><link>http://j/l</link>"
            f"<size>{size}</size>{a}</item>")


def _feed(*items):
    return ('<rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>'
            + "".join(items) + "</channel></rss>").encode()


class SeedEnv:
    def __init__(self, tmp_path, monkeypatch, ids=("a",), **kw):
        key = tmp_path / "k.json"
        key.write_text(json.dumps({"APIKey": "K"}))
        self.cfg = tt.Cfg(jackett_config=str(key), search_gap_s=0, offload=True, **kw)
        self.db = st.open_db(str(tmp_path / "s.db"))
        self.rows = [{"id": i, "state": "offloaded", "release_name": "N", "nzb_path": None,
                      "remote_path": "/torrent/" + IH} for i in ids]
        monkeypatch.setattr(tt.st, "list_files",
                            lambda db, state=None: [r for r in self.rows if state in (None, r["state"])])
        for i in ids:
            tt.set_twin(self.db, i, {"info_hash": IH, "title": "T", "indexer": "TL", "total": 999, "listed_size": 100})
        self.body, self.calls = _feed(), 0

    def get(self, url, timeout):
        self.calls += 1
        if isinstance(self.body, Exception):
            raise self.body
        return self.body

    def run(self, now):
        return tt.check_seeders(self.db, self.cfg, now=now, get=self.get)

    def events(self, kind):
        return [e for e in st.events(self.db) if e["kind"] == kind]


def test_seeders_counts_only_the_same_torrent(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch)
    # a look-alike under another hash, and one without a hash from another indexer, do not count
    e.body = _feed(_item("T", "TL", 100, 4, IH), _item("T", "Other", 100, 4, IH),
                   _item("T", "TL", 100, 99, "cd" * 20), _item("T", "Other", 100, 80))
    assert e.run(1e9) == {"a": 4}


def test_seeders_without_a_hash_match_by_title_indexer_and_size(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch)
    e.body = _feed(_item("T", "TL", 100, 12), _item("T", "TL", 101, 50), _item("T", "Other", 100, 50))
    assert e.run(1e9) == {"a": 12}


def test_a_missing_count_is_unknown_not_zero(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch)
    e.body = _feed(_item("T", "TL", 100, 30, IH))
    assert e.run(1e9) == {"a": 30}
    e.body = _feed(_item("T", "TL", 100, None, IH))
    assert e.run(1e9 + 2 * DAY) == {}
    assert tt.st.kv_get(e.db, "torrent:seeders:a")["seeders"] == 30
    assert e.events("weekly_flag") == []


def test_a_failed_or_empty_answer_keeps_the_last_one_and_asks_again(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch)
    e.body = _feed(_item("T", "TL", 100, 30, IH))
    e.run(1e9)
    for body in (OSError("down"), _feed()):
        e.body, n = body, e.calls
        assert e.run(1e9 + 2 * DAY) == {}
        assert e.run(1e9 + 2 * DAY + 3600) == {} and e.calls == n + 2
    assert tt.st.kv_get(e.db, "torrent:seeders:a")["seeders"] == 30 and e.events("weekly_flag") == []


def test_one_check_per_day_also_for_rows_offloaded_with_the_setting_off(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch)
    e.body = _feed(_item("T", "TL", 100, 30, IH))
    e.run(1e9)
    e.run(1e9 + tt.SEEDERS_EVERY_S - 60)
    assert e.calls == 1
    e.run(1e9 + tt.SEEDERS_EVERY_S + 60)
    assert e.calls == 2
    off = dataclasses.replace(e.cfg, offload=False)
    assert tt.check_seeders(e.db, off, now=1e9 + 9 * DAY, get=e.get) == {"a": 30} and e.calls == 3


def test_a_day_is_spread_over_the_runs(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch, ids=[f"r{i}" for i in range(30)])
    e.body = _feed(_item("T", "TL", 100, 30, IH))
    assert len(e.run(1e9)) == 3 and len(e.run(1e9 + 3600)) == 3


def test_under_ten_flags_one_row_at_a_time(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch, ids=("a", "b"))
    e.body = _feed(_item("T", "TL", 100, 9, IH))
    flags = lambda: [x["id"] for x in e.events("weekly_flag")]  # noqa: E731
    assert e.run(1e9) == {"a": 9, "b": 9} and flags() == ["a"]
    assert e.run(1e9 + 3600) == {} and flags() == ["a"]  # "a" still waits for its promote
    e.rows[0]["state"] = "promoting"
    e.run(1e9 + 2 * DAY)
    e.run(1e9 + 4 * DAY)
    assert flags() == ["a"]
    e.rows[0]["state"] = "whole"
    e.run(1e9 + 6 * DAY)
    assert flags() == ["a", "b"]


def test_ten_seeders_are_enough_and_rows_with_a_usenet_copy_are_ignored(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch, ids=("a", "b"))
    e.rows[1]["nzb_path"] = "/x.nzb"
    e.body = _feed(_item("T", "TL", 100, 10, IH))
    assert e.run(1e9) == {"a": 10} and e.events("weekly_flag") == []


def test_three_days_without_an_answer_alert_once(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch)
    e.body = OSError("down")
    for h in range(0, 24 * 5, 2):
        e.run(1e9 + h * 3600 + (0 if h else 0))
        if h < 72:
            assert e.events("torrent_seeders_unknown") == []
    assert len(e.events("torrent_seeders_unknown")) == 1


def test_a_down_indexer_stops_the_run_and_an_unanswered_row_goes_to_the_back(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch, ids=[f"r{i}" for i in range(30)])
    e.body = OSError("down")
    assert e.run(1e9) == {} and e.calls == 1
    e = SeedEnv(tmp_path, monkeypatch, ids=("a", "b", "c"))
    tt.set_twin(e.db, "c", {"info_hash": "cd" * 20, "title": "U", "indexer": "TL", "total": 999, "listed_size": 100})
    e.body = _feed(_item("U", "TL", 100, 30, "cd" * 20))
    assert e.run(1e9) == {} and e.run(1e9 + 3600) == {"c": 30}


def test_a_new_cfg_has_the_switch_off():
    assert tt.Cfg().offload is False


def test_a_twin_remembers_the_size_the_indexer_listed(tmp_path):
    row = {"id": "a", "size": 50, "release_name": "N"}
    cfg = tt.Cfg(torrent_dir=str(tmp_path))
    meta = types.SimpleNamespace(info_hash="ab" * 20, name="n", files=[], piece_length=1, pieces=b"", total=999,
                                 single=True)
    f = types.SimpleNamespace(offset=0, path=["n"], length=50)
    meta.files = [f]
    assert tt._accept(cfg, row, res("T", 12345), b"x", meta, 0, 1)["listed_size"] == 12345


def test_a_rounded_listing_size_still_matches_and_an_unknown_size_never_does(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch)
    e.body = _feed(_item("T", "TL", 100, 4))
    assert e.run(1e9) == {"a": 4}  # the listed size, not the torrent's byte total
    tt.set_twin(e.db, "a", {"info_hash": IH, "title": "T", "indexer": "TL", "total": 100})  # no stored size
    assert e.run(1e9 + 2 * DAY) == {}


def test_the_hash_is_compared_in_lower_case_and_the_best_hit_counts(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch)
    tt.set_twin(e.db, "a", {"info_hash": IH.upper(), "title": "T", "indexer": "TL", "total": 999, "listed_size": 100})
    e.body = _feed(_item("T", "TL", 100, 4, IH), _item("T", "Other", 100, 30, IH))
    assert e.run(1e9) == {"a": 30}


def test_only_rows_without_a_nzb_and_with_a_twin_are_asked(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch, ids=("a", "b", "c"))
    e.rows[1]["remote_path"] = "/usenet/x"
    st.kv_del(e.db, "torrent:twin:c")
    e.body = _feed(_item("T", "TL", 100, 30, IH))
    assert e.run(1e9) == {"a": 30} and e.calls == 1


def test_a_missing_count_in_the_twin_search_does_not_crash(tmp_path):
    cfg = tt.Cfg(max_gb=1)
    row = {"id": "a", "size": 50, "release_name": "N"}
    assert tt.find_twin(cfg, row, None, None, search=lambda c, q: [res("N", 50, seeders=None)],
                        fetch=lambda c, link: (_ for _ in ()).throw(OSError("x"))) is None


def test_a_row_that_is_whole_again_starts_fresh(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch, ids=("a",))
    e.body = _feed(_item("T", "TL", 100, 9, IH))
    e.run(1e9)
    e.rows[0]["state"] = "whole"
    e.run(1e9 + 3600)
    assert st.kv_get(e.db, "torrent:seeders:a") is None
    e.rows[0]["state"] = "offloaded"
    e.body = OSError("down")  # its first search after the new offload times out
    e.run(1e9 + 40 * DAY)
    assert e.events("torrent_seeders_unknown") == []
    assert "seeders" not in st.kv_get(e.db, "torrent:seeders:a")


def test_a_low_row_found_while_another_is_busy_is_next_without_a_new_answer(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch, ids=("a", "b"))
    e.body = _feed(_item("T", "TL", 100, 9, IH))
    e.run(1e9)
    e.rows[0]["state"] = "whole"
    e.body = OSError("gone from the indexer")
    e.run(1e9 + 3600)
    assert [x["id"] for x in e.events("weekly_flag")] == ["a", "b"]


def test_the_lowest_stored_count_is_brought_back_first(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch, ids=("a", "b"))
    st.kv_set(e.db, "torrent:seeders:a", {"seeders": 8, "ok_ts": 1e9, "since": 1e9})
    st.kv_set(e.db, "torrent:seeders:b", {"seeders": 3, "ok_ts": 1e9, "since": 1e9})
    e.run(1e9 + 60)
    assert [x["id"] for x in e.events("weekly_flag")] == ["b"]


def test_a_flag_the_runner_has_not_taken_yet_counts_as_under_way(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch, ids=("a", "b"))
    e.body = _feed(_item("T", "TL", 100, 9, IH))
    e.run(1e9)
    st.kv_set(e.db, "weekly_flag_cursor", 1 << 30)  # taken: now it sits in the runner's list
    st.kv_set(e.db, "flagged", ["a"])
    e.run(1e9 + 3600)
    assert [x["id"] for x in e.events("weekly_flag")] == ["a"]


def test_an_outage_gives_one_alert_and_a_later_silence_gives_another(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch, ids=("a", "b", "c"))
    e.body = _feed(_item("T", "TL", 100, 30, IH))
    for h in range(0, 24, 8):  # the rows' answers are spread over the day
        e.run(1e9 + h * 3600)
    e.body = OSError("down")
    for h in range(24, 24 * 8, 3):
        e.run(1e9 + h * 3600)
    assert len(e.events("torrent_seeders_unknown")) == 1
    e.body = _feed(_item("T", "TL", 100, 30, IH))
    for h in range(24 * 8, 24 * 9, 2):
        e.run(1e9 + h * 3600)
    e.body = OSError("down")
    for h in range(24 * 9, 24 * 14, 3):
        e.run(1e9 + h * 3600)
    assert len(e.events("torrent_seeders_unknown")) == 2


def test_a_row_that_never_answers_does_not_mute_the_alert_for_the_others(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch, ids=("a", "b", "c"))
    st.kv_set(e.db, "torrent:seeders:a", {"since": 1e9 - 30 * DAY, "tried_ts": 1e9, "alerted": True})
    for i in "bc":
        st.kv_set(e.db, f"torrent:seeders:{i}", {"seeders": 30, "ok_ts": 1e9 - (i == "c") * 0.9 * DAY, "since": 1e9 - 30 * DAY})
    e.body = OSError("down")
    for h in range(0, 24 * 6, 3):
        e.run(1e9 + h * 3600)
    assert [x["detail"]["rows"] for x in e.events("torrent_seeders_unknown")] == [3]


def test_a_row_is_stored_when_it_is_answered_and_a_failed_row_is_retried_within_the_day(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch, ids=[f"r{i}" for i in range(200)])
    e.body = _feed(_item("T", "TL", 100, 30, IH))
    assert len(e.run(1e9)) == 15 and sum(st.kv_get(e.db, f"torrent:seeders:r{i}").get("ok_ts", 0) > 0 for i in range(200)) == 15
    last, worst, ok = {}, 0, _feed(_item("T", "TL", 100, 30, IH))
    for n in range(24 * 12):
        now = 1e9 + 3600 + n * 3630
        e.body = OSError("timeout") if n % 10 == 3 else ok
        for i in e.run(now):
            worst = max(worst, now - last.get(i, now))
            last[i] = now
    assert worst <= DAY


def test_each_answer_is_stored_before_the_next_search_and_a_failed_row_is_not_sent_to_the_back(tmp_path, monkeypatch):
    e = SeedEnv(tmp_path, monkeypatch, ids=("a", "b"))
    e.body = _feed(_item("T", "TL", 100, 30, IH))
    get = e.get

    def stops_on_the_second(url, timeout):
        if e.calls:
            raise KeyboardInterrupt
        return get(url, timeout)
    with pytest.raises(KeyboardInterrupt):
        tt.check_seeders(e.db, e.cfg, now=1e9, get=stops_on_the_second)
    assert st.kv_get(e.db, "torrent:seeders:a")["seeders"] == 30
    e.body = OSError("timeout")
    e.run(1e9 + 2 * DAY)
    assert st.kv_get(e.db, "torrent:seeders:b")["tried_ts"] < 1e9 + 2 * DAY
