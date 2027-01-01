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
                    tierfs_mount="/mnt/t", stat_verdict=lambda path: self.stats[0])
        monkeypatch.setattr(sub, "undo_substitute", lambda db, nid, d, apply=True: self.undone.append(nid) or NS(ok=True))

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
    assert w.booked == [w.sp.BOOK] == [300_000_000] and len(w.decoded) == 12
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


@pytest.mark.parametrize("held", [None, {**OWN, "duration_s": None}])  # no probe result; no run time and none from the arr
def test_an_original_whose_head_cannot_be_probed_is_later_with_one_alert_never_undone(w, held):
    w.facts.pop(b"HELD") if held is None else w.facts.update({b"HELD": held})
    assert w.sweep() == "done" and w.sweep(3601) == "done"
    assert not w.undone and w.alerts == ["swap_proof_original"] and not w.decoded
    assert not w.sp.get(w.db, "new1").get("a") and os.path.exists(w.held)


@pytest.mark.parametrize("play_ms,res", [(7200000, "done"), (6000000, "failed")])
def test_an_original_whose_head_gives_no_run_time_is_held_to_the_arrs(w, play_ms, res):
    w.facts[b"HELD"] = {**OWN, "duration_s": None}
    with w.db:
        w.db.execute("UPDATE files SET play_ms=? WHERE id='old1'", (play_ms,))
    assert w.sweep() == res and bool(w.sp.get(w.db, "new1").get("a")) == (res == "done")
    assert w.undone == ([] if res == "done" else ["new1"]) and w.alerts == ([] if res == "done" else ["swap_proof_failed"])


@pytest.mark.parametrize("kind,said", [("episode", "episode failed"), ("movie", "failed")])
def test_a_failed_proof_says_whether_it_was_an_episodes(w, kind, said):
    with w.db:
        w.db.execute("UPDATE files SET kind=? WHERE id='new1'", (kind,))
    w.facts.pop(b"NEWW")
    w.d.idle_of = lambda new: False  # somebody plays it: the halt comes now, the undo later
    assert w.sweep() == said and not w.undone
    w.d.idle_of = lambda new: True
    assert w.sweep(3601) == said and w.undone == ["new1"] and w.alerts == ["swap_proof_failed"]
    w.sp.put(w.db, "new1", {"undoing": "x"})  # the service was killed after the undo
    w.sub._del(w.db, w.sub.UNDO_KEY, "new1")
    assert w.sweep() == said and w.alerts == ["swap_proof_failed"] * 2


def test_a_new_file_whose_head_cannot_be_probed_is_still_undone(w):
    w.facts.pop(b"NEWW")
    w.facts.pop(b"HELD")  # the new file's fault comes first
    assert w.sweep() == "failed" and w.undone == ["new1"] and w.alerts == ["swap_proof_failed"]


def test_one_bad_place_is_not_enough_three_an_hour_apart_undo(w):
    w.spots = lambda path, t: "bad"
    assert w.sweep() == "done" and not w.undone
    assert w.sweep(60) is None  # not yet an hour
    assert w.sweep(3600) == "done" and not w.undone and w.sp.get(w.db, "new1")["bad_n"] == 2
    assert w.sweep(3601) == "failed" and w.undone == ["new1"] and w.alerts == ["swap_proof_failed"]


def test_a_place_that_decodes_the_second_time_is_proven(w):
    n = []
    w.spots = lambda path, t: "bad" if not n and len(w.decoded) == 5 and not n.append(1) else "ok"
    w.sweep()
    assert not w.sp.get(w.db, "new1").get("a")
    w.sweep(3601)
    assert w.sp.get(w.db, "new1")["a"] and not w.undone


def test_between_two_tries_gone_articles_undo_only_the_second_time_6_hours_later(w):
    w.spots = lambda path, t: "bad"
    w.sweep()
    w.stats[0] = "gone"
    assert w.sweep(3601) == "done" and not w.undone and w.alerts == ["swap_proof_missing"]
    assert w.sweep(3601) is None  # the stamp's 6 hours are not over
    assert w.sweep(6 * 3600) == "failed" and w.undone == ["new1"] and len(w.decoded) == 1


def test_gone_once_then_found_again_does_not_undo(w):
    w.spots = lambda path, t: "bad"
    w.sweep()
    w.stats[0] = "gone"
    w.sweep(3601)
    w.stats[0] = "ok"
    w.sweep(6 * 3600)
    assert not w.undone and not w.sp.get(w.db, "new1").get("missing")


