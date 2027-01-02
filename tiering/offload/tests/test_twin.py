"""The twin: a second upload of the same bytes, found at qualify, that a promote reads
when the first copy fails, checked every week."""

import contextlib
import os
import sqlite3
import threading
import types

import pytest

from fakes_intake import make_nzb
from tiering.offload import altmount as am
from tiering.offload import backups as wbk
from tiering.offload import newznab as nz
from tiering.offload import ops
from tiering.offload import qualify as q
from tiering.offload import state as st
from tiering.offload.tests.test_ops import ID, MIB, Env, FakeReader
from tiering.offload.tests.test_qualify import REL, World
from tiering.offload.tests.test_weekly import Env as WeeklyEnv

PRIMARY, TWIN = "/r/Movie.mkv", "/r2/Movie.mkv"
CS = 4 * MIB


class Copies(FakeReader):
    """The upload at PRIMARY and its twin at TWIN, both env.data unless told otherwise."""

    def __init__(self, data, dead=(), corrupt=None, hold=None):
        super().__init__(data)
        self.dead = set(dead)  # copies that answer with errors
        self.corrupt = dict(corrupt or {})  # copy -> offset of a flipped byte
        self.hold = dict(hold or {})  # (copy, offset) -> an Event the read waits on
        self.by = []
        self.lock = threading.Lock()

    def read_range(self, remote_path, offset, length):
        with self.lock:
            self.by.append((remote_path, offset))
        ev = self.hold.get((remote_path, offset))
        if ev is not None:
            ev.wait(10)
        if remote_path in self.dead:
            raise ConnectionError("upload gone")
        b = bytearray(self.data[offset:offset + length])
        c = self.corrupt.get(remote_path)
        if c is not None and offset <= c < offset + length:
            b[c - offset] ^= 0xFF
        return bytes(b)

    def asked(self, path):
        return [o for p, o in self.by if p == path]


def twin_env(tmp_path, size=50 * MIB):
    env = Env(tmp_path, size=size)
    assert env.offload().ok
    st.set_state(env.db, ID, "offloaded", twin_remote_path=TWIN)
    return env, st.get(env.db, ID)["head_len"]


# ---- the promote

def test_a_dead_upload_is_promoted_from_the_twin(tmp_path):
    env, head = twin_env(tmp_path)
    reader = Copies(env.data, dead={PRIMARY})
    r = env.promote(reader)
    assert r.ok and r.state == "whole"
    assert env.read_lib() == env.data
    # the first chunk found the upload dead; every chunk after it went to the twin first
    assert reader.asked(PRIMARY) == [head]
    assert reader.asked(TWIN) == [head, head + CS]


def test_bad_bytes_on_the_upload_are_read_from_the_twin(tmp_path):
    env, head = twin_env(tmp_path)
    reader = Copies(env.data, corrupt={PRIMARY: head + CS + 9})
    r = env.promote(reader)
    assert r.ok and r.state == "whole"
    assert env.read_lib() == env.data
    assert reader.asked(PRIMARY) == [head, head + CS, head + CS]  # a mismatch is asked twice
    assert reader.asked(TWIN) == [head + CS]


def test_both_copies_dead_stays_resumable(tmp_path):
    env, head = twin_env(tmp_path)
    r = env.promote(Copies(env.data, dead={PRIMARY, TWIN}))
    assert not r.ok and r.state == "promoting"
    assert env.promote().ok  # the remote is back


def test_both_copies_bad_at_one_offset_fails_the_row(tmp_path):
    env, head = twin_env(tmp_path)
    bad = head + 3
    r = env.promote(Copies(env.data, corrupt={PRIMARY: bad, TWIN: bad}))
    assert r.state == "failed"
    assert st.get(env.db, ID)["state"] == "failed"


