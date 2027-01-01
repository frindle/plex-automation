"""Fully remote files (TIERING_FULLY_REMOTE): which uploads count as one of the three copies, and who goes remote."""
import dataclasses
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_shorten as SH  # noqa: E402
import test_shortstart as SS  # noqa: E402
import test_usenet_read as TU  # noqa: E402
from test_ops import ID  # noqa: E402
from tiering.offload import backups, nntp_stat, ops, pagestart, runner, shortstart, usenet_read  # noqa: E402
from tiering.offload import state as st  # noqa: E402
from tiering.offload import substitute as sub  # noqa: E402

srv, rig = TU.srv, SS.rig
DATA = bytes(range(256)) * 40
GOOD = {"ok": True, "crc": True, "ts": 1.0}


@pytest.mark.parametrize("name, ids, why", [
    ("a.mkv yEnc (1/3)", ["a", "b", "c"], ""),
    ("[01/40] a.mkv", ["a", "b", "c"], ""),  # no count of parts: the numbers alone tell
    ("a.mkv yEnc (1/4)", ["a", "b", "c"], "names 3 of a file's 4 parts"),
])
def test_an_nzb_must_name_every_part_its_subject_counts(name, ids, why):
    got = usenet_read.nzb_gap(TU.nzb_of((name, ids, 10), ("a.vol0+1.par2 (1/9)", ["p"], 10)))
    assert got == "" if not why else why in got


def test_a_hole_in_the_numbers_is_a_gap():
    raw = TU.nzb_of(("a.r00", ["a", "b", "c"], 10), ("a.r01", ["d", "e"], 10)).replace(b'number="2">e', b'number="3">e')
    assert "leaves out" in usenet_read.nzb_gap(raw) and "cannot be read" in usenet_read.nzb_gap(b"junk")


