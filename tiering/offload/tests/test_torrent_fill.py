"""The torrent copy in the fill: started at the first chunk no Usenet copy has, then read like a
twin while it will bring a chunk before the viewer reaches it (ops._fill_middle `torrent`)."""

import collections
import errno
import os
import re
import threading
import time
import types

import pytest

from tiering.offload import ops
from tiering.offload import state as st
from tiering.offload.tests.test_ops import ID, MIB, Env, FakeReader

PRIMARY, TPATH = "/r/Movie.mkv", "torrent:abc"
CS = 4 * MIB


class NotYet(OSError):
    not_yet = True

    def __init__(self):
        super().__init__(errno.EAGAIN, "not yet")


class Hook:
    path = TPATH

    def __init__(self, live=True, eta=0.0, fail_start=False, complete=False, mute=0):
        self.live, self.eta_s, self.fail_start, self.complete = live, eta, fail_start, complete
        self.mute = mute  # its first `mute` eta() calls: still starting, no answer from Deluge
        self.boot = mute > 0
        self.have = None

    def start(self, have, stub):
        if self.fail_start:
            raise RuntimeError("deluge down")
        self.have = have

    def alive(self):
        return self.live and self.have is not None

    def starting(self):
        return self.boot

    def eta(self, off, n):
        if self.mute > 0:
            self.mute -= 1
            return None
        self.boot = False
        if off == 0 and n > CS:  # the whole file: every piece in?
            return 0.0 if self.complete else None
        return self.eta_s


class World(FakeReader):
    """The upload answers zeros inside [lo, hi) (its articles gone); the torrent has a chunk after
    `polls` reads of it once started, and is never asked before."""

    def __init__(self, data, lo, hi, hook, polls=2, torrent_bad=False):
        super().__init__(data)
        self.lo, self.hi, self.hook, self.polls, self.bad = lo, hi, hook, polls, torrent_bad
        self.by, self.n = [], {}
        self.lock = threading.Lock()

    def read_range(self, remote_path, offset, length):
        with self.lock:
            self.by.append((remote_path, offset))
        b = bytearray(self.data[offset:offset + length])
        if remote_path == TPATH:
            assert self.hook.have is not None, "torrent read before it was started"
            with self.lock:
                self.n[offset] = self.n.get(offset, 0) + 1
                if self.n[offset] <= self.polls:
                    raise NotYet()
            if self.bad:
                b[0] ^= 0xFF
            return bytes(b)
        if offset < self.hi and offset + length > self.lo:
            for i in range(max(offset, self.lo), min(offset + length, self.hi)):
                b[i - offset] = 0
        return bytes(b)

    def asked(self, path):
        return [o for p, o in self.by if p == path]


@pytest.fixture(autouse=True)
def quick_torrent(monkeypatch):
    monkeypatch.setenv("TIERING_TORRENT_WAIT_S", "0.1")  # one read per fetch: NotYet comes back at once


def world(tmp_path, **kw):
    env = Env(tmp_path, size=60 * MIB)
    assert env.offload().ok
    head = st.get(env.db, ID)["head_len"]
    lo, hi = head + 2 * CS, head + 4 * CS
    hook = Hook(**{k: kw.pop(k) for k in ("live", "eta", "fail_start", "complete", "mute") if k in kw})
    return env, head, lo, hi, hook, World(env.data, lo, hi, hook, **kw)


def test_a_lost_stretch_nobody_watches_comes_from_the_torrent(tmp_path):
    env, head, lo, hi, hook, rd = world(tmp_path)
    r = env.promote(rd, torrent=hook, urgent=lambda: False)
    assert r.ok and r.state == "whole"
    assert env.read_lib() == env.data
    assert set(rd.asked(TPATH)) == {lo, lo + CS}  # only the lost chunks
    size = len(env.data)
    assert (0, head) in hook.have and any(b == size for _, b in hook.have)  # head and tail are never downloaded
    assert (head, head + CS) in hook.have  # nor a chunk the fill already has


def test_a_viewer_far_enough_waits_for_the_torrent(tmp_path):
    env, head, lo, hi, hook, rd = world(tmp_path, eta=1.0)
    r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: head)
    assert r.ok and env.read_lib() == env.data


def test_with_no_rebuild_a_slow_torrent_is_still_waited_for(tmp_path):
    # no live stitch here: the torrent is the one copy left, so the fill waits rather than fail the row
    env, head, lo, hi, hook, rd = world(tmp_path, eta=10_000.0)
    r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: lo)
    assert r.ok and env.read_lib() == env.data


def test_a_torrent_too_slow_for_the_viewer_leaves_the_chunk_to_the_rebuild(tmp_path):
    from tiering.offload.tests.test_livestitch import FakeRescue
    env, head, lo, hi, hook, rd = world(tmp_path, eta=10_000.0)
    rd.hi = lo + CS  # one lost chunk: what a FakeRescue rebuilds
    fake = FakeRescue()
    r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: lo, rescue=fake)
    assert r.ok and fake.taken == (lo - head) // CS
    assert hook.have is not None  # it was started: it goes on for the repair


def test_a_torrent_whose_client_has_not_answered_yet_is_given_a_moment(tmp_path):
    # smoke 2210 (12-19): the hook's connect held Deluge's socket, the fill read no status, and a
    # chunk of a seeding torrent went to a rebuild that then failed the row
    from tiering.offload.tests.test_livestitch import FakeRescue
    env, head, lo, hi, hook, rd = world(tmp_path, mute=1)
    rd.hi = lo + CS
    fake = FakeRescue()
    r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: lo, rescue=fake)
    assert r.ok and env.read_lib() == env.data
    assert fake.taken is None


@pytest.mark.parametrize("late", [False, True])
def test_a_rebuild_that_gives_up_hands_its_stretch_to_the_torrent(tmp_path, late):
    # late: it gave up after its rebuilt chunk was written and listed: the original bytes replace them
    import shutil
    from tiering.offload import livestitch as ls
    from tiering.offload.tests.test_livestitch import FakeRescue

    class Gives(FakeRescue):
        def abandon(self):
            shutil.rmtree(ls.work_dir(self.stub, ID), ignore_errors=True)  # the record goes, as revert() does
            return super().abandon()

    env, head, lo, hi, hook, rd = world(tmp_path, eta=10_000.0)
    rd.hi = lo + CS
    fake = Gives(err=not late, late=late)
    r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: lo, rescue=fake)
    assert r.ok and r.state == "whole", r
    assert fake.abandoned and env.read_lib() == env.data