def test_between_two_tries_unchecked_articles_wait(w):
    w.spots = lambda path, t: "bad"
    w.sweep()
    w.stats[0] = "unchecked"
    w.sweep(3601)
    assert len(w.decoded) == 1 and not w.undone


def test_a_mount_that_does_not_answer_is_later_not_undone(w):
    w.spots = lambda path, t: "later" if len(w.decoded) == 3 else "ok"
    assert w.sweep() == "done" and not w.undone and w.alerts == []
    r = w.sp.get(w.db, "new1")
    assert not r.get("a") and r["next"] > w.t
    n = len(w.decoded)
    w.sweep(7200)  # an hour later it is asked again
    assert len(w.decoded) > n and w.sp.get(w.db, "new1").get("a")


def test_a_file_that_can_never_be_read_is_not_later_for_ever_its_articles_are_asked(w):
    w.spots = lambda path, t: "later"  # dead articles read as an input/output error too
    w.sweep()
    w.stats[0] = "gone"
    assert w.sweep(3601) == "done" and not w.undone and w.alerts == ["swap_proof_missing"]
    assert w.sweep(6 * 3600 + 1) == "failed" and w.undone == ["new1"]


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
    w.stats[0] = "gone"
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
    w.stats[0] = "gone"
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


def test_decode_spot_judges_by_exit_code_and_frames_not_stderr(monkeypatch, tmp_path):
    from offload import stitch, swapproof as sp
    f = tmp_path / "m.mkv"
    f.write_bytes(b"x")
    monkeypatch.setattr(stitch, "hw_dec", lambda: [])

    def run(cmd, **kw):
        return NS(returncode=run.rc, stderr=run.err, stdout=run.out)
    monkeypatch.setattr(sp.subprocess, "run", run)
    run.rc, run.err, run.out = 0, b"[hevc] some healthy warning", b"frame=48\nprogress=end\n"
    assert sp.decode_spot(str(f), 12.0) == "ok"
    run.out = b"frame=29\nprogress=end\n"
    assert sp.decode_spot(str(f), 12.0) == "bad"  # zero-filled data gives a picture or two, not 30
    run.out = b"frame=0\nprogress=end\n"
    assert sp.decode_spot(str(f), 12.0) == "bad"
    run.rc, run.err, run.out = 1, b"error while decoding MB", b""
    assert sp.decode_spot(str(f), 12.0) == "bad"
    run.err = b"Input/output error"
    assert sp.decode_spot(str(f), 12.0) == "later"


def test_some_providers_lacking_articles_keep_the_original_with_one_alert(w):
    w.sweep()
    w.age(6)
    w.stats[0] = "partial"
    w.sweep()
    w.sweep(3601)
    assert w.alerts == ["swap_proof_partial"] and not w.undone and not w.sp.get(w.db, "new1").get("b")
    w.stats[0] = "ok"
    w.sweep(3601)
    assert w.sp.get(w.db, "new1")["b"]


def test_stat_verdict_gone_only_when_an_article_is_on_no_provider():
    from offload.swapqueue import stat_verdict as v
    ok = {"status": "ok", "missing_ids": []}
    assert v({"a": ok, "b": ok}) == "ok"
    assert v({"a": {"status": "missing", "missing_ids": ["x"]}, "b": ok}) == "partial"
    assert v({"a": {"status": "missing", "missing_ids": ["x"]}, "b": {"status": "missing", "missing_ids": ["y"]}}) == "partial"
    assert v({"a": {"status": "missing", "missing_ids": ["x", "y"]}, "b": {"status": "missing", "missing_ids": ["y"]}}) == "gone"
    assert v({"a": ok, "b": {"status": "unchecked", "missing_ids": None}}) == "unchecked"


def test_an_offloaded_original_is_proven_from_its_stub_and_blocks_the_stub_pruning(w):
    w.st.upsert(w.db, {"id": "old1", "stub_path": str(w.held)})  # offloaded: no hold, the old stub is the original
    u = w.sub._one(w.db, w.sub.UNDO_KEY, "new1")
    w.sub._put(w.db, w.sub.UNDO_KEY, "new1", {**u, "local": False, "held": None, "nohash": True})
    new = w.st.get(w.db, "new1")
    assert w.sub._unproven(w.db, "new1", w.sub._one(w.db, w.sub.UNDO_KEY, "new1"), new)  # the time alone no longer lets it go
    w.sweep()
    assert w.sp.get(w.db, "new1")["a"] and len(w.decoded) == 12
    w.age(8)
    w.sweep()
    assert w.sp.get(w.db, "new1")["b"]
    u = w.sub._one(w.db, w.sub.UNDO_KEY, "new1")
    assert w.sub._unproven(w.db, "new1", u, new) is False


