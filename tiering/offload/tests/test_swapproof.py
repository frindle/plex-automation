"""The proof before an original is deleted (offload.swapproof): the comparison, the spots, the STAT, the deletion
rule of prune_holds, the lost-upload undo. Real sqlite and files in a temp dir; probe, decode, STAT and the undo
are fakes. No media file."""
import os
import sys
import time
from types import SimpleNamespace as NS

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402

DAY = 86400
OWN = {"duration_s": 7200.0, "hdr": ["pq", "dv"], "audio_tracks": [{"lang": "eng", "channels": 8}]}
NEW = {"duration_s": 7201.0, "hdr": ["pq", "dv"], "audio_tracks": [{"lang": "eng", "channels": 8}]}


class W:
    def __init__(self, tmp, monkeypatch):
        from offload import state as st, substitute as sub, swapproof as sp
        self.st, self.sub, self.sp, self.t = st, sub, sp, time.time()
        self.tmp, self.tors, self.labelled, self.pairs = tmp, {}, [], [(str(tmp), "/dl")]
        self.db = st.open_db(str(tmp / "t.db"))
        self.held, self.stub = tmp / "x.held", tmp / "new.stub"
        self.held.write_bytes(b"HELD")
        self.stub.write_bytes(b"NEWW")
        self.facts = {b"HELD": OWN, b"NEWW": NEW}
        self.alerts, self.undone, self.decoded, self.booked, self.stats = [], [], [], [], ["ok"]
        self.room, self.spots = True, lambda path, t: "ok"
        st.upsert(self.db, {"id": "old1", "lib_path": "/lib/a.mkv.dead", "state": "failed", "size": 1})
        st.upsert(self.db, {"id": "new1", "lib_path": "/lib/a.mkv", "state": "offloaded", "size": 1000, "head_len": 100,
                            "tail_len": 100, "nzb_path": "u1", "stub_path": str(self.stub), "sha256": "x"})
        with self.db:
            self.db.execute("UPDATE files SET updated_ts=? WHERE id='old1'", (self.t - 30 * DAY,))
        sub._put(self.db, sub.UNDO_KEY, "new1", {"old": "old1", "local": True, "held": str(self.held),
                                                 "old_ino": os.lstat(self.held).st_ino, "swapped": self.t, "new_share": "/lib/a.mkv"})
        self.d = NS(probe=lambda b: self.facts[b[:4]], probe_len=64, runtime_tol_s=10, runtime_tol_frac=0.01,
                    tierfs_mount="/mnt/t", stat_raw=lambda raw: self.stats[0])
        monkeypatch.setattr(sub, "undo_substitute", lambda db, nid, d, apply=True: self.undone.append(nid) or NS(ok=True))
        monkeypatch.setattr("offload.ops._read_restore_nzb", lambda p: b"nzb")

    def book(self, n):
        self.booked.append(n)
        return self.room

    def decode(self, path, t):
        self.decoded.append((path, t))
        return self.spots(path, t)

    def sweep(self, dt=0):
        self.t += dt
        return self.sp.sweep(self.db, self.d, self.book, lambda kind, id, **kw: self.alerts.append(kind), self.t, decode=self.decode,
                             torrents=self.deluge, relabel=lambda h: self.labelled.append(h) or True, pairs=self.pairs)

    def deluge(self):
        if isinstance(self.tors, Exception):
            raise self.tors
        return self.tors

    def torrent(self, name, link=True, save="/dl", files=None, **kw):
        """A torrent with a file `name` that is the held original's inode (link) or only a copy of it"""
        p = self.tmp / name
        os.link(self.held, p) if link else p.write_bytes(b"HELD")
        self.tors = {"h1": {"save_path": save, "label": "radarr", "seeding_time": 5, "files": files or [{"path": name, "size": 4}], **kw}}

    def age(self, days):  # the swap was this long ago
        u = self.sub._one(self.db, self.sub.UNDO_KEY, "new1")
        self.sub._put(self.db, self.sub.UNDO_KEY, "new1", {**u, "swapped": self.t - days * DAY})


@pytest.fixture
def w(tmp_path, monkeypatch):
    return W(tmp_path, monkeypatch)