def test_a_complete_torrent_is_read_before_the_usenet_copies(tmp_path):
    env, head, lo, hi, hook, rd = world(tmp_path, complete=True, polls=0)
    rd.lo, rd.hi = head, head + CS  # the first chunk is lost; the ones after it are on Usenet
    r = env.promote(rd, torrent=hook, urgent=lambda: False)
    assert r.ok and env.read_lib() == env.data
    assert head + CS in rd.asked(TPATH) and head + CS not in rd.asked(PRIMARY)


@pytest.mark.parametrize("kw", [{"live": False}, {"fail_start": True}])
def test_a_dead_or_unstartable_torrent_changes_nothing(tmp_path, kw):
    env, head, lo, hi, hook, rd = world(tmp_path, **kw)
    r = env.promote(rd, torrent=hook, urgent=lambda: False)
    assert not r.ok and r.state == "failed"


def test_without_a_lost_chunk_the_torrent_is_never_started(tmp_path):
    env, head, lo, hi, hook, rd = world(tmp_path)
    rd.lo = rd.hi = 0
    assert env.promote(rd, torrent=hook).ok
    assert hook.have is None and rd.asked(TPATH) == []


def test_a_torrent_with_other_bytes_is_read_once_per_chunk(tmp_path):
    env, head, lo, hi, hook, rd = world(tmp_path, polls=0, torrent_bad=True)
    r = env.promote(rd, torrent=hook, urgent=lambda: False)
    assert not r.ok and r.state == "failed"
    reads = collections.Counter(rd.asked(TPATH))
    assert reads and max(reads.values()) <= 2, reads  # one look after Usenet, one alone; then it is dropped
    assert sum(reads.values()) <= 3, reads


def test_fetch_chunk_raises_the_mismatch_not_the_torrents_not_yet(tmp_path):
    data = bytes(range(256)) * (CS // 256)
    hook = Hook()
    hook.have = []
    rd = World(data, 0, CS, hook, polls=99)  # the upload holds zeros there
    src = ops._Sources([PRIMARY, TPATH])
    import blake3
    with pytest.raises(ops.ChunkMismatch):
        ops._fetch_chunk(rd, src, 0, CS, blake3.blake3(data).digest(), 5.0)
    assert rd.asked(TPATH) == [0]


def test_the_torrent_stays_after_the_usenet_copies():
    src = ops._Sources([PRIMARY, "/r2/Movie.mkv"])
    src.add(TPATH)
    assert src.demote(PRIMARY) and src.order() == ["/r2/Movie.mkv", PRIMARY, TPATH]
    assert src.order(other_first=True) == [PRIMARY, "/r2/Movie.mkv", TPATH]
    assert len(src) == 2  # no hedge to the torrent


def test_a_fetch_error_keeps_the_usenet_error_and_all_its_time(monkeypatch):
    clock, slept = [0.0], []
    monkeypatch.setattr(ops, "_mono", lambda: clock[0])
    monkeypatch.setattr(ops, "_sleep", lambda d: (slept.append(d), clock.__setitem__(0, clock[0] + d)))

    class Down(FakeReader):
        def read_range(self, path, off, n):
            if path == TPATH:
                raise NotYet()
            raise ConnectionError("provider down")

    src = ops._Sources([PRIMARY])
    src.add(TPATH)
    with pytest.raises(ConnectionError):
        ops._fetch_chunk(Down(b"\0" * CS), src, 0, CS, b"x" * 32, 100.0)
    assert sum(slept) > 50  # the upload kept its retry budget: the torrent did not shorten it


# ---- the hook and the reader dispatch (torrent.py)

from tiering.offload import torrent as tor  # noqa: E402

TWIN = {"info_hash": "abc", "name": "Movie.mkv", "file_index": 0, "file_offset": 0,
        "file_path": ["Movie.mkv"], "file_length": 64 * MIB, "piece_length": 4 * MIB,
        "num_pieces": 16, "total": 64 * MIB, "multi": False, "torrent_file": "/nope"}


class FakeDeluge:
    def __init__(self, status):
        self.s = status

    def status(self, ih, keys, wait=True):
        return self.s


def hook(status, clock=None):
    c = clock or (lambda: 0.0)
    return tor.Hook(tor.Cfg(), "/nope.db", ID, TWIN, deluge=FakeDeluge(status), clock=c)


def test_eta_counts_the_missing_pieces_before_the_target():
    pieces = [3] * 4 + [0] * 12
    h = hook({"pieces": pieces, "state": "Downloading", "download_payload_rate": 4 * MIB})
    assert h.eta(0, MIB) == 0.0
    assert h.eta(6 * 4 * MIB, MIB) == 3.0  # pieces 4, 5, 6 at one piece a second


def test_eta_cannot_tell_while_checking_or_idle():
    assert hook({"pieces": [0] * 16, "state": "Checking", "download_payload_rate": 0}).eta(0, 1) is None
    assert hook({}).eta(0, 1) is None
    assert hook({"pieces": None, "state": "Seeding", "progress": 100}).eta(60 * MIB, 1) == 0.0


def test_alive_until_error_or_stall():
    t = [0.0]
    st_ = {"pieces": [3] + [0] * 15, "state": "Downloading", "download_payload_rate": 0}
    h = hook(st_, clock=lambda: t[0])
    h._ok = True
    assert h.alive()
    t[0] = tor.STALL_S + 5
    assert not h.alive()  # no new piece for STALL_S
    h._ok = False
    assert not h.alive()
    h2 = hook({"state": "Error"})
    h2._ok = True
    assert not h2.alive()


@pytest.mark.parametrize("status", [{}, {"pieces": [3] + [0] * 15, "state": "Paused"},
                                    {"pieces": [3] + [0] * 15, "state": "Queued"}])
def test_a_torrent_out_of_reach_or_stopped_stops_being_counted_on(status):
    # Deluge down, the torrent removed or paused by hand: no read will ever come, so the fill must
    # not wait on it for ever (the live stitch takes the chunk)
    t = [0.0]
    h = hook(status, clock=lambda: t[0])
    h._ok = True
    assert h.alive()
    t[0] = tor.STALL_S + 5
    assert not h.alive()


def test_a_torrent_still_starting_or_complete_is_counted_on():
    t = [0.0]
    h = hook({}, clock=lambda: t[0])
    t[0] = tor.STALL_S * 10
    assert h.alive()  # _ok None: our bytes going in, the hash check
    h2 = hook({"pieces": None, "state": "Seeding", "progress": 100}, clock=lambda: t[0])
    h2._ok = True
    assert h2.alive()
    t[0] *= 2
    assert h2.alive()


def test_dispatch_sends_torrent_paths_to_the_torrent():
    class Inner(FakeReader):
        def read_articles(self, p, o, n):
            return b"a" * n

    class TR:
        def read_range(self, p, o, n):
            return b"t" * n

    d = tor.Dispatch(Inner(b"u" * 10), TR())
    assert d.read_range(TPATH, 0, 2) == b"tt" and d.read_range(PRIMARY, 0, 2) == b"uu"
    assert d.read_articles(TPATH, 0, 2) is None and d.read_articles(PRIMARY, 0, 2) == b"aa"


def test_janitor_removes_only_what_has_seeded_enough(tmp_path):
    env = Env(tmp_path)
    cfg = tor.Cfg()
    st.kv_set(env.db, "torrent:started:a", {"info_hash": "h1"})
    st.kv_set(env.db, "torrent:started:b", {"info_hash": "h2"})
    st.kv_set(env.db, "torrent:started:c", {"info_hash": "h3"})

    class D:
        removed = []

        def status(self, ih, keys):
            return {"h1": {"progress": 100, "ratio": 1.2, "seeding_time": 10},
                    "h2": {"progress": 100, "ratio": 0.3, "seeding_time": 86400},  # owed
                    "h3": {"progress": 60, "ratio": 5.0, "seeding_time": 99e6}}[ih]  # not complete

        def remove(self, ih, data):
            self.removed.append((ih, data))
            return True

    d = D()
    assert tor.janitor(env.db, cfg, d) == ["a"]
    assert d.removed == [("h1", True)]
    assert set(st.kv_list(env.db, "torrent:started:")) == {"b", "c"}


def test_janitor_never_removes_a_torrent_that_was_in_deluge_before_or_is_being_read(tmp_path):
    env = Env(tmp_path)
    # "started" by an older version although Deluge had held it for a day: the owner's own torrent
    st.kv_set(env.db, "torrent:started:a", {"info_hash": "h1", "ts": 200000.0})
    st.kv_set(env.db, f"torrent:started:{ID}", {"info_hash": "h2", "ts": 200000.0})
    st.set_state(env.db, ID, "promoting")  # its fill may be reading the download

    class D:
        removed = []

        def status(self, ih, keys):
            return {"progress": 100, "ratio": 1.5, "seeding_time": 10,
                    "time_added": {"h1": 200000.0 - 86400, "h2": 199990.0}[ih]}

        def remove(self, ih, data):
            self.removed.append(ih)
            return True

    d = D()
    assert tor.janitor(env.db, tor.Cfg(), d) == [] and d.removed == []
    assert set(st.kv_list(env.db, "torrent:started:")) == {ID}  # the other one is tracked no more
    st.set_state(env.db, ID, "whole")
    assert tor.janitor(env.db, tor.Cfg(), d) == [ID] and d.removed == ["h2"]


def test_janitor_waits_for_every_row_that_reads_from_one_torrent(tmp_path):
    env = Env(tmp_path)
    # two rows are files of one torrent; an older version gave both a started key
    st.kv_set(env.db, "torrent:started:a", {"info_hash": "h1"})
    st.kv_set(env.db, "torrent:started:b", {"info_hash": "h1"})
    st.kv_set(env.db, f"torrent:twin:{ID}", {"info_hash": "h1"})  # a third reads it without one
    st.set_state(env.db, ID, "promoting")

    class D:
        removed = []

        def status(self, ih, keys):
            return {} if ih in self.removed else {"progress": 100, "ratio": 1.5, "seeding_time": 10}

        def remove(self, ih, data):
            self.removed.append(ih)
            return True

    d = D()
    assert tor.janitor(env.db, tor.Cfg(), d) == [] and d.removed == []
    st.set_state(env.db, ID, "whole")
    assert tor.janitor(env.db, tor.Cfg(), d) == ["a"] and d.removed == ["h1"]
    assert st.kv_list(env.db, "torrent:started:") == {}  # the second row's key went with it


def test_janitor_keeps_tracking_a_torrent_deluge_did_not_remove(tmp_path):
    env = Env(tmp_path)
    st.kv_set(env.db, "torrent:started:a", {"info_hash": "h1"})

    class D:
        def status(self, ih, keys):
            return {"progress": 100, "ratio": 1.5, "seeding_time": 10}

        def remove(self, ih, data):
            return False

    assert tor.janitor(env.db, tor.Cfg(), D()) == []
    assert set(st.kv_list(env.db, "torrent:started:")) == {"a"}


def test_a_viewer_far_behind_the_reader_waits_for_the_torrent(tmp_path):
    # a stream copy reads up to the lost chunk at once; the picture is still far back (12-19 smoke 2205)
    env, head, lo, hi, hook, rd = world(tmp_path, eta=100.0)
    hook.viewer = lambda: 0.0
    r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: lo)
    assert r.ok and env.read_lib() == env.data