def test_the_original_without_english_asks_for_its_own_languages(w):
    w.facts[b"HELD"] = {**OWN, "audio_tracks": [{"lang": "deu", "channels": 6}], "audio": ["deu"]}
    w.facts[b"NEWW"] = {**NEW, "audio_tracks": [{"lang": "deu", "channels": 6}], "audio": ["deu"]}
    assert w.sweep() == "done" and w.sp.get(w.db, "new1")["a"]


def test_sound_without_label_or_channel_count_is_not_a_failure(w):
    w.facts[b"HELD"] = {**OWN, "audio_tracks": [{"lang": None, "channels": None}], "audio": [None]}
    w.facts[b"NEWW"] = {**NEW, "audio_tracks": [{"lang": None, "channels": None}], "audio": [None]}
    assert w.sweep() == "done" and w.sp.get(w.db, "new1")["a"]


def test_english_is_asked_when_ours_has_it(w):
    w.facts[b"NEWW"] = {**NEW, "audio_tracks": [{"lang": "deu", "channels": 8}], "audio": ["deu"]}
    assert w.sweep() == "failed"


def test_an_undo_that_is_refused_keeps_the_record_and_alerts_once(w, monkeypatch):
    monkeypatch.setattr(w.sub, "undo_substitute", lambda db, nid, d, apply=True: NS(ok=False))
    w.facts[b"NEWW"] = {**NEW, "duration_s": 100.0}
    assert w.sweep() == "failed" and w.alerts == ["swap_proof_undo_refused"]  # the queue halts whatever happens to the undo
    r = w.sp.get(w.db, "new1")
    assert r["failed"] and r["next"] > w.t
    assert w.sweep(3601) == "done" and w.alerts == ["swap_proof_undo_refused"]  # one alert; tried again each hour


def test_a_kill_inside_the_undo_still_ends_in_the_halt_and_the_alert(w, monkeypatch):
    def killed(db, nid, d, apply=True):
        w.sub._del(db, w.sub.UNDO_KEY, nid)  # the undo went through, the process died before it told anyone
        raise KeyboardInterrupt
    monkeypatch.setattr(w.sub, "undo_substitute", killed)
    w.facts[b"NEWW"] = {**NEW, "duration_s": 100.0}
    with pytest.raises(KeyboardInterrupt):
        w.sweep()
    assert w.sweep(5) == "failed" and w.alerts == ["swap_proof_failed"]
    assert w.sweep(5) is None


def test_no_undo_while_somebody_plays_it(w):
    w.facts[b"NEWW"] = {**NEW, "duration_s": 100.0}
    w.d.idle_of = lambda row: False
    assert w.sweep() == "failed" and not w.undone and w.alerts == []  # the halt does not wait for the viewer
    assert w.sweep(3601) == "done" and not w.undone
    w.d.idle_of = lambda row: True
    assert w.sweep(3601) == "failed" and w.undone == ["new1"]


def test_an_alert_after_10_days_whatever_the_new_row_is(w):
    w.st.upsert(w.db, {"id": "new1", "state": "failed"})
    w.sweep()
    w.sweep(11 * DAY)
    w.sweep(3601)
    assert w.alerts == ["swap_unproven"]


def test_the_torrent_is_labelled_only_after_b_once_and_never_after_an_undo(w):
    w.torrent("dl.mkv")
    w.sweep()  # (a)
    w.sweep(10)
    assert w.labelled == []  # (b) is not in
    w.age(6)
    w.sweep()
    assert w.labelled == ["h1"]


def test_two_torrents_with_the_file_or_a_label_that_is_not_an_arr_are_untouched(w):
    w.torrent("dl.mkv")
    os.link(w.held, w.tmp / "dl2.mkv")
    w.tors["h2"] = {**w.tors["h1"], "files": [{"path": "dl2.mkv", "size": 4}]}
    w.sweep()
    w.age(6)
    w.sweep()
    w.sweep(3601)
    assert w.labelled == []
    w.tors.pop("h2")
    w.tors["h1"]["label"] = "keep"
    w.sweep(3601)
    assert w.labelled == []


def test_a_hold_with_one_name_has_no_torrent_and_deluge_is_asked_once_for_all(w):
    calls = []
    w.tors = {}
    w.deluge = lambda: calls.append(1) or {}
    w.sweep()
    w.age(6)
    w.sweep()
    w.sweep(3601)
    assert calls == []  # one name: nothing to ask
    os.link(w.held, w.tmp / "x.link")
    w.sweep(3601)
    w.sweep(3601)
    assert len(calls) == 2  # once per sweep, an hour apart