def test_a_slow_chunk_is_asked_of_the_twin_while_someone_watches(tmp_path, monkeypatch):
    monkeypatch.setenv("TIERING_PROMOTE_HEDGE_S", "0.3")
    env, head = twin_env(tmp_path, size=300 * MIB)
    slow = head + 3 * CS
    stuck = threading.Event()
    reader = Copies(env.data, hold={(PRIMARY, slow): stuck})
    try:
        r = env.promote(reader, urgent=lambda: True)
        assert r.ok and r.state == "whole"
        assert not stuck.is_set()  # finished without the stuck read
        assert slow in reader.asked(TWIN)
        # a hedge, not a switch: every chunk the twin was asked for was asked of the upload
        # first (a busy machine may make another chunk slow enough too)
        assert set(reader.asked(TWIN)) <= set(reader.asked(PRIMARY))
        assert env.read_lib() == env.data
    finally:
        stuck.set()


def test_nobody_watching_means_no_hedge(tmp_path, monkeypatch):
    monkeypatch.setenv("TIERING_PROMOTE_HEDGE_S", "0.05")
    env, head = twin_env(tmp_path)
    late = threading.Event()
    threading.Timer(0.4, late.set).start()
    reader = Copies(env.data, hold={(PRIMARY, head): late})
    r = env.promote(reader, urgent=lambda: False)
    assert r.ok and reader.asked(TWIN) == []


def test_without_a_twin_a_slow_chunk_just_waits(tmp_path, monkeypatch):
    monkeypatch.setenv("TIERING_PROMOTE_HEDGE_S", "0.05")
    env = Env(tmp_path)
    assert env.offload().ok
    head = st.get(env.db, ID)["head_len"]
    late = threading.Event()
    threading.Timer(0.3, late.set).start()
    reader = Copies(env.data, hold={(PRIMARY, head): late})
    r = env.promote(reader, urgent=lambda: True)
    assert r.ok and reader.asked(PRIMARY).count(head) == 1


def test_the_switch_waits_switch_s_on_the_upload_before_the_twin(tmp_path, monkeypatch):
    """With a twin behind it the upload gets TIERING_PROMOTE_SWITCH_S of retries, not
    the whole retry budget."""
    monkeypatch.setenv("TIERING_PROMOTE_RETRY_S", "600")
    monkeypatch.setenv("TIERING_PROMOTE_SWITCH_S", "3")
    clock, slept = [0.0], []
    monkeypatch.setattr(ops, "_mono", lambda: clock[0])

    def sleep(d):
        slept.append(d)
        clock[0] += d

    monkeypatch.setattr(ops, "_sleep", sleep)
    env, head = twin_env(tmp_path)
    reader = Copies(env.data, dead={PRIMARY})
    assert env.promote(reader).ok
    assert sum(slept) <= 3 and reader.asked(PRIMARY).count(head) >= 2


def test_sources():
    s = ops._Sources(["/a", None, "/b", "/a", ""])
    assert len(s) == 2 and s.order() == ["/a", "/b"] and s.order(True) == ["/b", "/a"]
    assert s.demote("/a") and s.order() == ["/b", "/a"]
    assert not s.demote("/a")  # already last
    assert not ops._Sources(["/a"]).demote("/a")


def test_three_copies_and_the_last_one_serves_what_the_others_lack(tmp_path):
    env, head = twin_env(tmp_path)
    st.set_state(env.db, ID, "offloaded", twin2_remote_path="/r3/Movie.mkv")
    reader = Copies(env.data, dead={PRIMARY}, corrupt={TWIN: head + CS + 9})
    r = env.promote(reader)
    assert r.ok and r.state == "whole" and env.read_lib() == env.data
    assert reader.asked("/r3/Movie.mkv") == [head + CS]  # asked only for the piece neither other copy has


def test_a_test_loss_of_its_own_upload_leaves_the_twins_alone():
    from tiering.offload.runner import _ZeroRanges
    rd = _ZeroRanges(Copies(b"abcdef"), [(1, 3)], "/own")
    assert rd.read_range("/own", 0, 6) == b"a\0\0def" and rd.read_range("/twin", 0, 6) == b"abcdef"


# ---- qualify

def left(used=0):
    """The NZB downloads the top-ups' day limit leaves."""
    return 500