def test_a_viewer_close_to_the_lost_chunk_leaves_it_to_the_rebuild(tmp_path):
    from tiering.offload.tests.test_livestitch import FakeRescue
    env, head, lo, hi, hook, rd = world(tmp_path, eta=100.0)
    bps = len(env.data) * 1000.0 / float(st.get(env.db, ID).get("play_ms") or 7_200_000)
    hook.viewer = lambda: lo / bps - 30.0  # 30 s of picture left, the torrent needs 100 s
    rd.hi = lo + CS
    fake = FakeRescue()
    r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: head, rescue=fake)
    assert r.ok and fake.taken == (lo - head) // CS


def test_viewer_pos_takes_the_furthest_behind_session_and_reads_plex_every_10_s():
    from tiering.offload import runner as R

    class Plex:
        n = 0

        def get(self, path):
            Plex.n += 1
            part = lambda f: {"Part": [{"file": f}]}  # noqa: E731
            return {"Metadata": [
                {"ratingKey": "1", "viewOffset": 900_000, "Player": {"machineIdentifier": "a"}, "Media": [part("/m/x.mkv")]},
                {"ratingKey": "1", "viewOffset": 300_000, "Player": {"machineIdentifier": "b"}, "Media": [part("/m/x.mkv")]},
                {"ratingKey": "2", "viewOffset": 10_000, "Player": {"machineIdentifier": "c"}, "Media": [part("/m/y.mkv")]}]}

    t = [0.0]
    pos = R._viewer_pos({"lib_path": "/m/x.mkv"}, plex=Plex(), clock=lambda: t[0])
    assert pos() == 300.0 and Plex.n == 1
    t[0] = 5.0
    assert pos() == 300.0 and Plex.n == 1
    t[0] = 10.0
    pos()
    assert Plex.n == 2
    assert R._viewer_pos({"lib_path": "/m/z.mkv"}, plex=Plex())() is None


