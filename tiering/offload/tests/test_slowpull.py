"""Slow whole-file replacement (offload.slowpull): the pacing, the resume, a vanished or changed import, the
refusals, and the swap, its crash points, the hold and the undo. Real sqlite, real files in a temp dir, a fake
clock; AltMount, the probe, Plex and the arrs are fakes. No media file and no encode."""
import hashlib
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402

RID = "aaaaaaaaaaaaaaaa"
KIB = 1 << 10
SIZE = 1024 * KIB
BLOCK = bytes(range(1, 256))
NEW = (b"NEW" + BLOCK * (SIZE // len(BLOCK) + 1))[:SIZE]  # no zero byte anywhere
OTHER = (b"NEW" + BLOCK[::-1] * (SIZE // len(BLOCK) + 1))[:SIZE]
OLD = (b"OLD" + BLOCK * (300 * KIB // len(BLOCK) + 1))[:300 * KIB]
OWN = {"duration_s": 7200.0, "audio": ["eng", "deu"], "subs": ["eng", "deu"], "subs_forced": [], "hdr": ["pq", "dv"],
       "res": 2160, "bit_depth": 10, "width": 3840, "height": 2160,
       "audio_tracks": [{"lang": "eng", "codec": "truehd", "channels": 8, "lossless": True, "commentary": False},
                        {"lang": "deu", "codec": "ac3", "channels": 6, "lossless": False, "commentary": False}]}
GOOD = {**OWN, "audio": ["eng"], "subs": ["eng"],
        "audio_tracks": [{"lang": "eng", "codec": "truehd", "channels": 8, "lossless": True, "commentary": False}]}


@pytest.fixture(autouse=True)
def _forget_lazy_imports():
    import offload
    had = {k for k in sys.modules if k.startswith("offload.")}
    attrs = set(vars(offload))
    yield
    for k in [k for k in sys.modules if k.startswith("offload.") and k not in had]:
        sys.modules.pop(k, None)
    for name in set(vars(offload)) - attrs:
        delattr(offload, name)


class Clock:
    def __init__(self):
        self.t = time.time()  # the hold's grace runs on the real clock

    def __call__(self):
        return self.t


class Stop:
    """threading.Event's shape; wait() moves the fake clock instead of sleeping."""

    def __init__(self, clock):
        self.clock, self.flag, self.waits = clock, False, []

    def is_set(self):
        return self.flag

    def wait(self, t=None):
        self.waits.append(t)
        self.clock.t += t or 0
        return self.flag


class Reader:
    def __init__(self, w):
        self.w, self.reads = w, []

    def size(self, remote):
        if remote not in self.w.files:
            raise RuntimeError("webdav status 404")
        return len(self.w.files[remote])

    def read_range(self, remote, off, n):
        self.reads.append((off, n, self.w.clock()))
        if self.w.on_read:
            self.w.on_read(len(self.reads))
        if remote not in self.w.files:
            raise RuntimeError("webdav status 404")
        return self.w.files[remote][off:off + n]


class Importer:
    def __init__(self, w):
        self.w, self.calls = w, 0

    def import_nzb(self, raw, name, want_size=None):
        self.calls += 1
        remote = f"/r/{name}-{self.calls}.mkv"
        self.w.files[remote] = self.w.content
        return remote


class World:
    pass


def jrn(w):  # slowpull's own swap journal (not substitute's)
    from offload import slowpull, substitute as sub
    return sub._all(w.db, slowpull.JRN)


def world(tmp_path, monkeypatch, size_old=len(OLD)):
    from offload import ops, slowpull, state as st, substitute as sub
    monkeypatch.setattr(ops, "_fs_type", lambda p: "xfs")
    monkeypatch.setattr(ops, "RESTORE_SPACE_MARGIN", 0)
    monkeypatch.setattr(slowpull, "STEP", 64 * KIB)
    monkeypatch.setattr(slowpull, "CKPT", 256 * KIB)
    monkeypatch.setattr(slowpull, "VERIFY", 16 * KIB)
    w = World()
    w.tmp, w.clock, w.files, w.content, w.on_read = tmp_path, Clock(), {}, NEW, None
    for d in ("lib", "stubs", "arch", "slow"):
        (tmp_path / d).mkdir()
    monkeypatch.setenv("TIERFS_STUB_ROOTS", str(tmp_path / "stubs"))
    w.db = st.open_db(str(tmp_path / "t.db"))
    w.lib = str(tmp_path / "lib" / "Movie.mkv")
    with open(w.lib, "wb") as f:
        f.write(OLD)
    os.chmod(w.lib, 0o640)
    os.utime(w.lib, ns=(1_500_000_000 * 10**9, 1_500_000_000 * 10**9))
    s = os.stat(w.lib)
    st.upsert(w.db, {"id": RID, "lib_path": w.lib, "state": "whole", "size": s.st_size, "mtime_ns": s.st_mtime_ns,
                     "dev": s.st_dev, "ino": s.st_ino, "sha256": "oldsha", "nzb_path": "old.nzb",
                     "remote_path": "/old/remote.mkv", "release_name": "Old.Release", "title": "Movie",
                     "year": 2000, "kind": "movie", "step": 0, "last_check_ts": 5.0})
    w.slow, w.old_ino = str(tmp_path / "slow"), s.st_ino
    w.reader, w.importer = Reader(w), Importer(w)
    w.new_facts, w.holders, w.playing, w.alerts, w.notified = dict(GOOD), [], False, [], []
    w.deps = sub.Deps(
        indexers=None, importer=w.importer, reader=w.reader, stat_raw=lambda raw: "ok", read_nzb=None,
        archive=lambda raw, title: str(tmp_path / "arch" / f"{title}.nzb.gz"), ids_of=None, score=None,
        probe=lambda head: dict(OWN) if head[:3] == b"OLD" else dict(w.new_facts), probe_len=4 * KIB,
        open_holders=lambda p: list(w.holders), notify=lambda row, share: w.notified.append((row["id"], share)))
    w.stop = Stop(w.clock)
    w.puller = lambda **kw: slowpull.Puller(w.db, w.deps, w.stop, lambda kind, id, **d: w.alerts.append((kind, id, d)),
                                            base=w.slow, idle=lambda row: not w.playing, clock=w.clock, **kw)
    w.plan = lambda mbit=1, rows=(RID,): open(os.path.join(w.slow, "plan.json"), "w").write(
        json.dumps({"mbit": mbit, "rows": list(rows)}))
    w.plan()
    with open(os.path.join(w.slow, RID + ".json"), "w") as f:
        json.dump({"row": RID, "radarr": 0, "movie": 7, "size": SIZE, "sceneName": "New.Release",
                   "quality": {"quality": {"name": "x"}}, "releaseGroup": "G"}, f)
    with open(os.path.join(w.slow, RID + ".nzb"), "wb") as f:
        f.write(b"<nzb/>")
    w.stage = w.lib + slowpull.STAGE
    w.held = str(tmp_path / "stubs" / (RID + sub.HOLD))
    w.rec = lambda: st.kv_get(w.db, f"slowpull:{RID}", {})
    w.status = lambda: json.load(open(os.path.join(w.slow, "status.json")))["rows"][RID]
    return w


def test_rate_is_kept_over_many_reads_and_the_file_is_swapped(tmp_path, monkeypatch):
    from offload import slowpull, state as st, substitute as sub
    w = world(tmp_path, monkeypatch)
    t0 = w.clock()
    assert w.puller().round() is True
    reads = w.reader.reads
    assert len(reads) == SIZE // (64 * KIB) and all(n <= 64 * KIB for _, n, _ in reads)
    rate = 1 * slowpull.RATE_B
    for off, _, at in reads:  # no read starts before its place in the schedule
        assert at - t0 >= off / rate - 1e-6
    assert w.clock() - t0 <= SIZE / rate + 2
    assert open(w.lib, "rb").read() == NEW
    assert open(w.held, "rb").read() == OLD and os.stat(w.held).st_ino == w.old_ino
    row = st.get(w.db, RID)
    s = os.stat(w.lib)
    assert (row["state"], row["size"], row["ino"], row["mtime_ns"], row["sha256"]) == (
        "whole", SIZE, s.st_ino, s.st_mtime_ns, hashlib.sha256(NEW).hexdigest())
    assert row["nzb_path"].endswith("New.Release.nzb.gz") and row["remote_path"].startswith("/r/")
    assert row["nzb_path2"] is None and row["release_name"] == "New.Release" and row["last_check_ts"] == w.clock()
    assert s.st_mtime_ns == 1_500_000_000 * 10**9 and (s.st_mode & 0o777) == 0o640 and s.st_nlink == 1
    assert not os.path.exists(w.stage) and not jrn(w)
    u = sub.undo_all(w.db)[RID]
    assert u["held"] == w.held and u["old_ino"] == w.old_ino and u["local"] and u["nohash"]
    assert w.notified == [(RID, w.lib)]
    assert w.status()["state"] == "done" and w.status()["percent"] == 100.0 and not w.alerts


def test_a_lag_is_not_made_up_in_a_burst(tmp_path, monkeypatch):
    from offload import slowpull
    c = Clock()
    p = slowpull.Pace(125000, c)
    p.sent = 125000
    c.t += 1000
    assert p.due() == 0.0 and p.due() > -1  # moved up, not 880 s behind
    p.sent += 64 * KIB
    assert 0.4 < p.due() < 0.6


def test_a_row_not_in_the_plan_is_never_touched(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    w.plan(rows=("bbbbbbbbbbbbbbbb",))
    w.puller().round()  # waits on a row it does not know; RID is not touched
    os.remove(os.path.join(w.slow, "plan.json"))
    assert w.puller().round() is False
    assert not w.reader.reads and not w.importer.calls and not os.path.exists(w.stage) and not w.rec()
    assert open(w.lib, "rb").read() == OLD


def test_stop_and_resume_go_on_from_what_is_on_disk(tmp_path, monkeypatch):
    from offload import slowpull, state as st
    w = world(tmp_path, monkeypatch)
    w.on_read = lambda n: setattr(w.stop, "flag", n >= 6)
    w.puller().round()
    done = w.rec()["done"]
    assert 0 < done < SIZE and os.path.getsize(w.stage) >= done and open(w.lib, "rb").read() == OLD
    assert w.rec()["state"] == "pulling" and w.status()["state"] == "pulling"
    w.stop.flag, w.on_read, w.reader.reads[:] = False, None, []
    w.puller().round()  # a new process: nothing in memory
    first = w.reader.reads[0]
    assert first[0] == done - slowpull.VERIFY and first[1] == slowpull.VERIFY  # the proof piece
    assert w.reader.reads[1][0] == done  # then on, not from 0
    assert open(w.lib, "rb").read() == NEW and w.importer.calls == 1
    assert st.get(w.db, RID)["sha256"] == hashlib.sha256(NEW).hexdigest()  # the hash went on from its state


def test_the_stop_ends_the_wait_within_a_second(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    w.puller().round()
    assert w.stop.waits and max(w.stop.waits) <= 1.0  # the pacing sleeps in slices a stop can end


def test_the_import_vanishing_halfway_is_imported_again_and_proved(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)

    def vanish(n):
        if n == 6:
            w.files.clear()
    w.on_read = vanish
    w.puller().round()
    assert w.rec()["done"] < SIZE and "404" in w.rec()["reason"] and w.status()["state"] == "waiting"
    w.on_read = None
    w.puller().round()
    assert w.importer.calls == 2 and open(w.lib, "rb").read() == NEW
    assert hashlib.sha256(open(w.held, "rb").read()).hexdigest() == hashlib.sha256(OLD).hexdigest()


def test_a_different_file_after_the_re_import_is_refused(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)

    def vanish(n):
        if n == 6:
            w.files.clear()
            w.content = OTHER
    w.on_read = vanish
    w.puller().round()
    w.on_read = None
    w.puller().round()
    assert w.rec()["state"] == "refused" and "another file" in w.rec()["reason"]
    assert not os.path.exists(w.stage) and open(w.lib, "rb").read() == OLD
    assert w.alerts and w.alerts[0][0] == "slowpull_refused" and w.status()["state"] == "refused"
    assert w.puller().round() is False  # a refused row is not tried again


def test_the_disk_too_full_waits_and_alerts_after_a_day(tmp_path, monkeypatch):
    import collections
    import shutil
    w = world(tmp_path, monkeypatch)
    usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: usage(10 * SIZE, 10 * SIZE - 1, SIZE - 1))
    p = w.puller()
    p.round()
    assert not w.reader.reads and not os.path.exists(w.stage) and "too full" in w.rec()["reason"]
    assert w.status()["state"] == "waiting" and not w.alerts
    w.clock.t += 25 * 3600
    p.round()
    p.round()
    assert [a[0] for a in w.alerts] == ["slowpull_stuck"]  # once


def test_a_file_opened_or_played_before_the_swap_waits(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    w.holders = [4242]
    p = w.puller()
    p.round()
    n = len(w.reader.reads)
    assert w.rec()["state"] == "ready" and open(w.lib, "rb").read() == OLD and os.path.exists(w.stage)
    assert "open" in w.rec()["reason"]
    w.holders, w.playing = [], True
    p.round()
    assert "played" in w.rec()["reason"] and open(w.lib, "rb").read() == OLD
    w.playing = False
    p.round()
    assert open(w.lib, "rb").read() == NEW and len(w.reader.reads) == n  # no byte read again


def test_a_row_demoted_meanwhile_waits(tmp_path, monkeypatch):
    from offload import state as st
    w = world(tmp_path, monkeypatch)
    w.holders = [1]
    p = w.puller()
    p.round()
    st.update_if(w.db, RID, "whole", state="offloading")
    w.holders = []
    p.round()
    assert open(w.lib, "rb").read() == OLD and "not whole" in w.rec()["reason"]
    st.set_state(w.db, RID, "whole")
    p.round()
    assert open(w.lib, "rb").read() == NEW


def test_a_changed_library_file_is_refused_and_the_staging_removed(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    w.holders = [1]
    p = w.puller()
    p.round()
    os.rename(w.lib, w.lib + ".x")
    open(w.lib, "wb").write(OLD)  # another file under the same name
    w.holders = []
    p.round()
    assert w.rec()["state"] == "refused" and "changed" in w.rec()["reason"] and not os.path.exists(w.stage)


def test_an_open_release_swap_or_hold_blocks_the_swap(tmp_path, monkeypatch):
    from offload import substitute as sub
    w = world(tmp_path, monkeypatch)
    sub.journal_put(w.db, {"nid": "n1", "old": RID})
    p = w.puller()
    p.round()
    assert "release swap" in w.rec()["reason"] and open(w.lib, "rb").read() == OLD
    sub.journal_drop(w.db, "n1")
    open(w.held, "wb").write(b"x")
    p.round()
    assert "hold path" in w.rec()["reason"]
    os.remove(w.held)
    p.round()
    assert open(w.lib, "rb").read() == NEW


def test_a_crash_after_the_exchange_is_finished_by_the_next_round(tmp_path, monkeypatch):
    from offload import slowpull, state as st, substitute as sub
    w = world(tmp_path, monkeypatch)
    real = os.rename

    def boom(a, b):
        raise OSError("crash")
    monkeypatch.setattr(slowpull.os, "rename", boom)
    w.puller().round()
    monkeypatch.setattr(slowpull.os, "rename", real)
    # L already is the new file; the old one still sits at the staging name; the journal says so
    assert open(w.lib, "rb").read() == NEW and open(w.stage, "rb").read() == OLD and jrn(w)
    assert st.get(w.db, RID)["sha256"] == "oldsha"
    w.puller().round()
    assert open(w.held, "rb").read() == OLD and not os.path.exists(w.stage) and not jrn(w)
    assert st.get(w.db, RID)["sha256"] == hashlib.sha256(NEW).hexdigest() and RID in sub.undo_all(w.db)


def test_a_crash_before_the_row_is_written_is_finished_too(tmp_path, monkeypatch):
    from offload import slowpull, state as st
    w = world(tmp_path, monkeypatch)
    real = st.update_if

    def boom(*a, **k):
        raise RuntimeError("crash")
    monkeypatch.setattr(slowpull.st, "update_if", boom)
    w.puller().round()
    monkeypatch.setattr(slowpull.st, "update_if", real)
    assert open(w.held, "rb").read() == OLD and jrn(w)
    w.puller().round()
    assert st.get(w.db, RID)["sha256"] == hashlib.sha256(NEW).hexdigest() and not jrn(w)


def test_an_exchange_that_failed_leaves_the_old_file_and_drops_the_journal(tmp_path, monkeypatch):
    from offload import ops
    w = world(tmp_path, monkeypatch)

    def boom(a, b):
        raise OSError("no")
    p = w.puller()
    with monkeypatch.context() as m:
        m.setattr(ops, "_exchange", boom)
        p.round()
    assert open(w.lib, "rb").read() == OLD and jrn(w) and os.path.exists(w.stage)
    p.round()  # the journal is found undone and dropped; then the swap is made
    assert open(w.lib, "rb").read() == NEW and not jrn(w) and w.rec()["state"] == "done"


@pytest.mark.parametrize("change,word", [
    ({"audio": ["deu"], "audio_tracks": [{"lang": "deu", "codec": "ac3", "channels": 6, "lossless": False,
                                          "commentary": False}]}, "eng"),
    ({"subs": ["deu"]}, "English subtitles"),
    ({"hdr": ["pq"]}, "Dolby Vision"),
    ({"hdr": []}, "HDR10"),
    ({"audio_tracks": [{"lang": "eng", "codec": "ac3", "channels": 2, "lossless": False, "commentary": False}]},
     "worse"),
    ({"res": 1080, "width": 1920, "height": 1080}, "smaller picture"),
    ({"bit_depth": 8}, "bit depth"),
    ({"duration_s": 7000.0}, "another cut"),
    ({"duration_s": None}, "run time"),
])
def test_each_refusal_reason(change, word):
    from offload import slowpull, substitute as sub
    d = sub.Deps(indexers=None, importer=None, reader=None, stat_raw=None, read_nzb=None, archive=None, ids_of=None,
                 score=None)
    why = slowpull.refusal(OWN, {**GOOD, **change}, d)
    assert why and word in why


def test_a_lost_non_english_track_and_the_good_file_pass():
    from offload import slowpull, substitute as sub
    d = sub.Deps(indexers=None, importer=None, reader=None, stat_raw=None, read_nzb=None, archive=None, ids_of=None,
                 score=None)
    assert slowpull.refusal(OWN, GOOD, d) is None  # German sound and subtitles lost: approved
    assert slowpull.refusal({**OWN, "subs_forced": ["eng"]}, {**GOOD, "subs_forced": []}, d)


def test_a_refusal_ends_early_and_leaves_no_staging(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    w.new_facts = {**GOOD, "bit_depth": 8}
    w.puller().round()
    assert w.rec()["state"] == "refused" and "bit depth" in w.rec()["reason"]
    assert len(w.reader.reads) < SIZE // (64 * KIB) and not os.path.exists(w.stage)
    assert w.status()["state"] == "refused" and "bit depth" in w.status()["reason"]
    assert w.alerts[0][0] == "slowpull_refused" and open(w.lib, "rb").read() == OLD


def test_a_zero_run_or_short_read_is_never_written(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    w.content = NEW[:200 * KIB] + bytes(200 * KIB) + NEW[400 * KIB:]
    w.puller().round()
    assert "missing segments" in w.rec()["reason"] and w.rec()["done"] <= 320 * KIB
    assert os.path.getsize(w.stage) <= 320 * KIB and open(w.lib, "rb").read() == OLD


def test_a_short_read_is_refused_like_the_substitute_does(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    w.content = NEW[:SIZE - 1000]
    from offload import state as st
    w.puller().round()
    assert w.rec()["state"] == "refused" and "size" in w.rec()["reason"]
    assert st.get(w.db, RID)["sha256"] == "oldsha"


def test_the_hold_goes_after_the_grace_only_for_the_same_inode(tmp_path, monkeypatch):
    from offload import substitute as sub
    w = world(tmp_path, monkeypatch)
    w.puller().round()
    assert sub.prune_holds(w.db, w.deps) == 0 and os.path.exists(w.held)  # inside the 7 days
    u = sub.undo_all(w.db)[RID]
    sub._put(w.db, sub.UNDO_KEY, RID, {**u, "swapped": u["swapped"] - 8 * 86400})
    os.rename(w.held, w.held + ".real")
    open(w.held, "wb").write(OLD)  # another file under the hold's name
    assert sub.prune_holds(w.db, w.deps) == 0 and os.path.exists(w.held)
    os.remove(w.held)
    os.rename(w.held + ".real", w.held)
    assert sub.prune_holds(w.db, w.deps) == 1 and not os.path.exists(w.held)
    assert RID not in sub.undo_all(w.db) and open(w.lib, "rb").read() == NEW


def test_undo_puts_the_held_file_back(tmp_path, monkeypatch):
    from offload import slowpull, state as st, substitute as sub
    w = world(tmp_path, monkeypatch)
    before = st.get(w.db, RID)
    w.puller().round()
    s_new = os.stat(w.lib)
    assert slowpull.undo(w.db, w.deps, RID, idle=lambda r: False) == "the file is open or being played"
    w.holders = [9]
    assert slowpull.undo(w.db, w.deps, RID, idle=lambda r: True) == "the file is open or being played"
    w.holders = []
    assert slowpull.undo(w.db, w.deps, RID, idle=lambda r: True) is None
    s = os.stat(w.lib)
    assert open(w.lib, "rb").read() == OLD and s.st_ino == w.old_ino and s.st_ino != s_new.st_ino
    assert not os.path.exists(w.held) and not jrn(w) and RID not in sub.undo_all(w.db)
    row = st.get(w.db, RID)
    assert all(row[k] == before[k] for k in ("size", "mtime_ns", "ino", "sha256", "nzb_path", "remote_path",
                                             "release_name", "last_check_ts", "state"))
    assert slowpull.undo(w.db, w.deps, RID, idle=lambda r: True) == "no slow replacement of this row is held"


def test_undo_refuses_when_the_hold_is_another_file_or_l_changed(tmp_path, monkeypatch):
    from offload import slowpull
    w = world(tmp_path, monkeypatch)
    w.puller().round()
    os.rename(w.held, w.held + ".real")
    open(w.held, "wb").write(OLD)
    assert "not the file" in slowpull.undo(w.db, w.deps, RID, idle=lambda r: True)
    os.remove(w.held)
    os.rename(w.held + ".real", w.held)
    os.rename(w.lib, w.lib + ".x")
    open(w.lib, "wb").write(NEW)
    assert "not the file that was swapped in" in slowpull.undo(w.db, w.deps, RID, idle=lambda r: True)


def test_the_plan_is_read_again_so_the_rate_and_a_removed_row_take_effect(tmp_path, monkeypatch):
    from offload import slowpull
    w = world(tmp_path, monkeypatch)

    def change(n):
        if n == 4:
            w.plan(rows=())
    w.on_read = change
    monkeypatch.setattr(slowpull, "PLAN_EVERY_S", 0)  # the plan is read again on every read
    p = w.puller()
    p.round()
    assert w.rec()["done"] < SIZE and w.rec()["state"] == "pulling" and open(w.lib, "rb").read() == OLD
    w.on_read = None
    w.plan(mbit=8)
    t0 = w.clock()
    p.round()
    assert w.clock() - t0 <= SIZE / (8 * 125000) + 2 and open(w.lib, "rb").read() == NEW


def test_the_service_idles_without_a_plan_and_builds_no_clients(tmp_path, monkeypatch):
    import types
    from offload import slowpull, wiring
    c = Clock()
    s = Stop(c)

    def boom(*a, **k):
        raise AssertionError("clients built with no plan")
    monkeypatch.setattr(wiring, "substitute_deps", boom)
    monkeypatch.setenv("SLOWPULL_DIR", str(tmp_path))
    from offload import state as st
    db = tmp_path / "t.db"
    st.open_db(str(db))
    orig = s.wait

    def wait(t=None):
        s.flag = True
        return orig(t)
    s.wait = wait
    slowpull.forever(types.SimpleNamespace(db=str(db)), s)
    assert s.waits == [slowpull.IDLE_S]


def test_a_busy_database_at_the_start_does_not_end_the_thread(tmp_path, monkeypatch):
    import sqlite3
    import types
    from offload import slowpull, state as st
    monkeypatch.setenv("SLOWPULL_DIR", str(tmp_path))
    real, tries = st.open_db, []

    def busy(path):
        tries.append(path)
        if len(tries) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(path)
    monkeypatch.setattr(st, "open_db", busy)
    waits = []
    stop = types.SimpleNamespace(is_set=lambda: len(waits) >= 2, wait=waits.append)
    slowpull.forever(types.SimpleNamespace(db=str(tmp_path / "t.db")), stop)
    assert len(tries) == 2 and len(waits) == 2  # asked again a pass later, then open


def test_a_size_call_that_fails_for_another_reason_than_404_is_not_a_vanished_import(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    w.on_read = lambda n: (_ for _ in ()).throw(RuntimeError("read failed: TimeoutError")) if n == 6 else None
    w.puller().round()
    assert w.importer.calls == 1 and w.rec()["done"] < SIZE
    w.on_read = None
    real = w.reader.size

    def slow(remote):
        raise RuntimeError("read failed: TimeoutError")  # AltMount busy or restarting: the import is still there
    w.reader.size = slow
    w.puller().round()
    assert w.importer.calls == 1  # no second import of the same NZB
    w.reader.size = real
    w.puller().round()
    assert w.importer.calls == 1 and open(w.lib, "rb").read() == NEW


def test_a_resume_without_a_saved_hash_state_still_hashes_the_whole_file(tmp_path, monkeypatch):
    from offload import sha256resume, state as st
    monkeypatch.setattr(sha256resume, "_L", None)  # no libcrypto: state() is None, nothing can be restored
    w = world(tmp_path, monkeypatch)
    w.on_read = lambda n: setattr(w.stop, "flag", n >= 6)
    w.puller().round()
    assert 0 < w.rec()["done"] < SIZE
    w.stop.flag, w.on_read = False, None
    w.puller().round()
    assert st.get(w.db, RID)["sha256"] == hashlib.sha256(NEW).hexdigest()


def test_a_library_file_that_is_not_the_one_the_check_saw_is_refused_before_a_byte_is_read(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    p = os.path.join(w.slow, RID + ".json")
    meta = json.load(open(p))
    json.dump({**meta, "own_size": len(OLD) + 1}, open(p, "w"))
    w.puller().round()
    assert w.rec()["state"] == "refused" and not w.reader.reads and not os.path.exists(w.stage)


def test_a_refusal_never_removes_the_old_file_a_crashed_swap_left_at_the_staging_name(tmp_path, monkeypatch):
    from offload import ops, slowpull
    w = world(tmp_path, monkeypatch)
    w.holders = [1]
    p = w.puller()
    p.round()  # all bytes staged, the swap waits
    rec = w.rec()
    j = {"id": RID, "lib": w.lib, "tmp": w.stage, "to": w.held, "want": os.stat(w.stage).st_ino, "gone": w.old_ino,
         "row": {}, "before": {}, "undo": None, "arr": None}
    slowpull.sub._put(w.db, slowpull.JRN, RID, j)
    ops._exchange(w.stage, w.lib)  # the crash: L is the new file, the old one is at the staging name
    os.rename(w.lib, w.lib + ".x")  # and then somebody replaced L
    open(w.lib, "wb").write(b"third")
    w.holders = []
    p.round()
    assert rec["state"] == "ready"
    assert open(w.stage, "rb").read() == OLD  # the only copy of the original is still there


def test_an_open_swap_journal_is_finished_even_when_the_plan_is_gone(tmp_path, monkeypatch):
    import types
    from offload import register, slowpull, state as st, wiring
    w = world(tmp_path, monkeypatch)
    real = os.rename
    monkeypatch.setattr(slowpull.os, "rename", lambda a, b: (_ for _ in ()).throw(OSError("crash")))
    w.puller().round()
    monkeypatch.setattr(slowpull.os, "rename", real)
    assert jrn(w)
    os.remove(os.path.join(w.slow, "plan.json"))
    monkeypatch.setattr(wiring, "substitute_deps", lambda cfg: w.deps)
    monkeypatch.setattr(register, "clients_from_env", lambda env: ([], []))
    monkeypatch.setenv("SLOWPULL_DIR", w.slow)
    orig = w.stop.wait
    w.stop.wait = lambda t=None: (setattr(w.stop, "flag", True), orig(t))[1]
    slowpull.forever(types.SimpleNamespace(db=str(tmp_path / "t.db")), w.stop)
    assert not jrn(w) and open(w.held, "rb").read() == OLD
    assert st.get(w.db, RID)["sha256"] == hashlib.sha256(NEW).hexdigest()


def test_a_stop_between_the_swap_and_the_note_of_it_is_not_a_refusal(tmp_path, monkeypatch):
    from offload import slowpull
    w = world(tmp_path, monkeypatch)
    real = slowpull.Puller.done

    def boom(self, rid, rec, meta):
        raise RuntimeError("crash")
    monkeypatch.setattr(slowpull.Puller, "done", boom)
    w.puller().round()
    monkeypatch.setattr(slowpull.Puller, "done", real)
    # the swap is complete and its journal closed; only the record still says "ready"
    assert open(w.lib, "rb").read() == NEW and not jrn(w) and w.rec()["state"] == "ready" and not w.notified
    w.puller().round()
    assert w.rec()["state"] == "done" and w.status()["state"] == "done" and not w.alerts
    assert w.notified == [(RID, w.lib)]
    assert open(w.lib, "rb").read() == NEW and open(w.held, "rb").read() == OLD


def test_bytes_whose_checkpoint_could_not_be_saved_are_read_again(tmp_path, monkeypatch):
    from offload import slowpull, state as st
    w = world(tmp_path, monkeypatch)
    real, bad = os.fsync, []

    def cut(n):
        if n == 6:  # 320 KiB are written, the last checkpoint (and its hash state) is of 256 KiB
            bad.append(n)
            raise RuntimeError("read failed")

    def fsync(fd):
        if bad:
            raise OSError(5, "Input/output error")
        return real(fd)
    w.on_read = cut
    monkeypatch.setattr(slowpull.os, "fsync", fsync)
    w.puller().round()
    monkeypatch.setattr(slowpull.os, "fsync", real)
    assert w.rec()["done"] == 256 * KIB
    w.on_read = None
    w.puller().round()
    assert open(w.lib, "rb").read() == NEW
    assert st.get(w.db, RID)["sha256"] == hashlib.sha256(NEW).hexdigest()


def test_a_row_is_open_until_its_replacement_is_done_or_refused(tmp_path, monkeypatch):
    from offload import slowpull, state as st
    w = world(tmp_path, monkeypatch)
    w.plan(rows=(RID, "other"))
    for state, want in ((None, {RID, "other"}), ("pulling", {RID, "other"}), ("done", {"other"}), ("refused", {"other"})):
        if state:
            st.kv_set(w.db, f"slowpull:{RID}", {"state": state})
        assert slowpull.open_rows(w.db, w.slow) == want
    assert slowpull.open_rows(w.db, w.slow + "/none") == set()


def test_a_row_with_an_open_replacement_is_not_offloaded(tmp_path, monkeypatch):
    from offload import slowpull
    from test_runner import World as RW
    r = RW(tmp_path, monkeypatch)
    for i, rid in enumerate(("a", "b"), 1):
        r.row(rid, i, r.movie(i), "whole")
    monkeypatch.setattr(slowpull, "open_rows", lambda db: {"a"})
    r.run()
    assert r.ops("demote") == ["b"]