@pytest.mark.parametrize("case", ["whole", "damaged", "gone", "away"])
def test_each_provider_is_made_to_send_articles_with_the_right_checksum(srv, case):
    ids = [f"m{k}" for k in range(6)]
    TU.post(srv, DATA, ids)
    other = TU.FakeNntp([])
    try:
        TU.post(other, DATA, ids)
        if case == "damaged":
            for m in ids:
                other.bodies[m] = [b[:-1] + b"!" if not b.startswith(b"=y") else b for b in other.bodies[m]]
        if case == "gone":
            other.bodies.clear()
        cfgs = [srv.cfg(), other.cfg()]
        raw = TU.nzb_of(("a.mkv (1/6)", ids, len(DATA) // 6))
        if case == "away":
            other.close()
            with pytest.raises(usenet_read.CannotTell):  # no verdict on the copy
                usenet_read.spot_check(raw, cfgs)
            return
        assert usenet_read.spot_check(raw, cfgs, pool=True) == ""  # one pool: the first has every article right
        assert usenet_read.spot_check(raw, cfgs[::-1], pool=True) == ""
        got = usenet_read.spot_check(raw, cfgs)
        assert (got == "") is (case == "whole") and {"damaged": "damaged", "gone": "lacks"}.get(case, "") in got
    finally:
        other.close()


def test_a_copy_lacks_an_article_when_only_one_provider_has_it(srv, tmp_path):
    other = TU.FakeNntp([])
    try:
        for s, ids in ((srv, ["a", "b"]), (other, ["a"])):
            s.ids.update(ids)
        p = tmp_path / "x.nzb"
        p.write_bytes(TU.nzb_of(("a.mkv", ["a", "b"], 10)))
        c = nntp_stat.Checker(srv.cfg(), other.cfg())
        assert not c(str(p))["missing"] and not c.whole_on_each(str(p))
        other.ids.add("b")
        assert c.whole_on_each(str(p))
        c.close()
    finally:
        other.close()


# ---- the gate

def _nzb(*ids, name="a.mkv"):
    return TU.nzb_of((name, list(ids), 10))


@pytest.fixture
def three(rig, monkeypatch):
    """a row with its own upload and two proven backups, all whole"""
    rig.nzb = {"/n/own.nzb": _nzb("o1", "o2"), "/n/b.nzb": _nzb("b1", "b2"), "/n/c.nzb": _nzb("c1", "c2"),
               "/n/twin.nzb": _nzb("t1", "t2")}
    rig.bad = set()
    monkeypatch.setattr(ops, "_read_restore_nzb", lambda p: rig.nzb[p])
    rig.r.deps = dataclasses.replace(rig.r.deps, stat_both=lambda p: rig.stats.append(p) or p not in rig.bad)
    rig.r.cfg = dataclasses.replace(rig.r.cfg, fully_remote=True, short_start_s=0.0)
    _list(rig, GOOD, GOOD)
    return rig


def _list(rig, *proofs):
    backups.save(rig.db, st.get(rig.db, ID), [{**backups.new_entry(p), "proven": pr}
                                              for p, pr in zip(("/n/b.nzb", "/n/c.nzb"), proofs)])


@pytest.mark.parametrize("kind", ["movie", "episode"])
def test_a_file_with_three_whole_copies_keeps_a_few_mb_watched_or_not(three, kind):
    st.upsert(three.db, {"id": ID, "kind": kind})
    st.merge_last_plays(three.db, {"1": three.r.clock()})  # who keeps what is the keep rule's to say
    head = st.get(three.db, ID)["head_len"]
    r = three.r._shorten(three.db, ID, True, 0.0)
    assert r.ok, r
    SH.assert_short(three, head)
    assert three.stats == ["/n/own.nzb", "/n/b.nzb", "/n/c.nzb"]  # each once, though asked again before the punch


@pytest.mark.parametrize("change, why", [
    (lambda e: _list(e, GOOD), "2 of 3 copies"),
    (lambda e: _list(e, GOOD, None), "2 of 3 copies"),
    (lambda e: _list(e, GOOD, {"ok": False}), "2 of 3 copies"),
    (lambda e: _list(e, GOOD, {"ok": True}), "2 of 3 copies"),  # proven before its checksums were asked for
    (lambda e: e.bad.add("/n/c.nzb"), "2 of 3 copies"),
    (lambda e: e.bad.add("/n/own.nzb"), "its own upload: not every article"),
    (lambda e: e.nzb.update({"/n/own.nzb": _nzb("o1", name="a (1/2)")}), "its own upload: the NZB names"),
    (lambda e: e.nzb.update({"/n/c.nzb": _nzb("c1", "b2")}), "2 of 3 copies"),  # an article of the other backup: one upload
    (lambda e: e.nzb.pop("/n/c.nzb"), "2 of 3 copies"),
    (lambda e: setattr(e.r.deps, "stat_both", None), "no provider"),
    (lambda e: e.r.promote_running.add(ID), "under way"),
])
def test_with_less_than_three_the_file_keeps_its_head(three, change, why):
    change(three)
    before = SH.facts(three)
    r = three.r._shorten(three.db, ID, True, 0.0)
    assert not r.ok and why in r.reason, r
    assert SH.facts(three) == before


def test_a_provider_that_does_not_answer_is_no_whole_copy(three):
    def away(p):
        raise nntp_stat.NntpUnavailable("network", "x")
    three.r.deps = dataclasses.replace(three.r.deps, stat_both=away)
    assert "its own upload" in three.r._shorten(three.db, ID, True, 0.0).reason


def test_a_film_that_went_by_its_identical_uploads_counts_no_other_release(three):
    st.upsert(three.db, {"id": ID, "sha256": "s", "twin_nzb_path": "/n/twin.nzb"})
    st.kv_set(three.db, backups.BY_TWINS + ID, "s")
    _list(three, GOOD, GOOD)
    assert shortstart.others(three.db, st.get(three.db, ID)) == shortstart.spares(three.db, st.get(three.db, ID)) == ["/n/twin.nzb"]
    assert "2 of 3 copies" in three.r._short_why(three.db, ID, {}, small=True)
    three.nzb["/n/twin2.nzb"] = _nzb("u1", "u2")
    st.upsert(three.db, {"id": ID, "twin2_nzb_path": "/n/twin2.nzb"})
    assert three.r._short_why(three.db, ID, {}, small=True) == ""


def test_an_identical_twin_counts_first(three):
    st.upsert(three.db, {"id": ID, "twin_nzb_path": "/n/twin.nzb"})
    _list(three, GOOD, None)
    assert shortstart.others(three.db, st.get(three.db, ID)) == ["/n/twin.nzb", "/n/b.nzb"]
    assert three.r._shorten(three.db, ID, True, 0.0).ok


def test_the_night_takes_movies_first_then_episodes_and_only_files_with_three_copies(tmp_path, monkeypatch):
    w = SS._nights(tmp_path, monkeypatch, n=5, fully_remote=True, short_per_night=1)
    w.cfg = w.runner.cfg = dataclasses.replace(w.runner.cfg, short_start_s=0.0)
    w.runner.deps = dataclasses.replace(w.runner.deps, stat_both=lambda p: True)
    w.state.rows["m5"]["kind"] = "episode"
    from offload import shortstart as own
    monkeypatch.setattr(own, "others", lambda db, r: ["x"] * (1 if r["id"] == "m4" else 2))
    seen = []
    monkeypatch.setattr(SS.oops, "shorten", lambda db, id, man, **kw: seen.append((id, kw["head_min_s"])) or
                        SS.Res(True, "offloaded"))
    w.run()
    assert seen == [("m3", 0.0), ("m2", 0.0), ("m1", 0.0), ("m5", 0.0)]  # no count limit: the window ends it


# ---- an opened page, a pressed play, the nightly look at the first minutes

class Remote:
    """the copies of a file: path -> its bytes, or an exception"""

    def __init__(self, **copies):
        self.copies, self.asked = copies, []

    def read_range(self, p, off, n):
        self.asked.append((p, off))
        if isinstance(self.copies[p], Exception):
            raise self.copies[p]
        return self.copies[p][off:off + n]

    def other(self):
        return "inner"


@pytest.fixture
def page(three, monkeypatch, tmp_path):
    e = three
    assert e.r._shorten(e.db, ID, True, 0.0).ok
    monkeypatch.setattr(pagestart, "PAUSES", (0.0,))
    monkeypatch.setattr(pagestart.livestitch, "SSD_RESERVE", 0)
    e.paced = []
    monkeypatch.setattr(pagestart.pacing, "ask", lambda n, watched: e.paced.append((n, watched)))
    e.now = [1000.0]
    e.store = pagestart.Store(str(tmp_path / "ssd"), clock=lambda: e.now[0])
    e.man = SH.facts(e)[1]
    e.end = len(e.data) // 10  # 300 s of 3,000

    def fetch(rd, stop=lambda: False, **row):
        return e.store.fetch({**st.get(e.db, ID), "remote_path": "own", "twin_remote_path": None, **row}, rd,
                             str(e.root / "manifests"), SH.PLAY_MS, stop)
    e.fetch = fetch
    return e


def test_an_opened_page_brings_the_first_five_minutes_once_and_the_promote_reads_them_there(page):
    e, rd = page, Remote(own=page.data)
    base, cs = e.man["head_len"], e.man["chunk_size"]
    assert e.fetch(rd) is None
    want = list(range(base, e.end, cs))
    assert len(want) > 1 and sorted(o for _, o in rd.asked) == want
    assert e.paced == [(cs, True)] * len(want)  # at the viewers' speed
    e.now[0] += pagestart.KEEP_S
    assert e.fetch(rd) is None and len(rd.asked) == len(want)  # opened again
    r = pagestart.Reader(rd, e.store, ID)
    assert r.read_range("own", base, cs) == e.data[base:base + cs] and len(rd.asked) == len(want)
    assert r.read_range("own", want[-1] + cs, 10) == e.data[want[-1] + cs:][:10] and len(rd.asked) == len(want) + 1
    assert r.other() == "inner" and st.get(e.db, ID)["state"] == "offloaded"
    e.now[0] += pagestart.KEEP_S + 1
    e.store.sweep()
    assert os.listdir(e.store.folder) == [] and e.store.get(ID, base, cs) is None


def test_a_page_start_takes_the_twin_for_a_bad_piece_and_names_one_no_copy_has(page):
    e = page
    base, cs = e.man["head_len"], e.man["chunk_size"]
    hurt = bytearray(e.data)
    hurt[base + cs:base + cs + 4096] = bytes(4096)
    assert e.fetch(Remote(own=bytes(hurt), twin=e.data), twin_remote_path="twin") is None
    e.store._drop(ID)
    assert e.fetch(Remote(own=bytes(hurt), twin=bytes(hurt)), twin_remote_path="twin") == base + cs
    assert e.store.get(ID, base + cs, cs) is None


def test_a_new_copy_without_a_chunk_list_is_fetched_ahead_too(page):
    """Checked as its promote does it: no long run of zeros, which is what AltMount gives for an article it lacks."""
    import json
    e, rd = page, Remote(own=page.data)
    base, cs = e.man["head_len"], e.man["chunk_size"]
    with open(ops.manifest_path(str(e.root / "manifests"), ID), "w") as f:
        json.dump({**{k: v for k, v in e.man.items() if k != "chunks_b3"}, "pending": True}, f)
    os.unlink(e.chunks)
    assert e.fetch(rd) is None
    asked = len(rd.asked)
    assert asked >= len(range(base, e.end, cs)) > 1
    row = {**st.get(e.db, ID), "remote_path": "own"}
    got = ops._Unhashed(pagestart.Reader(rd, e.store, ID), row).read_range("own", base, cs)  # its promote
    assert got == e.data[base:base + cs] and isinstance(got, ops.Checked) and len(rd.asked) == asked
    e.store._drop(ID)
    hurt = bytearray(e.data)
    hurt[base + cs:base + cs + 2 * sub.ZERO_RUN] = bytes(2 * sub.ZERO_RUN)
    assert e.fetch(Remote(own=bytes(hurt))) is None and e.store.get(ID, base + cs, 10) is None


@pytest.mark.parametrize("case", ["the film's own", "an article is gone", "cannot tell"])
def test_an_opened_page_tells_long_zeros_by_their_articles(page, srv, monkeypatch, case):
    """The page start and the reader as load_deps wires them."""
    import json
    import types
    from tiering.offload import altmount, wiring
    e = page
    base, cs = e.man["head_len"], e.man["chunk_size"]
    with open(ops.manifest_path(str(e.root / "manifests"), ID), "w") as f:
        json.dump({**{k: v for k, v in e.man.items() if k != "chunks_b3"}, "pending": True}, f)
    data = bytearray(e.data)
    data[base + cs:base + cs + 2 * sub.ZERO_RUN] = bytes(2 * sub.ZERO_RUN)
    ids = [f"m{k}" for k in range(64)]
    part = TU.post(srv, bytes(data), ids)
    if case == "an article is gone":
        del srv.bodies[ids[(base + cs) // part]]
    monkeypatch.setattr(ops, "_read_restore_nzb", lambda p: TU.nzb_of(("a.mkv (1/64)", ids, part)))
    rd = Remote(own=bytes(data))
    monkeypatch.setattr(altmount, "WebDavReader", lambda *a, **k: rd)
    monkeypatch.setattr(nntp_stat.ProviderCfg, "from_env", classmethod(
        lambda cls, n, env=None: srv.cfg() if n == "primary" and case != "cannot tell" else None))
    for f in ("qualify_from_env", "weekly_from_env", "check"):
        monkeypatch.setattr(wiring, f, lambda env=None: None)
    monkeypatch.setattr(wiring, "clients", lambda env=None: types.SimpleNamespace())
    deps = runner.load_deps(runner.Config(db=str(e.root / "t.db"), manifests=str(e.root / "manifests"),
                                          gate_path_map=[("/a", "/b")]))
    row = {**st.get(e.db, ID), "remote_path": "own", "nzb_path": "own.nzb"}
    assert deps.page_start(row, SH.PLAY_MS, lambda: False) == (base + cs if case == "an article is gone" else None)
    asked = len(rd.asked)
    deps.page_start(row, SH.PLAY_MS, lambda: False)
    assert (len(rd.asked) == asked) is (case == "the film's own")  # all of it is there


@pytest.mark.parametrize("case, both", [("whole", "ok"), ("one lacks an article", "missing"), ("one is away", "unchecked")])
def test_a_copy_of_a_film_that_comes_in_small_is_whole_on_every_provider(srv, monkeypatch, tmp_path, case, both):
    import types
    from tiering.offload import wiring
    ids, other = [f"m{k}" for k in range(4)], TU.FakeNntp([])
    try:
        srv.ids, other.ids = set(ids), set(ids) - ({ids[2]} if case == "one lacks an article" else set())
        check = nntp_stat.Checker(srv.cfg(), other.cfg())
        if case == "one is away":
            other.close()
        monkeypatch.setattr(wiring, "clients", lambda env: types.SimpleNamespace(
            stat_secondary=None, stat_primary=check, archive=str(tmp_path), indexers=None, importer=None, reader=None))
        d = wiring.substitute_deps(types.SimpleNamespace(manifests="/m", tierfs_mount="/t", path_map=None), env={})
        raw = TU.nzb_of(("a.mkv (1/4)", ids, 10))
        assert d.stat_raw(raw) == "ok" and d.stat_both(raw) == both
    finally:
        other.close()


@pytest.mark.parametrize("twin", [None, "twin"])
def test_a_copy_that_cannot_be_read_is_no_wrong_piece_and_ends_the_page_start(page, twin):
    e = page
    rd = Remote(own=OSError("down"), twin=OSError("down"))
    assert e.fetch(rd, twin_remote_path=twin) is None
    workers = ops._stream_fetches()
    assert len(rd.asked) <= 2 * workers * (2 if twin else 1)  # those under way try again once, the others do not start
    assert e.fetch(Remote(own=e.data)) is None and e.store.get(ID, e.man["head_len"], 10)  # back: it is fetched


def test_the_same_page_opened_twice_is_fetched_once(page):
    import threading
    e, rd = page, Remote(own=page.data)
    two, real = threading.Event(), rd.read_range

    def slow(*a):
        two.wait(0.3)
        return real(*a)
    rd.read_range = slow
    row = {**st.get(e.db, ID), "remote_path": "own"}
    ts = [threading.Thread(target=e.store.fetch, args=(row, rd, str(e.root / "manifests"), SH.PLAY_MS, lambda: False))
          for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(rd.asked) == len({o for _, o in rd.asked}) > 1


@pytest.mark.parametrize("case", ["stopped", "no room", "no chunk list", "local already", "not fully remote"])
def test_a_page_start_that_does_not_run_reads_nothing(page, monkeypatch, case):
    e, rd = page, Remote(own=page.data)
    if case == "no room":
        monkeypatch.setattr(pagestart.livestitch, "SSD_RESERVE", 1 << 60)
    if case == "no chunk list":
        os.unlink(e.chunks)
    if case == "not fully remote":
        import json
        with open(ops.manifest_path(str(e.root / "manifests"), ID), "w") as f:
            json.dump({**e.man, "small": False}, f)
    if case == "local already":
        monkeypatch.setattr(pagestart, "START_S", 1.0)
    assert e.fetch(rd, stop=lambda: case == "stopped") is None and rd.asked == []


def test_page_starts_keep_a_limited_amount_the_oldest_goes(page, monkeypatch):
    s = page.store
    monkeypatch.setattr(pagestart, "KEEP_BYTES", 25)
    for k in range(3):
        page.now[0] += 1
        assert s._open(f"r{k}", "key", 0, 5, 10)
    assert sorted(s.files) == ["r1", "r2"] and sorted(os.listdir(s.folder)) == ["r1", "r2"]


def _lines(*urls):
    import json
    return [b"data: " + json.dumps({"LogSentNotification": {
        "message": f"[Req#1] Request: [10.0.0.9:1 (Subnet)] GET {u} (3 live) TLS"}}).encode() for u in urls]


def test_plex_says_which_page_was_opened_and_what_is_played(monkeypatch):
    import contextlib
    from tiering.offload import plex_watch
    monkeypatch.setenv("PLEX_URL", "http://plex")
    monkeypatch.setenv("PLEX_TOKEN", "t")
    got = _lines("/library/metadata/7?includeExtras=1", "/:/timeline?state=buffering&ratingKey=8&time=0",
                 "/:/timeline?ratingKey=9&key=%2Flibrary%2Fmetadata%2F9&state=playing", "/:/timeline?ratingKey=9&state=paused",
                 "/:/timeline?ratingKey=9&state=stopped", "/:/timeline?state=playing")
    monkeypatch.setattr(plex_watch.urllib.request, "urlopen", lambda *a, **k: contextlib.nullcontext(got))
    plays = []
    assert list(plex_watch.page_opens(on_play=plays.append)) == ["7"] and plays == ["8", "9"]
    assert list(plex_watch.page_opens()) == ["7"]


@pytest.fixture
def live(tmp_path, monkeypatch):
    w = SS._nights(tmp_path, monkeypatch, n=2, fully_remote=True)
    for k in (1, 2):  # 2 h each, 300 s of it: 417 MB
        w.state.rows[f"m{k}"].update(rating_key=str(k), head_len=5 * 2 ** 20, nzb_path=f"/n/{k}.nzb")
    w.wants, w.r, w.small = [], w.runner, {"m1", "m2"}
    from offload import ops as oops
    monkeypatch.setattr(oops, "is_small", lambda man, id: id in w.small)
    monkeypatch.setattr(w.r, "_want", lambda ev: w.wants.append((ev["id"], ev.get("page", False))))
    return w


def test_a_pressed_play_asks_for_the_file_once_a_minute(live):
    for _ in range(3):
        live.r._play_pressed("2")
    live.r._play_pressed("77")
    assert live.wants == [("m2", False)]
    live.clock.t += 61
    live.r._play_pressed("2")
    assert len(live.wants) == 2
    live.small.clear()  # a file with today's start: tierfs asks for it, as before
    live.r._play_pressed("1")
    assert len(live.wants) == 2


@pytest.mark.parametrize("case", ["whole", "newer page", "viewer", "wrong piece", "swap"])
def test_an_opened_page_gives_way_and_asks_for_a_rebuild_only_when_a_piece_is_wrong(live, monkeypatch, case):
    r, got = live.r, []
    r.page_top = "1" if case != "newer page" else "2"
    if case == "viewer":
        r.promote_running.add("m2")
        r.watched["m2"] = r.clock()
    if case == "swap":
        r.night_swaps.add("m1")

    def start(row, ms, stop):
        got.append((row["id"], ms, stop()))
        return 5 if case in ("wrong piece", "swap") else None
    r.deps = dataclasses.replace(r.deps, page_start=start)
    heads = []
    monkeypatch.setattr(r, "_head_start", heads.append)
    r._page_start("1")
    assert got == ([] if case in ("newer page", "viewer") else [("m1", 7200_000, False)])
    assert heads == (["m1"] if case == "wrong piece" else []) and live.wants == []


def test_every_night_the_first_minutes_are_asked_for_and_a_file_that_lacks_one_is_checked_at_once(live, monkeypatch):
    r, asked, full = live.r, [], []
    from offload import ops as oops
    monkeypatch.setattr(oops, "_read_restore_nzb", lambda p: TU.nzb_of(
        ("a.mkv", [f"{p}-{k}" for k in range(1000)], 10 ** 7)))

    def stat_ids(ids):
        asked.append(len(ids))
        gone = [i for i in ids if i == "/n/2.nzb-3"]
        return {"all": {"status": "missing" if gone else "ok", "missing_ids": gone}}
    r.deps = dataclasses.replace(r.deps, stat_ids=stat_ids, weekly=lambda db, only, lost_hook: full.append(only))
    late = r.clock() + 3600
    r._first_minutes(None, late)
    assert full == [{"m2"}] and asked == [94, 47, 47]  # 300 of 7,200 s are 42 of 1,000 articles, and 5 more
    live.small.remove("m2")  # today's head holds them
    full.clear()
    r._first_minutes(None, late)
    assert full == [] and asked[3:] == [47]
    r._first_minutes(None, r.clock())
    assert asked[4:] == []  # the night is over


def _all_lacking(w, monkeypatch, n):
    from offload import ops as oops
    for k in range(3, n + 1):
        w.state.rows[f"m{k}"] = {**w.state.rows["m2"], "id": f"m{k}", "rating_key": str(k), "nzb_path": f"/n/{k}.nzb"}
        w.small.add(f"m{k}")
    monkeypatch.setattr(oops, "_read_restore_nzb", lambda p: TU.nzb_of(("a.mkv", [f"{p}-{k}" for k in range(1000)], 10 ** 7)))
    return lambda ids: {"all": {"status": "missing", "missing_ids": list(ids)}}


@pytest.mark.parametrize("case", ["tonight", "with what is not mended yet", "cut off"])
def test_too_many_files_without_a_first_minute_get_one_alert_and_nothing_else(live, monkeypatch, case):
    r, told, full, handed = live.r, [], [], []
    stat = _all_lacking(live, monkeypatch, 5 if case == "tonight" else 2)
    r.cfg = dataclasses.replace(r.cfg, redownload_max=2)
    if case == "with what is not mended yet":
        live.state.rows["m3"] = {**live.state.rows["m2"], "id": "m3", "nzb_path": "/n/3.nzb"}
        live.small.add("m3")
        was, stat = stat, lambda ids: was([i for i in ids if "/3." not in i]) if any("/3." not in i for i in ids) \
            else {"all": {"status": "ok", "missing_ids": []}}
        r.night_swaps.add("m3")
    if case == "cut off":
        real = stat

        def stat(ids):
            live.clock.t += 1000
            return real(ids)
        monkeypatch.setattr(r.state, "list_files", lambda db, s, f=r.state.list_files: f(db, s) * 30)
    r.deps = dataclasses.replace(r.deps, stat_ids=stat, weekly=lambda db, only, lost_hook: full.append(only))
    monkeypatch.setattr(r, "_alert", lambda kind, id, **d: told.append((kind, d.get("lost"))))
    monkeypatch.setattr(r, "_hand_lost", lambda db, lost, info, page=False: handed.append(([x["id"] for x in lost], page)))
    monkeypatch.setattr(r, "_undo_lost", lambda db, lost: lost)
    monkeypatch.setattr(r, "_night_swaps", lambda db, lost, info, page=False: lost)
    r._redl = type("Rd", (), {"pending": lambda self, db: {"m9": {"needs": 1}, "m1": {"too_big": 1}}})()  # no news
    assert r._unmended(None) == r.night_swaps
    r._first_minutes(None, r.clock() + 500)
    if case == "cut off":
        assert told == [] and full == []
        return
    assert told == [("first_minutes_mass", 5 if case == "tonight" else 3)] and full == []
    r._on_lost(None, [{"id": "m1"}, {"id": "x"}], {})  # the same night's check restores none of them
    r._on_lost(None, [{"id": "m1"}], {}, page=True)  # somebody opened this one
    assert handed == [(["x"], False), (["m1"], True)]


def test_the_files_that_lack_a_first_minute_are_handed_on_together(live, monkeypatch):
    r, got = live.r, []
    r.cfg = dataclasses.replace(r.cfg, redownload_max=5)
    stat = _all_lacking(live, monkeypatch, 5)

    def weekly(db, only, lost_hook, budget_s):
        assert 0 < budget_s <= 3600
        for id in sorted(only):  # as run_weekly does with `only`: one call per file, and a last one
            lost_hook([{"id": id}], {"provider_trouble": id == "m3", "finished": True})
        lost_hook([], {"provider_trouble": False, "finished": True})
    r.deps = dataclasses.replace(r.deps, stat_ids=stat, weekly=weekly)
    monkeypatch.setattr(r, "_on_lost", lambda db, lost, info, page=False: got.append(([x["id"] for x in lost], info["provider_trouble"], page)))
    r._first_minutes(None, r.clock() + 3600)
    assert got == [(["m1", "m2", "m3", "m4", "m5"], True, False)]


def test_a_failed_look_at_the_first_minutes_does_not_cost_the_night_its_check(live, monkeypatch):
    r, ran = live.r, []

    def first(db, until):
        live.clock.t += 600
        raise OSError("x")
    monkeypatch.setattr(r, "_first_minutes", first)
    r.deps = dataclasses.replace(r.deps, weekly=lambda db, budget_s, lost_hook: ran.append(budget_s))
    t0 = live.clock.t
    r._weekly_worker()
    from offload import runner as rn
    assert ran == [min(r.cfg.check_max_h * 3600.0, rn.until_movers(t0)) - 600] and r.weekly_last == t0


def test_a_high_picture_rate_keeps_more_of_the_start():
    h2 = 7200_000
    assert ops.small_start(20 * 10 ** 9, h2) == ops.small_start(10 ** 9, None) == ops.SMALL_START
    assert ops.small_start(90 * 10 ** 9, h2) == 205 * 10 ** 6  # 100 Mbit/s


def test_a_copy_is_the_same_file_only_when_its_chunks_say_so(page):
    e, md = page, str(page.root / "manifests")
    assert ops.same_chunks(Remote(own=e.data), "own", md, ID)
    last = len(e.data) - e.man["tail_len"] - 10
    assert not ops.same_chunks(Remote(own=e.data[:last] + b"x" + e.data[last + 1:]), "own", md, ID)
    with open(e.chunks, "ab") as f:
        f.write(bytes(32))
    assert not ops.same_chunks(Remote(own=e.data), "own", md, ID)


def test_a_movie_without_a_backup_as_good_as_the_file_is_named_once(three, monkeypatch):
    e, named = three, []
    r = e.r
    r.cfg, r.deps = dataclasses.replace(r.cfg, apply=True), dataclasses.replace(r.deps, prove_backup=lambda *a: {"ok": True})
    monkeypatch.setattr(backups, "prove_some", lambda *a, **k: 0)
    monkeypatch.setattr(r, "_someone_watching", lambda *a, **k: False)
    monkeypatch.setattr(r, "_alert", lambda kind, id, **d: named.append((kind, d["rows"], d["reason"])))
    r._prove_backups(e.db)
    st.kv_set(e.db, backups.NEXT + ID, 5.0)
    r._prove_backups(e.db)  # two good ones
    _list(e, {"ok": False, "why": "fewer channels"}, None)
    r._prove_backups(e.db)  # one is not looked at yet
    assert named == []
    _list(e, {"ok": False, "why": "fewer channels"}, {"ok": False, "why": "a noticeably smaller picture"})
    st.upsert(e.db, {"id": ID, "nzb_path2": "/n/b.nzb", "title": "B"})
    st.upsert(e.db, {**st.get(e.db, ID), "id": "other", "title": "A", "lib_path": "/o", "stub_path": "/os"})
    for k in (backups.NEXT, "backups:"):
        st.kv_set(e.db, k + "other", st.kv_get(e.db, k + ID))
    r._prove_backups(e.db)
    r._prove_backups(e.db)
    (kind, n, why), = named  # one alert for both, once
    path = why.split("All names: ")[1]
    assert (kind, n) == ("no_full_backup", 2) and why.startswith("2 more movie(s), 2 in all") and len(why) - len(path) < 120
    with open(path) as f:
        assert f.read() == "A\nB\n"


def test_which_articles_hold_the_first_bytes():
    parts = [("x.part%d.rar" % k, [f"p{k}-{i}" for i in range(10)], 100) for k in (3, 1, 2)]
    raw = TU.nzb_of(*parts, ("x.par2", ["par"], 10), ("x.nfo", ["nfo"], 1))
    assert shortstart.first_ids(raw, 3000, 300) == [f"p1-{i}" for i in range(8)][:3 + 5]
    assert shortstart.first_ids(raw, 3000, 1500) == [f"p1-{i}" for i in range(10)] + [f"p2-{i}" for i in range(10)]
    old = TU.nzb_of(("x.r00", ["b"] , 100), ("x.rar", ["a"], 100))
    assert shortstart.first_ids(old, 200, 1) == ["a", "b"]
    assert shortstart.first_ids(raw, 1000, 300) == []  # a season pack: three times this file


def test_long_checks_end_before_the_movers_start():
    from datetime import datetime
    at = lambda h, m=0: datetime(2027, 1, 10, h, m).timestamp()  # noqa: E731
    assert runner.until_movers(at(23)) == 4 * 3600 and runner.until_movers(at(2, 30)) == 1800
    assert runner.until_movers(at(3)) == 24 * 3600


def test_the_setting_takes_the_place_of_the_short_start():
    c = runner.Config.from_env({"TIERING_DB": "/x", "TIERING_SHORT_START_S": "300", "TIERING_FULLY_REMOTE": "1"})
    assert c.fully_remote and c.short_start_s == 0.0
    c = runner.Config.from_env({"TIERING_DB": "/x", "TIERING_SHORT_START_S": "300"})
    assert not c.fully_remote and c.short_start_s == 300.0