def test_chunks_in_a_local_seam_come_from_the_stub_even_when_every_copy_lost_them(tmp_path):
    # f3 (deploy 55): the first middle chunk lay wholly before punch_lo; the copy had lost it and no
    # rebuild can take a chunk with no punched bytes, so the promote failed with nothing swapped
    env = Env(tmp_path, size=60 * MIB)
    assert env.offload().ok
    head = st.get(env.db, ID)["head_len"]
    cut = head + 2 * CS + 123
    with open(env.stub, "r+b") as f:  # what a cue-aligned offload keeps: the seam was never punched
        f.seek(head)
        f.write(env.data[head:cut])
    assert st.update_if(env.db, ID, "offloaded", punch_lo=cut, punch_hi=len(env.data) - st.get(env.db, ID)["tail_len"])
    rd = World(env.data, head, head + 2 * CS, Hook())
    r = env.promote(rd, urgent=lambda: False)
    assert r.ok and r.state == "whole"
    assert env.read_lib() == env.data
    asked = set(rd.asked(PRIMARY))
    assert head not in asked and head + CS not in asked  # the seam chunks were not fetched
    assert head + 2 * CS in asked  # the chunk the cut lies in still is


# ---- seam chunks are listed before the head/tail check (12-23: a read of one met EIO during it)

def _seam_env(tmp_path):
    env = Env(tmp_path, size=60 * MIB)
    assert env.offload().ok
    head = st.get(env.db, ID)["head_len"]
    cut = head + 2 * CS + 123
    with open(env.stub, "r+b") as f:  # a cue-aligned offload keeps the seam
        f.seek(head)
        f.write(env.data[head:cut])
    assert st.update_if(env.db, ID, "offloaded", punch_lo=cut, punch_hi=len(env.data) - st.get(env.db, ID)["tail_len"])
    return env, head, World(env.data, head, head + 2 * CS, Hook())


def _lines(path):
    with open(path) as f:
        return [int(x) for x in f.read().split() if x.isdigit()]


def test_seams_are_listed_before_the_head_tail_check(tmp_path, monkeypatch):
    env, head, rd = _seam_env(tmp_path)
    seen = []
    monkeypatch.setattr(ops, "_stub_ends_problem", lambda *a: seen.append(_lines(ops.fill_path(env.root / "manifests", ID))) or "")
    final = []
    real = ops._fill_middle

    def fm(*a, **k):
        real(*a, **k)
        final.append(_lines(ops.fill_path(env.root / "manifests", ID)))  # the file is removed once the promote succeeds
    monkeypatch.setattr(ops, "_fill_middle", fm)
    assert env.promote(rd, urgent=lambda: False).ok
    assert seen and head in seen[0] and head + CS in seen[0]
    assert len(final[0]) == len(set(final[0]))  # nothing listed twice


@pytest.mark.parametrize("hot", [True, False])
def test_a_waiting_player_gets_the_fill_file_before_the_head_tail_check(tmp_path, monkeypatch, hot):
    # 12-23: tierfs ended a player's wait at its no-fill limit because the file came only after the check
    env, head, rd = _seam_env(tmp_path)
    fp = ops.fill_path(env.root / "manifests", ID)
    seen = []
    monkeypatch.setattr(ops, "_list_seams_early", lambda *a: seen.append(_read(fp)))  # right after the wait line
    assert env.promote(rd, urgent=lambda: hot).ok
    assert ("wait\n" in (seen[0] or "")) if hot else "wait" not in (seen[0] or "")


def _read(fp):
    if not os.path.exists(fp):
        return ""
    with open(fp) as f:
        return f.read()


def test_an_error_after_the_wait_line_leaves_a_failed_line_and_no_file(tmp_path, monkeypatch):
    env, head, rd = _seam_env(tmp_path)
    fp = ops.fill_path(env.root / "manifests", ID)
    held = []
    monkeypatch.setattr(ops, "_sleep", lambda s: held.append(_read(fp)))
    def boom(*a):
        raise ValueError("malformed record")
    monkeypatch.setattr(ops, "_list_seams_early", boom)
    with pytest.raises(ValueError):
        env.promote(rd, urgent=lambda: True)
    assert held and "failed " in held[0] and "wait\n" in held[0]  # players get EIO, not an endless wait
    assert not os.path.exists(fp)  # this promote made it


def test_a_background_promote_whose_player_arrives_mid_fetch_rebuilds_the_dead_chunk(tmp_path):
    from tiering.offload.tests.test_livestitch import FakeRescue
    env, head, lo, hi, hook, rd = world(tmp_path, eta=10_000.0)
    rd.hi = lo + CS
    fake = FakeRescue()
    # not watched when the loop turns, watched once the dead chunk has been asked for
    r = env.promote(rd, urgent=lambda: any(o >= lo for o in rd.asked(PRIMARY)),
                    want=lambda: lo, rescue=fake)
    assert r.ok and fake.taken == (lo - head) // CS


def test_early_listing_skips_a_chunk_whose_bytes_differ(tmp_path, monkeypatch):
    env, head, rd = _seam_env(tmp_path)
    with open(env.stub, "r+b") as f:  # what a stretch's patch does to a seam chunk
        f.seek(head + CS + 5)
        f.write(b"\xff\xfe")
    seen = []
    monkeypatch.setattr(ops, "_stub_ends_problem", lambda *a: seen.append(_lines(ops.fill_path(env.root / "manifests", ID))) or "")
    rd = World(env.data, 0, 0, Hook())  # the remote has every chunk
    r = env.promote(rd, urgent=lambda: False)
    assert r.ok and env.read_lib() == env.data
    assert head in seen[0] and head + CS not in seen[0]
    assert head + CS in rd.asked(PRIMARY)  # fetched as before


def test_early_listing_survives_an_oserror(tmp_path, monkeypatch, caplog):
    env, head, rd = _seam_env(tmp_path)
    real = ops._list_seam_chunks
    calls = []

    def boom(*a):
        calls.append(1)
        if len(calls) == 1:
            raise OSError(errno.EIO, "x")
        return real(*a)
    monkeypatch.setattr(ops, "_list_seam_chunks", boom)
    r = env.promote(rd, urgent=lambda: False)
    assert r.ok and len(calls) == 2
    assert "early seam listing skipped" in caplog.text


def test_a_repair_of_the_ends_leaves_no_early_lines(tmp_path, monkeypatch):
    env, head, rd = _seam_env(tmp_path)
    monkeypatch.setattr(ops, "_stub_ends_problem", lambda *a: "head")

    def repair(db, reader, row, man, stub, fpath, bad, step):
        assert head in _lines(fpath)
        ops._rm(fpath)  # what restub.rebuild_ends does before it swaps the stub in
        return None
    monkeypatch.setattr(ops, "_repair_stub_ends", repair)
    at = []
    real = ops._fill_middle
    monkeypatch.setattr(ops, "_fill_middle", lambda *a, **k: (at.append(__import__("os").path.exists(ops.fill_path(env.root / "manifests", ID))), real(*a, **k))[1])
    assert env.promote(rd, urgent=lambda: False).ok
    assert at == [False]