def add_twin(w, tag, **lack):
    """One more identical upload in the world; lack: an article one provider does not have."""
    ids = [f"{tag}{i}@t" for i in range(8)]
    nzb = make_nzb(ids, name=tag, seg_bytes=len(w.content) * 21 // 20 // len(ids) + 1)
    w.nz.releases[tag] = {"title": REL, "nzb": nzb}
    w.am.storage_by_nzb[nzb] = f"/mnt/am/movies/{REL}-{tag}"
    w.dav.files[f"/movies/{REL}-{tag}/{REL}.mkv"] = w.content
    w.prim.ids.update(ids)
    w.sec.ids.update(ids[1:] if lack else ids)


def test_a_file_that_needs_two_twins_gets_both(tw):
    w = tw()
    add_twin(w, "third")
    r = w.run({**w.row, "need_twins": left})
    assert r.ok
    got = st.twins(r.fields)
    assert {p for p, _ in got} == {f"/movies/{REL}-twin/{REL}.mkv", f"/movies/{REL}-third/{REL}.mkv"}
    assert len({r.fields["nzb_path"], *(n for _, n in got)}) == 3 and all(os.path.exists(n) for _, n in got)
    assert "twin2_remote_path" in w.run().fields and w.run().fields["twin2_remote_path"] is None  # any other file: one


def test_a_file_that_needs_two_twins_stays_without_them_and_is_not_read(tw, monkeypatch):
    w = tw()
    add_twin(w, "third", lack=True)  # whole on one provider only
    dropped = []
    monkeypatch.setattr(q, "_drop_import", lambda imp, path, uses: dropped.append(path))
    r = w.run({**w.row, "need_twins": left})
    assert r.reasons == ["few_identical_copies"] and r.steps["copies"]["found"] == 1 and r.read_bytes == 0
    assert f"/movies/{REL}-twin/{REL}.mkv" in dropped


@pytest.mark.parametrize("trouble", ["stat", "spot", "budget", "limit", "wait", "fetch", "altmount", "suspect", "partial"])
def test_trouble_while_looking_is_not_too_few_twins(tw, monkeypatch, trouble):
    w, row = tw(), {"need_twins": left}
    real = nz.NewznabClient.fetch_nzb_ids

    def no_nzb(self, rel):
        ids, raw = real(self, rel)
        if "tw0@t" in ids:
            raise nz.NzbWait("later") if trouble == "wait" else nz.ItemFailed("503")
        return ids, raw
    if trouble == "stat":
        monkeypatch.setattr(q, "_stat_ok", lambda raw, providers, *a: None if providers[0][0] == "each" else True)
    elif trouble == "spot":
        monkeypatch.setattr(q, "spot_check", lambda raw, cfgs, pool=False, size=None: 1 / 0)
    elif trouble == "budget":
        row["need_twins"] = lambda used=0: 0
    elif trouble == "limit":  # one download left, and a second listing behind it
        add_twin(w, "third")
        row["need_twins"] = lambda used=0: 1
    elif trouble in ("wait", "fetch"):
        monkeypatch.setattr(nz.NewznabClient, "fetch_nzb_ids", no_nzb)
    elif trouble == "altmount":
        importer = am.ImportClient.import_nzb
        monkeypatch.setattr(am.ImportClient, "import_nzb", lambda self, raw, *a, **k: importer(self, raw, *a, **k)
                            if b"tw0@t" not in raw else (_ for _ in ()).throw(am.AltMountError("down")))
    elif trouble == "suspect":  # AltMount alone refuses an upload our checks passed
        importer = am.ImportClient.import_nzb
        monkeypatch.setattr(am.ImportClient, "import_nzb", lambda self, raw, *a, **k: importer(self, raw, *a, **k)
                            if b"tw0@t" not in raw else (_ for _ in ()).throw(am.ImportFailed("failed")))
    else:
        monkeypatch.setattr(nz.SearchResult, "partial", True, raising=False)
    r = w.run({**w.row, **row})
    assert r.reasons == ["copies_unsure"], (r.reasons, r.steps.get("copies"))
    assert bool(r.steps["copies"].get("upload")) == (trouble == "suspect")  # doubted when the night is over, as our own would be


def test_an_nzb_the_store_has_costs_nothing_and_a_struck_or_taken_one_is_final(tmp_path, monkeypatch):
    lib = tmp_path / "a.mkv"
    lib.write_bytes(b"x")
    rels = [types.SimpleNamespace(link=str(k), title="a", fallback=False) for k in range(4)]
    raws = {str(k): make_nzb([f"{k}@t"]) for k in range(4)}
    struck = []
    ix = types.SimpleNamespace(grabs=0, is_bad=lambda rel: rel.guid in struck)

    def fetch(rel):
        if rel.link == "3":
            raise nz.NzbTaken("taken")
        ix.grabs += rel.link == "2"  # the first two are stored
        return frozenset([rel.link + "@t"]), raws[rel.link]
    ix.fetch_nzb_ids = fetch
    monkeypatch.setattr(q, "_find_exact", lambda *a: rels)
    monkeypatch.setattr(q, "nzb_problem", lambda raw, size: "")
    looked, unsure = [], {}

    def find(grabs):
        looked.clear()
        unsure.clear()
        return q.find_twins(None, "a", frozenset(), str(lib), indexers=ix, importer=None, reader=None, grabs=grabs,
                            verify=lambda raw: looked.append(raw) or False, unsure=unsure)
    find(1)
    assert looked == [raws["0"], raws["1"], raws["2"]] and unsure  # the last one is for the next night
    find(2)
    assert len(looked) == 3 and not unsure  # the taken one never comes: a final answer
    struck.append(q._content_rel(q.content_key(raws["0"])).guid)
    find(2)
    assert looked == [raws["1"], raws["2"]]


def test_one_provider_alone_cannot_call_a_copy_whole_on_both(tmp_path, monkeypatch):
    monkeypatch.setattr(q, "spot_check", lambda raw, cfgs, pool=False, size=None: "")
    one = types.SimpleNamespace(cfgs=("a",), whole_on_each=lambda p: True)
    raw = make_nzb(["a@t", "b@t"])
    assert q.whole_copy(raw, [one], str(tmp_path)) is None and q.whole_copy(raw, [one, one], str(tmp_path)) is True


def test_a_twin_with_a_damaged_article_is_none(tw, monkeypatch):
    w = tw()
    add_twin(w, "third")
    monkeypatch.setattr(q, "spot_check", lambda raw, cfgs, pool=False, size=None: "an article is damaged" if b"third0@t" in raw else "")
    used, sizes, gap = [], [], q.nzb_gap
    monkeypatch.setattr(q, "nzb_gap", lambda raw, size: sizes.append(size) or gap(raw, size))
    size = os.path.getsize(w.row["lib_path"])
    r = w.run({**w.row, "size": size, "need_twins": lambda n=0: used.append(n) or 500})
    assert r.reasons == ["few_identical_copies"] and r.steps["copies"]["found"] == 1
    assert used == [0, 2]  # asked for what is left, then told of the two downloads
    assert sizes == [size] * 3  # ours and the two: the very same film
    monkeypatch.setattr(q, "spot_check", lambda raw, cfgs, pool=False, size=None: "an article is damaged" if b"tw0@t" in raw or b"third0@t" in raw else "")
    r = w.run()
    assert r.ok and not st.twins(r.fields)  # any other file's twin is sampled too, its providers as one pool
    monkeypatch.setattr(q, "spot_check", lambda raw, cfgs, pool=False, size=None: "" if pool else "a provider lacks an article it says it has")
    assert len(st.twins(w.run().fields)) == 1


def twin_world(tmp_path, content=None, live=True, same_ids=False):
    w = World(tmp_path)
    ids = [f"s{i}@t" for i in range(40)] if same_ids else [f"tw{i}@t" for i in range(8)]
    nzb = make_nzb(ids, name="twin", seg_bytes=len(w.content) * 21 // 20 // len(ids) + 1)
    w.nz.releases["twin"] = {"title": REL, "nzb": nzb}
    w.am.storage_by_nzb[nzb] = f"/mnt/am/movies/{REL}-twin"
    w.dav.files[f"/movies/{REL}-twin/{REL}.mkv"] = w.content if content is None else content
    if live:
        w.prim.ids.update(ids)
        w.sec.ids.update(ids)
    return w


@pytest.fixture
def tw(tmp_path, monkeypatch):
    made = []
    monkeypatch.setattr(q, "spot_check", lambda raw, cfgs, pool=False, size=None: "")  # the fake providers answer STAT alone

    def make(**kw):
        made.append(twin_world(tmp_path, **kw))
        return made[-1]

    yield make
    for w in made:
        w.close()


def test_qualify_keeps_a_twin_with_the_same_bytes(tw):
    w = tw()
    r = w.run()
    assert r.ok and r.steps["twin"] == {"ok": True, "found": True}
    f = r.fields
    assert f["twin_remote_path"] == f"/movies/{REL}-twin/{REL}.mkv"
    assert os.path.exists(f["twin_nzb_path"]) and f["twin_nzb_path"] != f["nzb_path"]
    assert len(w.am.uploads) == 2
    assert w.nz.gets.count("exact") == 1  # our own listing is not grabbed again


def test_qualify_drops_a_twin_with_other_bytes(tw):
    w = tw()
    w.dav.files[f"/movies/{REL}-twin/{REL}.mkv"] = bytes([w.content[0] ^ 1]) + w.content[1:]
    r = w.run()
    assert r.ok and r.fields["twin_remote_path"] is None and r.fields["twin_nzb_path"] is None


def test_qualify_drops_a_twin_of_another_size(tw):
    w = tw()
    w.dav.files[f"/movies/{REL}-twin/{REL}.mkv"] = w.content + b"x"
    r = w.run()
    assert r.ok and r.fields["twin_remote_path"] is None


def test_qualify_never_imports_a_twin_with_missing_articles(tw):
    w = tw(live=False)
    r = w.run()
    assert r.ok and r.fields["twin_remote_path"] is None
    assert len(w.am.uploads) == 1  # only our own upload


def test_the_same_upload_listed_twice_is_no_twin(tw):
    w = tw(same_ids=True)
    r = w.run()
    assert r.ok and r.fields["twin_remote_path"] is None
    assert len(w.am.uploads) == 1


def test_a_twin_whose_articles_cannot_be_checked_is_passed_over(tmp_path):
    """verify raised (its temp file could not be made) before `path` was bound: an UnboundLocalError left the
    qualify and ended the demote worker."""
    class Ix:
        def fetch_nzb_ids(self, rel):
            return frozenset(["tw@t"]), make_nzb(["tw@t"], seg_bytes=1040)

    def verify(raw):
        raise OSError("no space left")
    lib = tmp_path / "lib.mkv"
    lib.write_bytes(b"x" * 1000)
    listed = nz.Release(REL, "t", 1040, "i", 1080, "l")
    assert q.find_twin([listed], REL, frozenset(), str(lib), indexers=Ix(), importer=None,
                       reader=None, verify=verify) is None


def test_a_twin_that_cannot_be_archived_leaves_no_import(tw, monkeypatch):
    """Its NZB could not be written, so no row names it: the import stayed in AltMount for good."""
    w = tw()
    find, archive, found = q.find_twin, q.archive_nzb, []

    def twin(*a, **k):
        found.append(find(*a, **k))
        return found[0]

    def late(raw, d, name):
        if found:
            raise OSError("no space left")
        return archive(raw, d, name)
    monkeypatch.setattr(q, "find_twin", twin)
    monkeypatch.setattr(q, "archive_nzb", late)
    r = w.run()
    assert r.ok and found[0] and r.fields["twin_remote_path"] is None
    assert len(w.am.uploads) == 2 and len(w.am.deleted) == 1


def test_a_restore_nzb_that_cannot_be_read_back_is_a_fail_not_a_crash(tw, monkeypatch):
    w = tw()

    def unreadable(path):
        raise OSError("input/output error")
    monkeypatch.setattr(q, "read_archived", unreadable)
    r = w.run()
    assert r.reasons == ["restore_check_failed"] and r.steps["restore"]["error"] == "OSError"
    assert len(w.am.deleted) == 1  # refused: its own import is dropped


def test_an_exception_out_of_qualify_leaves_no_import(tw, monkeypatch):
    w = tw()

    def broken(*a, **k):
        raise RuntimeError("a bug")
    monkeypatch.setattr(q, "find_twin", broken)
    with pytest.raises(RuntimeError):
        w.run()
    assert len(w.am.uploads) == 1 and len(w.am.deleted) == 1


def test_same_samples_covers_both_ends(tmp_path):
    data = bytearray(os.urandom(5 * MIB))
    lib = tmp_path / "f"
    lib.write_bytes(bytes(data))

    class R:
        def __init__(self, b):
            self.b = b

        def read_range(self, p, off, n):
            return bytes(self.b[off:off + n])

    assert q._same_samples(R(bytes(data)), "/x", str(lib), len(data))
    for at in (0, len(data) - 1):
        other = bytearray(data)
        other[at] ^= 1
        assert not q._same_samples(R(bytes(other)), "/x", str(lib), len(data))


# ---- weekly

def test_weekly_keeps_a_live_twin_and_drops_a_dead_one(tmp_path):
    from tiering.offload import newznab as nz
    e = WeeklyEnv(tmp_path, ["Alpha", "Bravo"])
    try:
        arch = str(tmp_path / "arch")
        live = [f"twA{i}@t" for i in range(4)]
        dead = [f"twB{i}@t" for i in range(4)]
        e.prim.ids.update(live + dead)
        e.sec.ids.update(live + dead[:3])  # one article of Bravo's twin is gone
        rows = e.state.rows
        a, b = f"{0:016x}", f"{1:016x}"
        rows[a].update(twin_nzb_path=nz.archive_nzb(make_nzb(live), arch, "Alpha twin"),
                       twin_remote_path="/a2.mkv")
        rows[b].update(twin_nzb_path=nz.archive_nzb(make_nzb(dead), arch, "Bravo twin"),
                       twin_remote_path="/b2.mkv")
        promote = e.run()
        assert promote == []  # a lost twin alone promotes nothing
        assert rows[a]["twin_remote_path"] == "/a2.mkv"
        assert rows[b]["twin_remote_path"] is None and rows[b]["twin_nzb_path"] is None
        assert (b, "twin_lost", {}) in e.state.events
        assert "Files with a twin (a second upload of the same bytes): 1; twins lost this run: 1." in e.text()
    finally:
        e.close()


def test_weekly_moves_the_second_twin_up_when_the_first_is_dead(tmp_path):
    e = WeeklyEnv(tmp_path, ["Alpha"])
    try:
        live = [f"tw{i}@t" for i in range(4)]
        e.prim.ids.update(live)
        e.sec.ids.update(live)
        row = e.state.rows[f"{0:016x}"]
        nzb = nz.archive_nzb(make_nzb(live), str(tmp_path / "arch"), "Alpha twin")
        e.state.kv_set(None, wbk.NEXT + row["id"], 9e12)
        row.update(twin_nzb_path=str(tmp_path / "nope.nzb.gz"), twin_remote_path="/a2.mkv",
                   twin2_nzb_path=nzb, twin2_remote_path="/a3.mkv")
        e.run()
        assert st.twins(row) == [("/a3.mkv", nzb)] and row["twin2_nzb_path"] is None
        assert (e.state.kv_get(None, wbk.NEXT + row["id"]) or 0) < 9e12  # another is searched tonight
    finally:
        e.close()


def test_weekly_drops_a_twin_whose_nzb_file_is_gone(tmp_path):
    e = WeeklyEnv(tmp_path, ["Alpha"])
    try:
        row = e.state.rows[f"{0:016x}"]
        row.update(twin_nzb_path=str(tmp_path / "nope.nzb.gz"), twin_remote_path="/a2.mkv")
        e.run()
        assert row["twin_remote_path"] is None
    finally:
        e.close()


# ---- state

def test_an_older_database_gets_the_twin_columns(tmp_path):
    p = tmp_path / "old.db"
    old = st._SCHEMA.replace("    twin_nzb_path TEXT,\n", "").replace("    twin_remote_path TEXT,\n", "") \
        .replace("    twin2_nzb_path TEXT,\n", "").replace("    twin2_remote_path TEXT,\n", "")
    db = sqlite3.connect(p)
    db.executescript(old)
    db.close()
    db = st.open_db(p)
    cols = {r[1] for r in db.execute("PRAGMA table_info(files)")}
    assert set(st.TWIN_COLUMNS) <= cols


def test_a_start_clears_a_second_twin_an_older_version_left_behind(tmp_path):
    db = st.open_db(tmp_path / "t.db")
    one, two, again = ("/r2", "n2"), ("/r3", "n3"), ("/r4", "n3")
    rows = {"good": ("s", [one, two]), "new file": ("old", [one, two]), "first dropped": ("s", [(None, None), two]),
            "second found again": ("s", [again, two]), "new file, first dropped": ("old", [(None, None), two])}
    for id, (mark, tw) in rows.items():
        st.upsert(db, {"id": id, "state": "offloaded", "sha256": "s", **st.twin_fields(tw)})
        st.kv_set(db, wbk.BY_TWINS + id, mark)
    assert wbk.clear_stale_twins(db) == 4
    assert [st.twins(st.get(db, i)) for i in rows] == [[one, two], [one], [two], [again], []]
    assert wbk.clear_stale_twins(db) == 0


def test_the_twins_and_the_top_ups_share_one_day_limit(tmp_path):
    db = st.open_db(tmp_path / "t.db")
    st.kv_set(db, wbk.GRABBED, [1000.0, 498])
    assert wbk.grabs_left(db, now=2000.0) == 2 and wbk.grabs_left(db, 2, now=2000.0) == 0
    assert st.kv_get(db, wbk.GRABBED) == [1000.0, 500]
    st.kv_set(db, wbk.GRABBED, [1000.0, 0])
    assert wbk.grabs_left(db, now=1000.0 + 86400) == 500
    st.kv_set(db, wbk.GRABBED, [1000.0, 0])  # that question began a new day; back to the one that runs
    st.upsert(db, {"id": "a", "state": "offloaded", "sha256": "s", "nzb_path": "n"})
    st.kv_set(db, wbk.BY_TWINS + "a", "s")
    counts = []

    def search(*a):  # the top-up takes three while an offload takes two
        for _ in range(3):
            counts[0](True)
        wbk.grabs_left(db, 2, now=2000.0)
        return {}
    assert wbk.fill(db, [st.get(db, "a")], search=search, archive=None, counted=lambda count: counts.append(count) or contextlib.nullcontext(), now=2000.0, day=(1000, 1000)) == 1
    assert st.kv_get(db, wbk.GRABBED) == [1000.0, 5]


def test_two_twins_of_one_release_get_names_of_their_own_and_a_path_the_row_holds_is_no_reason_to_skip(tmp_path, monkeypatch):
    """The row's own paths are in `uses_path` too: the same file qualified again must get its twin again."""
    lib = tmp_path / "lib.mkv"
    lib.write_bytes(b"x" * 1000)
    rels = [types.SimpleNamespace(link=str(k), title="a", fallback=False) for k in range(2)]
    raws = {str(k): make_nzb([f"{k}@t"]) for k in range(2)}
    ix = types.SimpleNamespace(grabs=0, is_bad=lambda rel: False, fetch_nzb_ids=lambda rel: (frozenset([rel.link + "@t"]), raws[rel.link]))
    monkeypatch.setattr(q, "_find_exact", lambda *a: rels)
    monkeypatch.setattr(q, "nzb_problem", lambda raw, size: "")
    names = []
    imp = types.SimpleNamespace(import_nzb=lambda raw, name, want_size=None: names.append(name) or f"/p/{name}")
    got = q.find_twins(None, "Rel", frozenset(), str(lib), indexers=ix, importer=imp, reader=types.SimpleNamespace(size=lambda p: 1000),
                       grabs=5, verify=lambda raw: True, unsure={}, uses_path=lambda p: True, same=lambda p: True, want=2)
    assert len(got) == 2 and len(set(names)) == 2 and all(n.startswith("Rel.twin-") for n in names)
