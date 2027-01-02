"""Round two of the substitute swap: the link is never rolled back once it is made (C13), one kv
key per record, the resolution and sound bar, local originals kept in a hold, undo that restores
what the row was, and the hash build that takes no read token for a release that changed."""
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_substitute as TS  # noqa: E402
from test_substitute_swap import OLD, Crash, coherent, facts, keep_original, once  # noqa: E402


# ---- the sound and picture bar

def tracks(*spec):
    return [{"lang": lg, "codec": c, "channels": n, "lossless": ll, "commentary": bool(cm[0]) if cm else False}
            for lg, c, n, ll, *cm in spec]


def test_an_unknown_resolution_is_refused(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    new = facts()
    new.pop("width"), new.pop("height")
    assert "picture size" in w.sub.same_cut(facts(), new, w.deps)
    own = facts()
    own.pop("width"), own.pop("height")
    assert "picture size" in w.sub.same_cut(own, facts(), w.deps)


def test_a_cropped_release_of_the_same_class_is_accepted(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    assert w.sub.same_cut(facts(width=1920, height=1080), facts(width=1920, height=800),
                          w.deps) is None
    assert w.sub.same_cut(facts(width=3840, height=2160), facts(width=3840, height=1600),
                          w.deps) is None
    assert "resolution" in w.sub.same_cut(facts(width=3840, height=2160),
                                          facts(width=1920, height=1080), w.deps)


def test_lossless_surround_is_never_replaced_by_stereo_aac(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    own = facts(audio_tracks=tracks(("eng", "truehd", 8, True)))
    for bad in (tracks(("eng", "aac", 2, False)), tracks(("eng", "ac3", 6, False)),
                tracks(("eng", "dts", 6, False))):
        assert "sound" in w.sub.same_cut(own, facts(audio_tracks=bad), w.deps)
    assert w.sub.same_cut(own, facts(audio_tracks=tracks(("eng", "truehd", 8, True))),
                          w.deps) is None
    assert w.sub.same_cut(own, facts(audio_tracks=tracks(("eng", "flac", 8, True))),
                          w.deps) is None


def test_channels_that_cannot_be_read_are_a_difference(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    only_langs = {"duration_s": 7200.0, "audio": ["eng"], "subs": ["eng"], "width": 1920,
                  "height": 1080}
    assert w.sub.same_cut(only_langs, facts(), w.deps)
    assert w.sub.same_cut(facts(), only_langs, w.deps)


def test_each_language_needs_its_own_track(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    own = facts(audio=["eng", "fra"], audio_tracks=tracks(
        ("eng", "ac3", 6, False), ("fra", "ac3", 6, False)))
    one = facts(audio=["eng"], audio_tracks=tracks(("eng", "ac3", 6, False)))
    # a replacement or a donor keeps only English (Penn 12-19): the French dub may go, our English may not get worse
    assert w.sub.same_cut(own, one, w.deps, donor=True) is None
    assert w.sub.same_cut(own, one, w.deps) is None
    assert "worse than ours" in w.sub.same_cut(own, facts(audio=["eng"], audio_tracks=tracks(
        ("eng", "aac", 2, False))), w.deps)


def test_a_replacement_needs_only_english_sound(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    eng = facts(audio=["eng"], audio_tracks=tracks(("eng", "eac3", 6, False)))
    # The Rip: ours German first with English beside it, the English-only release is taken
    dual = facts(audio=["deu", "eng"], audio_tracks=tracks(("deu", "eac3", 6, False), ("eng", "eac3", 6, False)))
    assert w.sub.same_cut(dual, eng, w.deps) is None
    # the same German-first layout still has to cover both, as before
    assert w.sub.same_cut(dual, dual, w.deps) is None
    # ours English first: a release that opens with German is refused, it would play German first
    assert "another language" in w.sub.same_cut(eng, dual, w.deps)
    # a film with no English sound keeps its own language
    jpn = facts(audio=["jpn"], audio_tracks=tracks(("jpn", "flac", 2, True)))
    assert "another language" in w.sub.same_cut(jpn, eng, w.deps)
    # an English commentary of ours is English sound: still needed
    com = facts(audio=["eng", "deu", "eng"], audio_tracks=tracks(
        ("eng", "eac3", 6, False), ("deu", "eac3", 6, False), ("eng", "ac3", 2, False, True)))
    assert "commentary" in w.sub.same_cut(com, eng, w.deps)
    assert w.sub.english_bar(jpn) is jpn


def test_a_wholly_unlabelled_sound_is_taken_as_the_other_files_one_language(tmp_path, monkeypatch):
    # row 2052c79a (job 1225): every other release of an episode was refused as "first sound track in
    # another language, or one of the two is not labelled" and the live rebuild gave up mid-play
    w = TS.world(tmp_path, monkeypatch)
    unl = facts(audio=[None], audio_tracks=tracks((None, "ac3", 6, False)))
    eng = facts()
    assert w.sub.same_cut(eng, unl, w.deps) is None  # theirs unlabelled
    assert w.sub.same_cut(unl, eng, w.deps) is None  # ours unlabelled
    # the rest of the bar still holds once a language is assumed
    stereo = facts(audio=[None], audio_tracks=tracks((None, "aac", 2, False)))
    assert "worse than ours" in w.sub.same_cut(eng, stereo, w.deps)


def test_no_language_is_assumed_beside_two_labelled_ones(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    two = facts(audio=["eng", "fra"], audio_tracks=tracks(("eng", "ac3", 6, False), ("fra", "ac3", 6, False)))
    unl = facts(audio=[None, None], audio_tracks=tracks((None, "ac3", 6, False), (None, "ac3", 6, False)))
    assert "not labelled" in w.sub.same_cut(two, unl, w.deps)
    assert "not labelled" in w.sub.same_cut(unl, two, w.deps)
    # a labelled track in another language is still another language
    deu = facts(audio=["deu"], audio_tracks=tracks(("deu", "ac3", 6, False)))
    assert w.sub.same_cut(facts(), deu, w.deps) == "its first sound track is in another language"
    # partly labelled (a main track has a language): nothing is assumed either
    part = facts(audio=[None, "eng"], audio_tracks=tracks((None, "ac3", 6, False), ("eng", "ac3", 6, False)))
    assert "not labelled" in w.sub.same_cut(facts(), part, w.deps)


def test_assume_lang_leaves_the_inputs_alone(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    unl = facts(audio=[None], audio_tracks=tracks((None, "ac3", 6, False), (None, "ac3", 2, False, True)))
    own, new = w.sub.assume_lang(facts(), unl)
    assert new["audio"] == ["eng"] and [t["lang"] for t in new["audio_tracks"]] == ["eng", "eng"]
    assert unl["audio"] == [None] and unl["audio_tracks"][0]["lang"] is None
    assert own == facts()


def test_a_second_copy_of_the_same_mix_is_covered_by_one_track_as_good(tmp_path, monkeypatch):
    # row 1e5babf2 (job 1144): ours is DTS-HD MA 5.1 plus an E-AC3 5.1 copy; the release has one
    # DTS-HD MA 5.1, FLAC stereo and commentaries. Nothing a viewer hears is lost.
    w = TS.world(tmp_path, monkeypatch)
    own = facts(audio=["eng", "eng"], audio_tracks=tracks(
        ("eng", "dts", 6, True), ("eng", "eac3", 6, False)))
    new = facts(audio=["eng"] * 4, audio_tracks=tracks(
        ("eng", "flac", 2, True), ("eng", "dts", 6, True), ("eng", "ac3", 2, False, True),
        ("eng", "ac3", 2, False, True)))
    assert w.sub.same_cut(own, new, w.deps) is None
    # a stereo track of ours is covered by the 5.1 one as well
    own2 = facts(audio=["eng", "eng"], audio_tracks=tracks(
        ("eng", "ac3", 6, False), ("eng", "aac", 2, False)))
    assert w.sub.same_cut(own2, facts(audio_tracks=tracks(("eng", "ac3", 6, False))), w.deps) is None


def test_a_commentary_is_never_lost_and_never_counts_as_the_film_sound(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    own = facts(audio=["eng", "eng"], audio_tracks=tracks(
        ("eng", "ac3", 6, False), ("eng", "ac3", 2, False, True)))
    assert "no commentary track in eng" in w.sub.same_cut(
        own, facts(audio=["eng", "eng"], audio_tracks=tracks(
            ("eng", "ac3", 6, False), ("eng", "ac3", 6, False))), w.deps)
    # two commentaries of ours need two in the release
    own3 = facts(audio=["eng"] * 3, audio_tracks=tracks(
        ("eng", "ac3", 6, False), ("eng", "ac3", 2, False, True), ("eng", "ac3", 2, False, True)))
    assert "commentary" in w.sub.same_cut(own3, facts(audio=["eng"] * 2, audio_tracks=tracks(
        ("eng", "ac3", 6, False), ("eng", "ac3", 2, False, True))), w.deps)
    # a 5.1 commentary does not stand in for our 5.1 film sound
    assert "no sound track in eng" in w.sub.same_cut(
        facts(audio_tracks=tracks(("eng", "ac3", 6, False))),
        facts(audio_tracks=tracks(("eng", "ac3", 6, False, True))), w.deps)


# ---- C13: once L is the new entry nothing rolls the swap back

def test_a_failure_after_the_link_is_made_rolls_forward_not_back(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    real = w.sub._swap_link

    def link_then_raise(rec):
        real(rec)
        raise OSError("fsync of the directory failed")
    monkeypatch.setattr(w.sub, "_swap_link", link_then_raise)
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert r.ok
    new = TS.new_row(w)
    assert new["id"] != OLD
    assert os.path.basename(os.readlink(w.lib)) == os.path.basename(new["stub_path"])
    assert os.path.exists(new["stub_path"])  # L does not dangle
    assert w.sub.journal_all(w.db) == {}


def test_recovery_does_not_roll_back_a_link_that_is_made(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    real = w.sub._swap_link

    def link_then_die(rec):
        real(rec)
        raise Crash("after the link")
    monkeypatch.setattr(w.sub, "_swap_link", link_then_die)
    with pytest.raises(Crash):
        w.sub.substitute_release(w.db, w.row, w.deps)
    monkeypatch.setattr(w.sub, "_swap_link", real)
    out = w.sub.recover_swaps(w.db, w.deps)
    assert out == {"back": 0, "forward": 1, "stuck": 0, "ids": []}
    coherent(w, "new")


def test_recovery_keeps_the_journal_when_the_new_stub_is_gone_but_l_is_new(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    once(monkeypatch, w.sub, "forget_import")
    with pytest.raises(Crash):
        w.sub.substitute_release(w.db, w.row, w.deps)
    new = TS.new_row(w)
    os.unlink(new["stub_path"])  # the new entry vanished: L is "new" and dangles
    out = w.sub.recover_swaps(w.db, w.deps)
    assert out["stuck"] == 1 and out["back"] == 0
    assert w.sub.journal_all(w.db)  # kept for a person, not dropped
    assert os.path.basename(os.readlink(w.lib)) == os.path.basename(new["stub_path"])
    failed = [e for e in w.st.events(w.db, OLD) if e["kind"] == "substitute_failed"]
    assert failed
    # the runner asks again every pass: the journal stays, the row's log does not grow with it
    assert w.sub.recover_swaps(w.db, w.deps)["stuck"] == 1 and w.sub.journal_all(w.db)
    assert [e for e in w.st.events(w.db, OLD) if e["kind"] == "substitute_failed"] == failed


# ---- one kv key per record

def test_records_are_one_key_each_so_two_writers_never_lose_one(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    other = w.st.open_db(str(tmp_path / "t.db"))
    try:
        w.sub._put(w.db, w.sub.UNDO_KEY, "n1", {"old": "a"})
        w.sub._put(other, w.sub.UNDO_KEY, "n2", {"old": "b"})
        w.sub._put(w.db, w.sub.UNDO_KEY, "n3", {"old": "c"})
        w.sub._del(other, w.sub.UNDO_KEY, "n3")
        assert set(w.sub.undo_all(w.db)) == {"n1", "n2"}
        assert set(w.sub.undo_all(other)) == {"n1", "n2"}
    finally:
        other.close()


def test_threads_writing_different_ids_keep_every_record(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    errs = []

    def put(i):
        c = w.st.open_db(str(tmp_path / "t.db"))
        try:
            for j in range(10):
                w.sub._put(c, w.sub.JOURNAL_KEY, f"t{i}-{j}", {"old": "x", "nid": f"t{i}-{j}"})
        except Exception as e:  # noqa: BLE001
            errs.append(e)
        finally:
            c.close()
    ts = [threading.Thread(target=put, args=(i,)) for i in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs
    assert len(w.sub.journal_all(w.db)) == 40


# ---- the link swap itself

def link_rec(w, tmp_path, target_name="new-entry.mkv"):
    (tmp_path / "stubs" / target_name).write_bytes(b"new")
    return {"op": "swap", "nid": "n" * 16, "lib": w.lib, "new_lib": w.lib,
            "old_name": "aaaaaaaaaaaaaaaa.mkv", "target": str(tmp_path / "stubs" / target_name)}


def test_a_link_that_is_not_the_old_entry_is_exchanged_back(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    other = tmp_path / "stubs" / "somebody-else.mkv"
    other.write_bytes(b"x")
    os.unlink(w.lib)
    os.symlink(str(other), w.lib)  # L is not what this swap replaces
    rec = link_rec(w, tmp_path)
    with pytest.raises(OSError):
        w.sub._swap_link(rec)
    assert os.readlink(w.lib) == str(other)  # what was there is back
    assert not os.path.lexists(w.sub._tmp_of(rec))


def test_a_stale_tmp_link_is_cleared_by_the_swap_and_by_recovery(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    rec = link_rec(w, tmp_path)
    os.symlink("/nowhere", w.sub._tmp_of(rec))  # a crash left it
    assert w.sub._sweep_tmp(rec) is True
    assert not os.path.lexists(w.sub._tmp_of(rec))
    os.symlink("/nowhere", w.sub._tmp_of(rec))
    w.sub._swap_link(rec)  # a stale one in the way does not stop the swap
    assert os.path.basename(os.readlink(w.lib)) == "new-entry.mkv"
    assert not os.path.lexists(w.sub._tmp_of(rec))


def test_a_crash_between_the_exchange_and_the_cleanup_is_swept_by_recovery(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    real = w.sub.os.unlink
    hit = []

    def die_once(p, *a, **k):
        if not hit and w.sub.TMP in str(p) and os.path.lexists(p):
            hit.append(p)
            raise Crash("unlink")
        return real(p, *a, **k)
    monkeypatch.setattr(w.sub.os, "unlink", die_once)
    with pytest.raises(Crash):
        w.sub.substitute_release(w.db, w.row, w.deps)
    assert hit and os.path.lexists(hit[0])  # the old entry sits in the tmp name
    monkeypatch.setattr(w.sub.os, "unlink", real)
    assert w.sub.recover_swaps(w.db, w.deps)["forward"] == 1
    assert not [n for n in os.listdir(os.path.dirname(w.lib)) if w.sub.TMP in n]
    coherent(w, "new")


# ---- undo gives the row back what it was

def test_undo_restores_the_recorded_state_and_note(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    keep_original(w)
    w.st.upsert(w.db, {"id": OLD, "state": "failed", "restore_note": "marked failed by hand"})
    w.row = w.st.get(w.db, OLD)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    r = w.sub.undo_substitute(w.db, nid, w.deps)
    assert r.ok and r.state == "failed"
    old = w.st.get(w.db, OLD)
    assert (old["state"], old["restore_note"]) == ("failed", "marked failed by hand")
    assert w.st.by_path(w.db, w.lib)["id"] == OLD


# ---- the proof

def test_the_originals_grace_days_start_when_the_substitute_is_proven(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    with w.db:
        w.db.execute("UPDATE files SET updated_ts=5 WHERE id=?", (OLD,))
    w.bg[0]()
    assert w.st.get(w.db, OLD)["updated_ts"] > 1000


class Reads:
    def __init__(self):
        self.taken = 0

    def take(self):
        self.taken += 1
        return True


def test_a_release_whose_size_changed_takes_no_read_token(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    w.deps.reads = Reads()
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    w.reader.files[TS.NEW_REMOTE] = TS.DATA[:-1000]
    w.bg[0]()
    assert w.deps.reads.taken == 0
    nid = TS.new_row(w)["id"]
    assert [e for e in w.st.events(w.db, nid) if e["kind"] == "substitute_hash_failed"]
    assert not w.st.get(w.db, nid)["sha256"]


def test_the_read_token_is_taken_when_the_size_matches(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    w.deps.reads = Reads()
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    w.bg[0]()
    assert w.deps.reads.taken == 1


def test_undo_records_that_cannot_be_used_are_pruned(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    keep_original(w)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    assert w.sub.prune_undo(w.db) == 0 and nid in w.sub.undo_all(w.db)
    os.unlink(w.st.get(w.db, OLD)["stub_path"])  # the original's stub is gone
    assert w.sub.prune_undo(w.db) == 1
    assert w.sub.undo_all(w.db) == {}


# ---- the crash case for a changed name checks the end state

def test_a_swap_that_changes_the_name_crashes_and_recovers_cleanly(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    monkeypatch.setattr(w.sub.ops, "_restore_name", lambda remote, lib, keep: "Movie.mp4")
    w.reader.files["/new/Movie.mp4"] = TS.DATA
    w.importer.remote = "/new/Movie.mp4"
    once(monkeypatch, w.st, "note_only_follow")
    with pytest.raises(Crash):
        w.sub.substitute_release(w.db, w.row, w.deps)
    out = w.sub.recover_swaps(w.db, w.deps)
    assert out["stuck"] == 0 and out["forward"] == 1
    new_lib = os.path.join(os.path.dirname(w.lib), "Movie.mp4")
    assert not os.path.lexists(w.lib)  # the old name is gone
    owner = w.st.by_path(w.db, new_lib)
    assert owner and owner["id"] != OLD and owner["state"] == "offloaded"
    assert os.path.basename(os.readlink(new_lib)) == os.path.basename(owner["stub_path"])
    assert os.path.exists(owner["stub_path"])
    assert w.sub.journal_all(w.db) == {}


# ---- a local original is moved to a hold and never deleted

def local_world(tmp_path, monkeypatch, **kw):
    w = TS.world(tmp_path, monkeypatch, **kw)
    stub = w.row["stub_path"]
    os.unlink(w.lib)
    with open(w.lib, "wb") as f:
        f.write(b"the local original")
    with w.db:
        w.db.execute("UPDATE files SET state='whole', stub_path=NULL, nzb_path=NULL WHERE id=?",
                     (OLD,))
    os.unlink(stub)
    w.row = w.st.get(w.db, OLD)
    w.ino = os.stat(w.lib).st_ino
    w.held = str(tmp_path / "stubs" / f"{OLD}.held")
    return w


def test_a_local_file_is_replaced_and_its_original_kept(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert r.ok, r.reason
    new = TS.new_row(w)
    assert new["id"] != OLD and os.path.islink(w.lib)
    assert os.path.basename(os.readlink(w.lib)) == os.path.basename(new["stub_path"])
    assert os.stat(w.held).st_ino == w.ino  # the very file, not a copy
    assert open(w.held, "rb").read() == b"the local original"
    assert w.sub.original_held(w.db, OLD) is False  # a local original is proven before the link
    assert w.bg == [] and TS.new_row(w)["sha256"]


def test_undo_of_a_local_swap_puts_the_original_file_back(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    r = w.sub.undo_substitute(w.db, nid, w.deps)
    assert r.ok, r.reason
    assert not os.path.islink(w.lib) and os.stat(w.lib).st_ino == w.ino
    assert not os.path.lexists(w.held)
    assert w.st.get(w.db, OLD)["state"] == "whole"
    assert w.st.by_path(w.db, w.lib)["id"] == OLD


def _promote(w, nid):
    """What a play does to the substitute: L becomes a plain local file, the row 'whole'."""
    os.unlink(w.lib)
    with open(w.lib, "wb") as f:
        f.write(b"the promoted substitute")
    with w.db:
        w.db.execute("UPDATE files SET state='whole' WHERE id=?", (nid,))
    return os.stat(w.lib).st_ino


def test_undo_of_a_promoted_local_swap_keeps_the_substitute_file(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    sino = _promote(w, nid)
    r = w.sub.undo_substitute(w.db, nid, w.deps)
    assert r.ok, r.reason
    assert os.stat(w.lib).st_ino == w.ino and open(w.lib, "rb").read() == b"the local original"
    assert os.stat(w.held).st_ino == sino  # the substitute's file is kept in the hold
    o, n = w.st.get(w.db, OLD), w.st.get(w.db, nid)
    assert o["state"] == "whole" and o["lib_path"] == w.lib
    assert n["state"] == "failed" and os.path.basename(n["lib_path"]).startswith(w.sub.DEAD_PREFIX)
    rec = w.sub.undo_all(w.db)[OLD]
    assert rec["old"] == nid and rec["held"] == w.held and rec["old_ino"] == sino and rec["nohash"]
    assert nid not in w.sub.undo_all(w.db)
    # the hold goes after the grace days
    assert w.sub.prune_holds(w.db, w.deps) == 0 and os.path.lexists(w.held)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 8 * 86400)
    assert w.sub.prune_holds(w.db, w.deps) == 1
    assert not os.path.lexists(w.held) and OLD not in w.sub.undo_all(w.db)


@pytest.mark.parametrize("sha,was,queued", [("hybrid", "original", True), ("original", "original", False),
                                            ("hybrid", None, True)])  # None: rebuilt before it was ever hashed
def test_undo_puts_a_rebuilt_file_back_on_its_follow_up(tmp_path, monkeypatch, sha, was, queued):
    w = local_world(tmp_path, monkeypatch)
    w.st.log_event(w.db, OLD, "stitched", {"was": was})
    with w.db:
        w.db.execute("UPDATE files SET sha256=? WHERE id=?", (sha, OLD))
    w.row = w.st.get(w.db, OLD)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    assert w.sub.undo_substitute(w.db, TS.new_row(w)["id"], w.deps).ok
    pend = w.st.kv_get(w.db, "stitched_pending", {}) or {}
    assert (OLD in pend) is queued and (pend.get(OLD) or {}).get("was") == (was if queued else None)


def test_a_second_undo_swaps_the_promoted_file_back(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    sino = _promote(w, nid)
    assert w.sub.undo_substitute(w.db, nid, w.deps).ok
    r = w.sub.undo_substitute(w.db, OLD, w.deps)
    assert r.ok, r.reason
    assert os.stat(w.lib).st_ino == sino and w.st.by_path(w.db, w.lib)["id"] == nid
    assert os.stat(w.held).st_ino == w.ino


def test_undo_refuses_while_the_substitute_is_promoting(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    sino = _promote(w, nid)
    with w.db:
        w.db.execute("UPDATE files SET state='promoting' WHERE id=?", (nid,))
    r = w.sub.undo_substitute(w.db, nid, w.deps)
    assert not r.ok and "no longer owns" in r.reason
    assert os.stat(w.lib).st_ino == sino


def _renamed_promoted(tmp_path, monkeypatch):
    """A local original at Movie.mkv, its substitute swapped in at Movie.mp4 and then promoted
    (a plain file): the two library names differ."""
    w = local_world(tmp_path, monkeypatch)
    monkeypatch.setattr(w.sub.ops, "_restore_name", lambda remote, lib, keep: "Movie.mp4")
    w.reader.files["/new/Movie.mp4"] = TS.DATA
    w.importer.remote = "/new/Movie.mp4"
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = next(iter(w.sub.undo_all(w.db)))
    w.mkv, w.mp4 = w.lib, str(tmp_path / "lib" / "Movie.mp4")
    os.unlink(w.mp4)
    with open(w.mp4, "wb") as f:
        f.write(b"the promoted substitute")
    with w.db:
        w.db.execute("UPDATE files SET state='whole' WHERE id=?", (nid,))
    return w, nid, os.stat(w.mp4).st_ino


def _crash_on(monkeypatch, name, match):
    real = getattr(os, name)
    hit = []

    def boom(*a, **k):
        if not hit and match(*a):
            hit.append(1)
            raise Crash(name)
        return real(*a, **k)
    monkeypatch.setattr(os, name, boom)


def _folder(w):
    return sorted(os.listdir(os.path.dirname(w.lib)))


@pytest.mark.parametrize("step", ["rename", "unlink"])
def test_a_crashed_promoted_undo_with_another_name_puts_the_file_in_the_hold(tmp_path, monkeypatch, step):
    w, nid, sino = _renamed_promoted(tmp_path, monkeypatch)
    if step == "rename":  # the new name is linked and the tmp gone; the promoted file not yet in its hold
        _crash_on(monkeypatch, "rename", lambda a, b=None, *r: a == w.mp4 and b == w.held)
    else:  # linked, the tmp still there as a second link of the original
        _crash_on(monkeypatch, "unlink", lambda p: ".sub-tmp-" in str(p))
    with pytest.raises(Crash):
        w.sub.undo_substitute(w.db, nid, w.deps)
    monkeypatch.undo()
    assert w.sub.recover_swaps(w.db, w.deps)["stuck"] == 0
    assert _folder(w) == ["Movie.mkv"] and os.stat(w.mkv).st_ino == w.ino
    assert os.stat(w.held).st_ino == sino
    rec = w.sub.undo_all(w.db)[OLD]
    assert rec["held"] == w.held and rec["old_ino"] == sino
    assert w.sub.journal_all(w.db) == {}


def test_a_crashed_undo_whose_library_file_changed_puts_the_original_back_in_its_hold(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    _promote(w, nid)
    once(monkeypatch, w.sub.ops, "_exchange")  # the original is out of its hold beside L
    with pytest.raises(Crash):
        w.sub.undo_substitute(w.db, nid, w.deps)
    monkeypatch.undo()
    os.unlink(w.lib)  # an import replaces L before the recovery
    with open(w.lib, "wb") as f:
        f.write(b"something else")
    w.sub.recover_swaps(w.db, w.deps)
    assert os.stat(w.held).st_ino == w.ino
    assert _folder(w) == ["Movie.mkv"] and w.sub.journal_all(w.db) == {}


def test_a_second_undo_swaps_back_when_the_names_differ(tmp_path, monkeypatch):
    w, nid, sino = _renamed_promoted(tmp_path, monkeypatch)
    assert w.sub.undo_substitute(w.db, nid, w.deps).ok
    r = w.sub.undo_substitute(w.db, OLD, w.deps)
    assert r.ok, r.reason
    assert _folder(w) == ["Movie.mp4"] and os.stat(w.mp4).st_ino == sino
    assert os.stat(w.held).st_ino == w.ino and w.st.by_path(w.db, w.mp4)["id"] == nid


def test_a_promoted_undo_does_not_write_over_an_undo_record_of_the_original(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    sino = _promote(w, nid)
    earlier = {"old": "zzzzzzzzzzzzzzzz", "local": True, "held": "/nowhere/z.held", "old_ino": 1}
    w.sub._put(w.db, w.sub.UNDO_KEY, OLD, earlier)
    r = w.sub.undo_substitute(w.db, nid, w.deps)
    assert not r.ok and "kept for its undo" in r.reason
    assert w.sub.undo_all(w.db)[OLD] == earlier and os.stat(w.lib).st_ino == sino
    assert os.stat(w.held).st_ino == w.ino


@pytest.mark.parametrize("promoted", [False, True])
def test_an_undone_release_is_marked_bad_for_the_original(tmp_path, monkeypatch, promoted):
    w = local_world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    new = TS.new_row(w)
    if promoted:
        _promote(w, new["id"])
    assert w.sub.undo_substitute(w.db, new["id"], w.deps).ok
    assert new["nzb_path"] and w.sub.bad_releases(w.db, OLD) == [new["nzb_path"]]


def test_the_undo_needs_the_substitutes_lock_too(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    sino = _promote(w, nid)
    with w.sub.ops._id_lock(w.db, nid) as mine:
        assert mine
        r = w.sub.undo_substitute(w.db, nid, w.deps)
    assert not r.ok and r.reason == w.sub.ops._BUSY
    assert os.stat(w.lib).st_ino == sino and w.st.get(w.db, nid)["state"] == "whole"


@pytest.mark.parametrize("fn", ["_swap_link", "forget_import"])
def test_a_crash_in_a_local_swap_never_loses_the_original(tmp_path, monkeypatch, fn):
    w = local_world(tmp_path, monkeypatch)
    once(monkeypatch, w.sub, fn)
    with pytest.raises(Crash):
        w.sub.substitute_release(w.db, w.row, w.deps)
    out = w.sub.recover_swaps(w.db, w.deps)
    assert out["stuck"] == 0
    held = os.path.lexists(w.held) and os.stat(w.held).st_ino == w.ino
    back = (not os.path.islink(w.lib)) and os.path.exists(w.lib) and os.stat(w.lib).st_ino == w.ino
    assert held or back  # the original is somewhere, always
    assert w.sub.journal_all(w.db) == {}


def test_a_local_file_a_torrent_shares_is_replaced_and_the_torrent_keeps_its_data(tmp_path, monkeypatch):
    w = local_world(tmp_path, monkeypatch)
    seed = str(tmp_path / "seeding.mkv")
    os.link(w.lib, seed)
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert r.ok, r.reason
    assert os.path.islink(w.lib) and os.stat(w.held).st_ino == w.ino == os.stat(seed).st_ino
    assert w.sub.undo_substitute(w.db, TS.new_row(w)["id"], w.deps).ok
    assert os.stat(w.lib).st_ino == w.ino and not os.path.lexists(w.held)
    assert w.sub.substitute_release(w.db, w.st.get(w.db, OLD), w.deps).ok
    with w.db:
        w.db.execute("UPDATE files SET updated_ts=? WHERE id=?", (time.time() - 30 * 86400, OLD))
    assert w.sub.prune_holds(w.db, w.deps) == 0 and os.path.lexists(w.held)  # a torrent has it: it waits for its label
    w.st.kv_set(w.db, f"swap_proof:{TS.new_row(w)['id']}", {"torrent": {"hash": "h"}})
    assert w.sub.prune_holds(w.db, w.deps) == 1 and not os.path.lexists(w.held)
    with open(seed, "rb") as f:
        assert f.read() == b"the local original"


def test_a_forced_subtitle_track_of_ours_must_survive(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    own = facts(subs=["eng", "eng"], subs_forced=["eng"])
    assert "forced" in w.sub.same_cut(own, facts(subs=["eng", "eng"], subs_forced=[]), w.deps)
    assert "forced" in w.sub.same_cut(own, facts(subs=["eng", "eng"], subs_forced=["fra"]), w.deps)
    assert "forced" in w.sub.same_cut(own, facts(subs=["eng", "eng"]), w.deps)  # unreadable
    assert w.sub.same_cut(own, facts(subs=["eng", "eng"], subs_forced=["eng"]), w.deps) is None
    assert w.sub.same_cut(facts(), facts(subs_forced=[]), w.deps) is None  # ours has none


# ---- HDR (Penn 12-11: keep HDR, surround etc.)

@pytest.mark.parametrize("own,new,ok", [
    (["pq"], ["pq"], True),
    (["pq", "dv"], ["pq", "dv"], True),
    (["pq"], ["pq", "dv"], True),            # Dolby Vision on top of HDR10: nothing lost
    ([], ["pq"], True),                      # SDR to HDR10: nothing lost
    (None, [], True),                        # ours not read (an older probe): not held to it
    (["pq"], [], False),                     # HDR10 lost
    (["pq", "dv"], ["pq"], False),           # Dolby Vision lost
    (["pq"], ["dv"], False),                 # profile 5 has no HDR10 layer
    ([], ["dv"], False),                     # profile 5 over SDR: wrong colours off DV screens
    (["pq"], None, False),                   # theirs unread
])
def test_hdr_is_kept(tmp_path, monkeypatch, own, new, ok):
    w = TS.world(tmp_path, monkeypatch)
    o, n = facts(), facts()
    if own is not None:
        o["hdr"] = own
    if new is not None:
        n["hdr"] = new
    elif own is not None:
        n.pop("hdr", None)
    assert (w.sub.same_cut(o, n, w.deps) is None) is ok


@pytest.mark.parametrize("own,new,ok", [
    ((1_740_000_000, "hevc"), (2_930_000_000, "h264"), True),   # the live swap of 12-11: kept
    ((2_930_000_000, "h264"), (1_740_000_000, "hevc"), True),   # the same picture in HEVC
    ((1_740_000_000, "hevc"), (450_000_000, "av1"), False),     # a starved encode
    ((3_000_000_000, "h264"), (2_000_000_000, "h264"), False),
    ((3_000_000_000, "h264"), (2_500_000_000, "h264"), True),
    ((None, "hevc"), (450_000_000, "av1"), True),               # our size unknown: not judged
])
def test_the_real_file_size_keeps_the_picture(tmp_path, monkeypatch, own, new, ok):
    """A season pack's episode or a planned alternative has no listing size of its own: the
    imported file's real size holds it to the same bar as a single listing."""
    w = TS.world(tmp_path, monkeypatch)
    got = w.sub.same_cut(facts(size=own[0], vcodec=own[1]), facts(size=new[0], vcodec=new[1]),
                         w.deps)
    assert (got is None) == ok
    if not ok:
        assert "smaller picture" in got