def test_fill_loop_logs_progress_at_most_once_a_minute(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO", logger="tiering.offload")
    # one chunk a loop turn: a loaded machine finished them all in one turn, before the loop looked at the time
    monkeypatch.setenv("TIERING_PROMOTE_STREAM_FETCHES", "1")
    env = Env(tmp_path, size=60 * MIB)
    assert env.offload().ok
    rd = FakeReader(env.data)
    monkeypatch.setattr(ops, "_mono", lambda: 40.0 * len(rd.calls))  # each chunk read is 40 fake seconds
    assert env.promote(rd, urgent=lambda: True).ok
    msgs = [r.getMessage() for r in caplog.records if "chunks done" in r.getMessage()]
    assert msgs and all("MB/s" in m and " of 4 " in m for m in msgs)
    # 4 middle chunks 40 s apart: never a line per chunk, each at least a minute after the last
    assert len(msgs) < 4 and all(int(re.search(r"over the last (\d+) s", m)[1]) >= 60 for m in msgs)


# ---- the fill file exists only while a fill may run (tierfs reads it as "a promote is running")

def _fp(env):
    return ops.fill_path(env.root / "manifests", ID)


def test_no_seam_chunk_means_no_fill_file_at_the_head_tail_check(tmp_path, monkeypatch):
    env = Env(tmp_path, size=60 * MIB)
    assert env.offload().ok
    seen = []
    monkeypatch.setattr(ops, "_stub_ends_problem", lambda *a: seen.append(os.path.exists(_fp(env))) or "")
    assert env.promote(urgent=lambda: False).ok
    assert seen == [False]


def _disk_full(monkeypatch):
    monkeypatch.setattr(ops, "_sleep", lambda d: None)
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda p: types.SimpleNamespace(total=10**12, free=0))


def test_a_disk_full_stall_removes_the_fill_file_this_promote_made(tmp_path, monkeypatch):
    env, head, rd = _seam_env(tmp_path)
    _disk_full(monkeypatch)
    r = env.promote(rd, urgent=lambda: False)
    assert not r.ok and r.state == "promoting"
    assert not os.path.exists(_fp(env))


def test_a_disk_full_stall_leaves_a_fill_file_that_was_there(tmp_path, monkeypatch):
    env, head, rd = _seam_env(tmp_path)
    with open(_fp(env), "w") as f:
        f.write(f"{head}\n")
    _disk_full(monkeypatch)
    assert not env.promote(rd, urgent=lambda: False).ok
    assert os.path.exists(_fp(env)) and head in _lines(_fp(env))


def test_a_stall_in_the_real_repair_removes_the_fill_file(tmp_path, monkeypatch):
    from tiering.offload import restub
    env, head, rd = _seam_env(tmp_path)
    monkeypatch.setattr(ops, "_sleep", lambda d: None)
    monkeypatch.setattr(ops, "_stub_ends_problem", lambda *a: "head")
    monkeypatch.setattr(restub, "rebuild_ends", lambda *a, **k: ("down", "remote down"))
    r = env.promote(rd, urgent=lambda: False)
    assert not r.ok and r.state == "promoting"
    assert not os.path.exists(_fp(env))


def test_a_damaged_head_is_rebuilt_by_the_real_restub_path(tmp_path):
    env, head, rd = _seam_env(tmp_path)
    with open(env.stub, "r+b") as f:
        f.write(b"\x00" * 64)  # the stub's head no longer matches the manifest
    rd = World(env.data, 0, 0, Hook())
    r = env.promote(rd, urgent=lambda: False)
    assert r.ok and env.read_lib() == env.data


def test_an_urgent_promote_with_good_ends_skips_the_ends_check_before_the_fill(tmp_path, monkeypatch):
    env, head, rd = _seam_env(tmp_path)
    monkeypatch.setattr(ops, "_stub_ends_problem", lambda *a: pytest.fail("ends checked up front"))
    rd = World(env.data, 0, 0, Hook())
    assert env.promote(rd, urgent=lambda: True).ok and env.read_lib() == env.data


def test_an_urgent_promote_with_a_damaged_head_repairs_after_the_sha_mismatch(tmp_path, monkeypatch):
    env, head, rd = _seam_env(tmp_path)
    with open(env.stub, "r+b") as f:
        f.write(b"\x00" * 64)
    fills = []
    real = ops._fill_middle
    monkeypatch.setattr(ops, "_fill_middle", lambda *a, **k: (fills.append(1), real(*a, **k))[1])
    rd = World(env.data, 0, 0, Hook())
    assert env.promote(rd, urgent=lambda: True).ok and env.read_lib() == env.data
    assert len(fills) == 2  # filled, mismatch, repaired, filled again


def test_an_urgent_promote_with_a_complete_fill_checks_the_ends_up_front(tmp_path, monkeypatch):
    env, head, rd = _seam_env(tmp_path)
    row = st.get(env.db, ID)
    n = -(-(row["size"] - row["tail_len"] - head) // CS)
    with open(ops.fill_path(env.root / "manifests", ID), "w") as f:  # every chunk already listed
        f.write("".join(f"{head + i * CS}\n" for i in range(n)))
    seen = []
    monkeypatch.setattr(ops, "_stub_ends_problem", lambda *a: seen.append(1) or "")
    env.promote(rd, urgent=lambda: True)
    assert seen  # nothing to wait for: the old up-front check stands


def test_the_deferred_repair_runs_once_then_the_row_fails(tmp_path, monkeypatch):
    env, head, rd = _seam_env(tmp_path)
    with open(env.stub, "r+b") as f:
        f.write(b"\x00" * 64)
    repairs = []
    # a repair that claims success but leaves the head damaged: the second mismatch must fail the row
    monkeypatch.setattr(ops, "_repair_stub_ends", lambda *a: repairs.append(1))
    rd = World(env.data, 0, 0, Hook())
    r = env.promote(rd, urgent=lambda: True)
    assert not r.ok and r.state == "failed" and len(repairs) == 1


def test_progress_baseline_is_taken_after_the_seam_listing(tmp_path, monkeypatch, caplog):
    caplog.set_level("INFO", logger="tiering.offload")
    env, head, rd = _seam_env(tmp_path)
    monkeypatch.setattr(ops, "_list_seams_early", lambda *a: None)  # the listing is left to _fill_middle
    t = [0.0]

    def clock():
        t[0] += 61.0
        return t[0]
    monkeypatch.setattr(ops, "_mono", clock)
    assert env.promote(rd, urgent=lambda: True).ok
    first = [r.getMessage() for r in caplog.records if "chunks done" in r.getMessage()][0]
    m = re.search(r"(\d+) of \d+ chunks done, ([\d.]+) MB/s over the last (\d+) s", first)
    n, rate, dt = int(m[1]), float(m[2]), int(m[3])
    # the 2 seam chunks were listed before the baseline: only the fetched ones count as throughput
    assert abs(rate * dt - (n - 2) * CS / 1e6) < 0.1 * dt


# ---- a provider that does not answer while a viewer waits

class Silent(World):
    """Usenet reads wait on `up` (then answer right); the torrent reads at once. `release`: the first
    torrent read sets `up`."""

    def __init__(self, *a, release=False, **kw):
        super().__init__(*a, **kw)
        self.up, self.release = threading.Event(), release

    def read_range(self, remote_path, offset, length):
        if remote_path == TPATH and self.release:
            self.up.set()
        if remote_path != TPATH:
            self.up.wait(60)
        return super().read_range(remote_path, offset, length)


@pytest.fixture
def silent(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "TORRENT_LATE_S", 0.2)
    monkeypatch.setenv("TIERING_PROMOTE_STREAM_FETCHES", "2")
    env = Env(tmp_path, size=60 * MIB)
    assert env.offload().ok
    head = st.get(env.db, ID)["head_len"]
    hook = Hook()
    rd = Silent(env.data, 0, 0, hook, polls=0)
    yield env, head, hook, rd
    rd.up.set()  # the hung fetch threads end


def test_a_silent_provider_with_a_viewer_is_bridged_by_the_torrent(silent, caplog):
    env, head, hook, rd = silent
    r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: head)
    assert r.ok and r.state == "whole" and env.read_lib() == env.data
    assert len(set(rd.asked(TPATH))) >= 3
    assert "has not come for" in caplog.text and "gone from every copy" not in caplog.text