def test_proof_a_reads_twelve_places_off_the_disk_and_books_200_mb(w):
    assert w.sweep() == "done"
    assert w.booked == [200_000_000] and len(w.decoded) == 12
    assert all(p == "/mnt/t/new.stub" for p, _ in w.decoded)
    ts = [t for _, t in w.decoded]
    assert min(ts) > 7201 * 0.1 and max(ts) < 7201 * 0.9  # only the part that is not on disk
    assert w.sp.get(w.db, "new1")["a"] and not w.undone


@pytest.mark.parametrize("new", [
    {**NEW, "duration_s": 6000.0},
    {**NEW, "audio_tracks": [{"lang": "eng", "channels": 2}]},
    {**NEW, "audio_tracks": [{"lang": "deu", "channels": 8}]},
    {**NEW, "hdr": []},
])
def test_a_different_cut_sound_or_hdr_is_undone(w, new):
    w.facts[b"NEWW"] = new
    assert w.sweep() == "failed"
    assert w.undone == ["new1"] and w.alerts == ["swap_proof_failed"] and not w.decoded


def test_a_place_that_does_not_decode_is_undone(w):
    w.spots = lambda path, t: "bad" if len(w.decoded) == 5 else "ok"
    assert w.sweep() == "failed" and w.undone == ["new1"] and not w.sp.get(w.db, "new1")


def test_a_mount_that_does_not_answer_is_later_not_undone(w):
    w.spots = lambda path, t: "later" if len(w.decoded) == 3 else "ok"
    assert w.sweep() == "done" and not w.undone and w.alerts == []
    r = w.sp.get(w.db, "new1")
    assert not r.get("a") and r["next"] > w.t
    n = len(w.decoded)
    w.sweep(7200)  # an hour later it is asked again
    assert len(w.decoded) > n and w.sp.get(w.db, "new1").get("a")


def test_no_room_in_the_ledger_reads_nothing(w):
    w.room = False
    w.sweep()
    assert not w.decoded and not w.undone and not w.sp.get(w.db, "new1").get("a")


def test_stat_only_in_the_day_before_the_deletion(w):
    w.sweep()  # (a)
    w.age(3)
    assert w.sweep() is None  # too early for (b)
    w.age(6)
    assert w.sweep() == "done" and w.sp.get(w.db, "new1")["b"]


def test_missing_articles_keep_the_original_and_undo_if_they_stay_missing(w):
    w.sweep()
    w.age(6)
    w.stats[0] = "missing"
    w.sweep()
    assert w.alerts == ["swap_proof_missing"] and not w.undone and not w.sp.get(w.db, "new1").get("b")
    w.sweep(3600)  # not yet asked again
    assert not w.undone
    w.age(6)
    w.sweep(7 * 3600)
    assert w.undone == ["new1"] and w.alerts[-1] == "swap_proof_failed"


def test_missing_then_found_again_is_proven(w):
    w.sweep()
    w.age(6)
    w.stats[0] = "missing"
    w.sweep()
    w.stats[0] = "ok"
    w.age(6)
    w.sweep(7 * 3600)
    assert w.sp.get(w.db, "new1")["b"] and not w.undone


def test_unchecked_articles_are_later(w):
    w.sweep()
    w.age(6)
    w.stats[0] = "unchecked"
    w.sweep()
    assert not w.undone and not w.sp.get(w.db, "new1").get("b") and w.alerts == []


def test_one_alert_when_there_is_no_proof_after_10_days(w):
    w.spots = lambda path, t: "later"  # never proven
    w.sweep()
    w.age(11)
    w.sweep(3601)
    assert w.alerts == []  # first seen only now: 10 days of this version's own
    w.sweep(10 * DAY)
    w.sweep(3601)
    assert w.alerts == ["swap_unproven"]


def prune(w, **proof):
    r = {"upload": "u1", "a": w.t, "b": w.t, **proof}
    w.sp.put(w.db, "new1", r)
    return w.sub.prune_holds(w.db, NS())


def test_prune_needs_a_and_b_for_this_upload_and_7_days(w):
    w.age(8)
    w.sp.put(w.db, "new1", {})
    assert w.sub.prune_holds(w.db, NS()) == 0 and w.held.exists()  # no proof: the original stays
    assert prune(w, b=None) == 0 and w.held.exists()
    assert prune(w, a=None) == 0 and w.held.exists()
    assert prune(w, upload="u2") == 0 and w.held.exists()  # another upload
    w.age(3)
    assert prune(w) == 0 and w.held.exists()  # never before 7 days
    w.age(8)
    assert prune(w) == 1 and not w.held.exists()