def test_decode_spot_on_a_real_clip(tmp_path, monkeypatch):
    import shutil
    from offload import swapproof as sp
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    (tmp_path / "bin").mkdir()
    os.symlink(shutil.which("ffmpeg"), tmp_path / "bin" / "swapproof-read")  # what tiering/Dockerfile does
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    clip = tmp_path / "clip.y4m"  # raw pictures written by hand: nothing is encoded
    clip.write_bytes(b"YUV4MPEG2 W16 H16 F30:1 Ip A1:1 C420jpeg\n" + (b"FRAME\n" + bytes(16 * 16 * 3 // 2)) * 150)
    assert sp.decode_spot(str(clip), 2.0) == "ok"
    bad = tmp_path / "bad.mkv"
    bad.write_bytes(b"not a video at all" * 100)
    assert sp.decode_spot(str(bad), 2.0) == "bad"
    assert sp.decode_spot(str(tmp_path / "gone.mkv"), 2.0) == "later"


def test_a_replacement_of_a_lost_upload_is_never_undone_only_alerted(w):
    w.st.upsert(w.db, {"id": "old1", "stub_path": str(w.held)})
    u = w.sub._one(w.db, w.sub.UNDO_KEY, "new1")
    w.sub._put(w.db, w.sub.UNDO_KEY, "new1", {**u, "local": False, "held": None})  # not an upgrade either: no nohash
    w.facts[b"NEWW"] = {**NEW, "duration_s": 100.0}
    assert w.sweep() == "done" and not w.undone and w.alerts == ["swap_proof_no_undo"]
    w.sweep(DAY + 1)
    assert w.alerts == ["swap_proof_no_undo"] and not w.undone
    w.sub._put(w.db, w.sub.UNDO_KEY, "new1", {**u, "local": False, "held": None, "nohash": True})  # an upgrade: healthy original
    w.sp.put(w.db, "new1", {})
    assert w.sweep(DAY + 1) == "failed" and w.undone == ["new1"]


def test_a_hold_a_torrent_has_stays_until_its_label_is_recorded(w):
    w.age(8)
    os.link(w.held, w.tmp / "dl.mkv")
    assert prune(w) == 0 and w.held.exists()  # proven, but linked: free only once the torrent has its label
    assert prune(w, torrent={"hash": "h1", "at": w.t}) == 1 and not w.held.exists()


def test_a_linked_hold_without_a_label_alerts_after_10_days(w):
    os.link(w.held, w.tmp / "dl.mkv")
    w.sweep()
    w.age(6)
    w.sweep()
    assert w.sp.get(w.db, "new1")["b"]
    w.sweep(11 * DAY)
    w.sweep(3601)
    assert w.alerts == ["swap_unproven"]


def test_a_record_without_swapped_counts_from_the_first_sight(w):
    u = w.sub._one(w.db, w.sub.UNDO_KEY, "new1")
    u.pop("swapped")
    w.sub._put(w.db, w.sub.UNDO_KEY, "new1", u)
    new = w.st.get(w.db, "new1")
    w.sweep()
    w.sp.put(w.db, "new1", {**w.sp.get(w.db, "new1"), "a": w.t, "b": w.t, "first": w.t - 3 * DAY})
    assert w.sp.proven(w.db, "new1", u, new, w.t) is False
    w.sp.put(w.db, "new1", {**w.sp.get(w.db, "new1"), "first": w.t - 8 * DAY})
    assert w.sp.proven(w.db, "new1", u, new, w.t) is True


def test_a_refused_read_is_no_broken_file(w):
    """12-31: the mount's daily budget for background reads was spent; ffmpeg ended with exit 0, no picture and an
    input/output error, and 15 good swaps were undone."""
    p, eio = str(w.stub), b"[in#0/matroska,webm] Error during demuxing: Input/output error"
    assert w.sp.spot_verdict(0, b"frame=0\n", eio, p) == "later"
    assert w.sp.spot_verdict(0, b"frame=1\n", b"", p) == "bad"  # a zero-filled stretch
    assert w.sp.spot_verdict(0, b"frame=48\n", eio, p) == "ok"  # the pictures were there


def test_the_spot_is_decoded_under_the_name_tierfs_never_refuses(w):
    assert w.sp.spot_cmd("/mnt/t/x.mkv", 5.0)[0] == "swapproof-read"
    eio = b"Error reading: Input/output error"
    assert w.sp.spot_verdict(0, b"frame=10\n", eio, str(w.stub)) == "later"  # a short read is never a bad spot, whatever the exit code
    assert w.sp.spot_verdict(1, b"", eio, str(w.stub)) == "later"