def test_an_outage_nobody_watches_never_starts_the_torrent(silent):
    env, head, hook, rd = silent
    threading.Timer(1.5, rd.up.set).start()
    r = env.promote(rd, torrent=hook, urgent=lambda: False)
    assert r.ok and hook.have is None and rd.asked(TPATH) == []


def test_wrong_bytes_beside_a_silent_provider_drop_the_torrent_only(silent, caplog):
    env, head, hook, rd = silent
    rd.bad, rd.release = True, True
    r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: head)
    assert r.ok and env.read_lib() == env.data
    assert caplog.text.count("it is not read again") == 1 and len(rd.asked(TPATH)) <= 1


def test_not_yet_beside_a_silent_provider_does_not_drop_the_torrent(silent, caplog):
    env, head, hook, rd = silent
    rd.polls = 3

    def up_once_reread():  # not after a fixed time: on a busy server the torrent was not asked yet by then
        while len(rd.asked(TPATH)) == len(set(rd.asked(TPATH))) and not rd.up.wait(0.02):
            pass
        rd.up.set()
    threading.Thread(target=up_once_reread, daemon=True).start()
    r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: head)
    assert r.ok and env.read_lib() == env.data
    assert "it is not read again" not in caplog.text and rd.asked(TPATH)


def test_a_silent_chunk_far_ahead_of_the_viewer_does_not_start_the_torrent(silent, monkeypatch):
    env, head, hook, rd = silent
    monkeypatch.setattr(ops, "TORRENT_UNKNOWN_ETA_S", -1)  # every missing chunk is too far ahead
    threading.Timer(1.5, rd.up.set).start()
    r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: head)
    assert r.ok and hook.have is None and rd.asked(TPATH) == []


def test_a_held_rebuild_gives_way_to_a_torrent_that_has_the_stretch(tmp_path):
    import shutil
    from tiering.offload import livestitch as ls
    from tiering.offload.tests.test_livestitch import FakeRescue

    class Holds(FakeRescue):
        gave = 0

        def holding(self):
            return self.taken is not None and not self.err

        def give_way(self):
            self.gave += 1
            self.err = True

        def finished(self):
            return super().finished() if self.err else set()  # it holds: nothing is built

        def abandon(self):
            shutil.rmtree(ls.work_dir(self.stub, ID), ignore_errors=True)
            return super().abandon()

    env, head, lo, hi, hook, rd = world(tmp_path, eta=10_000.0)
    rd.hi = lo + CS
    fake = Holds()
    orig = fake.take

    def take(idx, rest=False, more=()):
        hook.eta_s = 0.0  # the torrent has it now
        return orig(idx, rest, more)
    fake.take = take
    r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: lo, rescue=fake)
    assert r.ok and r.state == "whole" and fake.gave >= 1 and fake.abandoned
    assert env.read_lib() == env.data


class Stretch:
    """A FakeRescue of three chunks that holds until it gives way, or until `free` is set. The torrent
    has the stretch from its take() on."""

    def __new__(cls, hook):
        import shutil
        from tiering.offload import livestitch as ls
        from tiering.offload.tests.test_livestitch import FakeRescue

        class Held(FakeRescue):
            gave, free = 0, False

            def take(self, idx, rest=False, more=()):
                hook.eta_s = 0.0
                return super().take(2, rest, more)  # the lost stretch, whichever of its chunks was found first

            def owned(self):
                return set(range(self.taken, self.taken + 3)) if self.taken is not None and not self.wrote else set()

            def holding(self):
                return self.taken is not None and not self.err and not self.free

            def give_way(self):
                self.gave += 1
                self.err = True

            def span(self):
                lo = self.row["head_len"] + self.taken * self.cs
                return lo, lo + 3 * self.cs

            def finished(self):
                if not self.free or not super().finished():
                    return set()
                return set(range(self.taken, self.taken + 3))

            def abandon(self):
                shutil.rmtree(ls.work_dir(self.stub, ID), ignore_errors=True)
                return super().abandon()
        return Held()


class HungInside(World):
    """The first Usenet read of each chunk in `hung` waits on `up`, then ends as `end` says; the
    lost stretch answers zeros otherwise."""

    def __init__(self, *a, hung=(), end="wrong", **kw):
        super().__init__(*a, **kw)
        self.up, self.hung, self.end = threading.Event(), set(hung), end

    def read_range(self, remote_path, offset, length):
        with self.lock:
            hangs = remote_path != TPATH and offset in self.hung
            self.hung.discard(offset)
        if hangs:
            self.up.wait(60)
            if self.end == "error":
                raise OSError(errno.EIO, "the provider dropped the read")
        return super().read_range(remote_path, offset, length)


def _stretch(tmp_path, monkeypatch, width, **kw):
    monkeypatch.setattr(ops, "TORRENT_LATE_S", 0.2)
    monkeypatch.setenv("TIERING_PROMOTE_STREAM_FETCHES", str(width))
    monkeypatch.setenv("TIERING_PROMOTE_NEED_FETCHES", str(width))  # at the viewer's place too
    env, hook = Env(tmp_path, size=100 * MIB), Hook(eta=10_000.0)  # a middle long enough to have chunks past the stretch
    assert env.offload().ok
    lo = st.get(env.db, ID)["head_len"] + 2 * CS
    return env, lo, hook, HungInside(env.data, lo, lo + 3 * CS, hook, polls=0, hung=(lo + CS, lo + 2 * CS), **kw)