def test_a_lost_upload_with_a_hold_is_undone_not_swapped_for_a_backup(w, monkeypatch):
    from offload import runner, wiring
    monkeypatch.setattr(wiring, "substitute_deps", lambda cfg: NS())
    me = NS(cfg=NS(apply=True), _once=lambda kind, id, **kw: w.alerts.append(kind))
    lost = [{"id": "new1"}, {"id": "other"}]
    rest = runner.Runner._undo_lost(me, w.db, lost)
    assert w.undone == ["new1"] and rest == [{"id": "other"}] and w.alerts == ["swap_upload_lost"]
    w.undone.clear()
    w.held.unlink()  # the hold is gone: the old way
    assert runner.Runner._undo_lost(me, w.db, [{"id": "new1"}]) == [{"id": "new1"}] and not w.undone
    me.cfg.apply = False
    assert runner.Runner._undo_lost(me, w.db, lost) == lost


def test_decode_spot_answers(monkeypatch, tmp_path):
    from offload import stitch, swapproof as sp
    f = tmp_path / "m.mkv"
    f.write_bytes(b"x")
    monkeypatch.setattr(stitch, "hw_dec", lambda: ["-hwaccel", "vaapi"])
    seen = []

    def run(cmd, **kw):
        seen.append(cmd)
        return NS(returncode=run.rc, stderr=run.err)
    monkeypatch.setattr(sp.subprocess, "run", run)
    run.rc, run.err = 0, b""
    assert sp.decode_spot(str(f), 12.0) == "ok" and "vaapi" in seen[0] and "-ss" in seen[0]
    run.rc, run.err = 1, b"error while decoding MB"
    assert sp.decode_spot(str(f), 12.0) == "bad"
    run.err = b"Input/output error"
    assert sp.decode_spot(str(f), 12.0) == "later"
    assert sp.decode_spot(str(tmp_path / "gone.mkv"), 1.0) == "later"


def test_the_torrent_of_the_original_is_labelled_once_after_proof_a(w):
    w.torrent("dl.mkv")
    w.spots = lambda path, t: "later"
    w.sweep()
    assert w.labelled == []  # (a) is not in yet
    w.spots = lambda path, t: "ok"
    w.sweep(7200)
    assert w.labelled == ["h1"] and w.sp.get(w.db, "new1")["torrent"]["hash"] == "h1"
    w.sweep(7200)
    assert w.labelled == ["h1"]


def test_same_size_but_another_inode_is_untouched(w):
    w.torrent("dl.mkv", link=False)
    w.sweep()
    w.sweep(3601)
    assert w.labelled == [] and "no torrent" in w.sp.get(w.db, "new1")["torrent_why"]


def test_a_torrent_saved_in_the_library_is_untouched(w):
    w.torrent("dl.mkv", save="/data/Media")
    w.pairs = [(str(w.tmp), "/data/Media")]
    w.sweep()
    w.sweep(3601)
    assert w.labelled == []


def test_a_pack_with_a_file_not_swapped_is_untouched(w):
    other = w.tmp / "other.mkv"
    other.write_bytes(b"zz")
    os.link(other, w.tmp / "other.lib")  # another movie's library name
    w.torrent("dl.mkv", files=[{"path": "dl.mkv", "size": 4}, {"path": "other.mkv", "size": 2}])
    w.sweep()
    w.sweep(3601)
    assert w.labelled == [] and "pack" in w.sp.get(w.db, "new1")["torrent_why"]
    os.unlink(w.tmp / "other.lib")  # no other name: only the swapped movie's file is shared
    w.sweep(3601)
    assert w.labelled == ["h1"]


def test_deluge_silent_is_later(w):
    w.tors = OSError("no answer")
    w.sweep()
    assert w.labelled == [] and "no answer" in w.sp.get(w.db, "new1")["torrent_why"]
    w.torrent("dl.mkv")
    w.sweep(3601)
    assert w.labelled == ["h1"]


def test_torrent_of_file_is_one_small_function(w):
    from offload import torrent
    w.torrent("dl.mkv")
    assert torrent.torrent_of_file(str(w.held), w.tors, w.pairs) == ("h1", 5, "radarr")
    assert torrent.torrent_of_file(str(w.tmp / "nothere"), w.tors, w.pairs) is None