@pytest.mark.parametrize("width", [2, 4, 6])
def test_a_stretch_with_hung_usenet_reads_comes_whole_from_the_torrent(tmp_path, monkeypatch, width):
    env, lo, hook, rd = _stretch(tmp_path, monkeypatch, width)
    fake = Stretch(hook)
    try:
        r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: lo, rescue=fake)
    finally:
        silent_to_the_end = not rd.up.is_set()
        rd.up.set()
    assert r.ok and r.state == "whole" and env.read_lib() == env.data
    assert silent_to_the_end and (fake.gave >= 1 or fake.taken is None) and {lo, lo + CS, lo + 2 * CS} <= set(rd.asked(TPATH))


@pytest.mark.parametrize("end", ["wrong", "error"])
@pytest.mark.parametrize("width", [2, 4, 6])
def test_a_hung_usenet_read_that_ends_badly_after_the_hand_over_keeps_the_torrent(tmp_path, monkeypatch, caplog,
                                                                                width, end):
    env, lo, hook, rd = _stretch(tmp_path, monkeypatch, width, end=end)
    fake = Stretch(hook)
    orig = fake.abandon

    def abandon():  # the hand-over: the torrent has nothing more for a while, the old reads end first
        rd.n.clear()
        rd.polls = 3
        rd.up.set()
        return orig()
    fake.abandon = abandon
    r = env.promote(rd, torrent=hook, urgent=lambda: not rd.up.is_set(), want=lambda: lo, rescue=fake)
    assert r.ok and r.state == "whole" and env.read_lib() == env.data
    assert "it is not read again" not in caplog.text


def test_a_torrent_with_other_bytes_does_not_end_a_held_rebuild(tmp_path, monkeypatch, caplog):
    env, lo, hook, rd = _stretch(tmp_path, monkeypatch, 2)
    rd.hung, rd.bad = set(), True
    fake = Stretch(hook)
    orig = rd.read_range

    def read_range(path, off, n):
        fake.free = fake.free or path == TPATH  # the hold ends once the torrent was tried
        return orig(path, off, n)
    rd.read_range = read_range
    r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: lo, rescue=fake)
    assert r.ok and fake.gave == 0 and fake.wrote and not fake.abandoned
    assert caplog.text.count("it is not read again") == 1


def test_after_the_hand_over_the_viewers_chunk_is_read_first(tmp_path, monkeypatch):
    """The rebuilt chunks go too, those behind the viewer as well: they are not what the viewer waits for."""
    monkeypatch.setenv("TIERING_PROMOTE_STREAM_FETCHES", "2")
    env, hook = Env(tmp_path, size=100 * MIB), Hook(eta=10_000.0)
    assert env.offload().ok
    head = st.get(env.db, ID)["head_len"]
    lo, view = head + CS, head + 6 * CS  # chunks 1..8 rebuilt, 9..11 held, the viewer reads 6
    rd = World(env.data, lo, head + 12 * CS, hook, polls=0)
    fake = Stretch(hook)

    def take(idx, rest=False, more=()):
        hook.eta_s, fake.taken = 0.0, 9
        return True
    fake.take = take
    fake.finished = lambda: set(range(1, 9)) if fake.taken is not None else set()
    r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: view, rescue=fake)
    assert r.ok and env.read_lib() == env.data and fake.gave
    got = [(o - head) // CS for o in rd.asked(TPATH)]
    assert got[0] == 9 and got[1] == 6 and max(map(got.index, range(6, 12))) < min(map(got.index, range(1, 6)))


@pytest.mark.parametrize("width", [2, 6])
def test_a_held_stretch_is_tried_while_the_torrent_has_nothing_past_it(tmp_path, monkeypatch, width):
    """The reads beside a silent Usenet wait for pieces the torrent lacks: the try of the stretch has its own place."""
    monkeypatch.setenv("TIERING_TORRENT_WAIT_S", "30")
    monkeypatch.setenv("TIERING_PROMOTE_RETRY_S", "600")  # a read of what the torrent lacks waits, as in production
    env, lo, hook, rd = _stretch(tmp_path, monkeypatch, width)
    monkeypatch.setattr(ops, "TORRENT_LATE_S", 1.5)  # the stretch is taken first: the torrent has proved nothing by then
    hi, fake, orig, waits = lo + 3 * CS, Stretch(hook), rd.read_range, threading.Event()
    rd.hung = set()

    def read_range(path, off, n):
        # the fill's own reads also before the take: six at once could bring them all while the search still probes
        fill = threading.current_thread().name.startswith("promote-fetch")
        if off >= hi and not fake.gave and (fill or fake.taken is not None):
            if path == TPATH:
                waits.set()
                raise NotYet()
            rd.up.wait(20)
        return orig(path, off, n)
    rd.read_range, give = read_range, fake.give_way
    fake.holding = lambda: waits.is_set() and fake.taken is not None and not fake.err  # it works until those reads wait

    def give_way():
        give()
        rd.up.set()
    fake.give_way = give_way
    late = threading.Timer(15, lambda: (waits.set(), rd.up.set()))  # too late is a failure below, never a hang
    late.start()
    t0 = time.monotonic()
    r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: lo, rescue=fake)
    late.cancel()
    assert r.ok and env.read_lib() == env.data and fake.gave and time.monotonic() - t0 < 10


def test_a_dead_torrent_keeps_no_player_waiting(silent, monkeypatch):
    """No "wait" line without a copy that is being read: tierfs then stops trusting the silent fill."""
    env, head, hook, rd = silent
    monkeypatch.setattr(ops, "STITCH_WAIT_LINE_S", 0.1)
    hook.live, seen = False, []
    fpath = env.root / "manifests" / f"{ID}.fill"

    def look():
        seen.append(fpath.read_text().split().count("wait"))
        if len(seen) == 2:
            return rd.up.set()
        threading.Timer(2, look).start()
    threading.Timer(2, look).start()
    r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: head)
    assert r.ok and hook.have is not None and seen[0] == seen[1] and not rd.asked(TPATH)


class Places(World):
    """Usenet reads wait on `up` (then answer right); the torrent reads at once.
    The first read of every chunk in `until` by the torrent sets `up`. `log`: every read in the
    order it ended, (path, chunk)."""

    def __init__(self, *a, until=(), **kw):
        super().__init__(*a, **kw)
        self.up, self.until, self.log, self.by_torrent = threading.Event(), set(until), [], False

    def read_range(self, remote_path, offset, length):
        k = (offset - self.head) // CS
        if remote_path != TPATH:
            self.up.wait(10)  # a failing test ends here; the 60 s of a real provider is not waited
        out = super().read_range(remote_path, offset, length)
        with self.lock:
            self.log.append((remote_path, k))
            if remote_path == TPATH and self.until <= {j for p, j in self.log if p == TPATH}:
                self.by_torrent = True
                self.up.set()
        return out


@pytest.fixture
def places(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "TORRENT_LATE_S", 0.2)
    monkeypatch.setenv("TIERING_PROMOTE_STREAM_FETCHES", "2")
    env = Env(tmp_path, size=100 * MIB)
    assert env.offload().ok
    head = st.get(env.db, ID)["head_len"]
    rd = Places(env.data, 0, 0, Hook(), polls=0)
    rd.head = head
    yield env, head, rd
    rd.up.set()  # the hung fetch threads end


def _wants(rd, wants, waiting):
    """The newest wanted offset as tierfs sends it: each viewer's once, in order, then again and again one of the
    `waiting` viewers' whose chunk has not come (a read that waits repeats its want every 2 s; here 20 ms)."""
    q, t0 = list(wants), time.monotonic()

    def want():
        left = [k for k in waiting if (TPATH, k) not in rd.log] or waiting
        return rd.head + CS * (q.pop(0) if q else left[int((time.monotonic() - t0) / 0.02) % len(left)])
    return want


@pytest.mark.parametrize("wants, until", [((3, 10), {3, 10}),  # two viewers
                                          ((3, 10), {10}),  # the one behind has left: the other still gets it
                                          ((3, 10, 6, 9), {6, 9, 10})])  # both jump at once
def test_viewers_in_a_hung_usenet_all_get_the_torrent(places, wants, until):
    """A read that waits repeats its want, so the newest want goes round between the viewers."""
    env, head, rd = places
    rd.until = until
    r = env.promote(rd, torrent=rd.hook, urgent=lambda: True, want=_wants(rd, wants, sorted(until)))
    assert r.ok and env.read_lib() == env.data
    assert rd.by_torrent  # every chunk came from the torrent while every Usenet read still hung


# --- a row whose only exact copy is a torrent: remote_path "/torrent/<hash>", which no reader serves ---

TROW = "/torrent/abc"


class OnlyTorrent(World):
    err = "webdav status 404"

    def read_range(self, remote_path, offset, length):
        if remote_path == TROW:
            with self.lock:
                self.by.append((remote_path, offset))
            raise OSError(self.err)
        return super().read_range(remote_path, offset, length)


def torrent_only(tmp_path, monkeypatch, **kw):
    monkeypatch.setenv("TIERING_PROMOTE_RETRY_S", "2")  # a 404 retried to the end of this fails the test
    env = Env(tmp_path, size=60 * MIB)
    assert env.offload().ok
    assert st.update_if(env.db, ID, "offloaded", remote_path=TROW)
    head = st.get(env.db, ID)["head_len"]
    hook = Hook(**{k: kw.pop(k) for k in ("live", "eta", "fail_start", "complete", "mute") if k in kw})
    return env, head, hook, OnlyTorrent(env.data, 0, 0, hook, **kw)


def test_a_torrent_only_row_nobody_watches_is_filled_from_the_torrent(tmp_path, monkeypatch):
    env, head, hook, rd = torrent_only(tmp_path, monkeypatch)
    r = env.promote(rd, torrent=hook, urgent=lambda: False)
    assert r.ok and r.state == "whole" and env.read_lib() == env.data
    assert rd.asked(TROW) == []  # no reader serves it: never asked, so never retried


@pytest.mark.parametrize("kw", [{"live": False}, {"fail_start": True}, None])
def test_a_torrent_only_row_with_no_torrent_to_wait_for_stays_promoting(tmp_path, monkeypatch, kw):
    env, head, hook, rd = torrent_only(tmp_path, monkeypatch, **(kw or {}))
    r = env.promote(rd, torrent=hook if kw else None, urgent=lambda: False)
    assert not r.ok and r.state == "promoting"  # not "failed": the torrent may come back


def test_a_torrent_only_row_hands_over_to_the_rebuild_by_its_lead_time(tmp_path, monkeypatch):
    from tiering.offload.tests.test_livestitch import FakeRescue

    class Rec(FakeRescue):
        rest, warmed = None, False

        def take(self, idx, rest=False, more=()):
            self.rest = rest if self.rest is None else self.rest
            return super().take(idx, rest, more)

        def warm(self):
            self.warmed = True

    # eta 5 s with the viewer at the chunk (10 s slack): a Usenet row waits for it, this one needs the lead too
    env, head, hook, rd = torrent_only(tmp_path, monkeypatch, eta=5.0)
    fake = Rec()
    env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: head, rescue=fake)
    assert fake.taken is not None
    assert fake.rest is True and fake.warmed  # no copy of the release exists: the whole rest, and the pick starts at once


def test_a_torrent_only_row_waited_for_with_no_rebuild_possible_ends_as_a_lost_chunk(tmp_path, monkeypatch):
    from tiering.offload.tests.test_livestitch import FakeRescue

    class Refuses(FakeRescue):
        def take(self, idx, rest=False, more=()):
            return False

    env, head, hook, rd = torrent_only(tmp_path, monkeypatch, live=False)
    r = env.promote(rd, torrent=hook, urgent=lambda: True, want=lambda: head, rescue=Refuses())
    assert not r.ok and r.state == "failed"  # not "promoting": the runner moves on to the next copy


def test_a_torrent_only_row_warms_the_rebuild_when_a_viewer_joins_late(tmp_path, monkeypatch):
    from tiering.offload.tests.test_livestitch import FakeRescue

    class Rec(FakeRescue):
        warmed = False
        warmed_at_take = None

        def take(self, idx, rest=False, more=()):
            self.warmed_at_take = self.warmed
            return super().take(idx, rest, more)

        def warm(self):
            self.warmed = True

    env, head, hook, rd = torrent_only(tmp_path, monkeypatch, eta=5.0)
    fake = Rec()
    env.promote(rd, torrent=hook, urgent=lambda: hook.have is not None, want=lambda: head, rescue=fake)
    assert fake.taken is not None and fake.warmed_at_take


def test_a_torrent_only_row_never_asks_a_reader_whatever_it_answers(tmp_path, monkeypatch):
    monkeypatch.setattr(OnlyTorrent, "err", "webdav status 503")
    env, head, hook, rd = torrent_only(tmp_path, monkeypatch)
    r = env.promote(rd, torrent=hook, urgent=lambda: False)
    assert r.ok and r.state == "whole" and rd.asked(TROW) == []
