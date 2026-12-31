"""The substitute swap end to end: crash safety at each step (C13), undo, keeping the original
until the new file is proven, verification of the pick, Plex watch state, and the hash build
that is asked again after it gave up (U6). Real files, fakes for the network."""
import os
import sys
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
import test_substitute as TS  # noqa: E402
import test_substitute_real_path as RP  # noqa: E402

OLD = "aaaaaaaaaaaaaaaa"


class Crash(BaseException):
    """The process dies here: not an Exception, so no handler in the code under test sees it."""


def keep_original(w):
    """An offloaded row has a manifest beside its stub; the world's old row gets one."""
    from offload import ops
    ops.write_manifest(str(w.tmp / "man"), {"v": 1, "id": OLD, "stub_path": w.row["stub_path"]})


def once(monkeypatch, obj, name):
    real = getattr(obj, name)
    hit = []

    def boom(*a, **k):
        if not hit:
            hit.append(1)
            raise Crash(name)
        return real(*a, **k)
    monkeypatch.setattr(obj, name, boom)


def coherent(w, expect, retired=False):
    """After recovery L, the rows and the journal agree. expect: "old" or "new"."""
    owner = w.st.by_path(w.db, w.lib)
    assert w.sub.journal_all(w.db) == {}
    base = os.path.basename(os.readlink(w.lib))
    assert owner is not None and base == os.path.basename(owner["stub_path"])
    assert os.path.exists(owner["stub_path"])
    if expect == "old":
        assert owner["id"] == OLD and owner["state"] == "offloaded"
        assert retired or not [r for r in w.st.list_files(w.db) if r["id"] != OLD]
    else:
        assert owner["id"] != OLD and owner["state"] == "offloaded"
        old = w.st.get(w.db, OLD)
        assert old["state"] == "failed" and old["lib_path"] != w.lib
        assert os.path.exists(old["stub_path"])  # the original is kept
    return owner


CRASH_POINTS = [
    ("ops", "write_manifest", "old"),       # stub written, no row yet
    ("st", "upsert", "old"),                # manifest written, no row
    ("sub", "_swap_link", "new"),           # rows moved, link not yet
    ("sub", "forget_import", "new"),        # linked, bookkeeping not done
]


@pytest.mark.parametrize("mod,fn,expect", CRASH_POINTS)
def test_a_crash_at_each_step_is_finished_or_undone_by_recovery(tmp_path, monkeypatch, mod, fn, expect):
    w = TS.world(tmp_path, monkeypatch)
    from offload import ops
    obj = {"ops": ops, "st": w.st, "sub": w.sub}[mod]
    once(monkeypatch, obj, fn)
    with pytest.raises(Crash):
        w.sub.substitute_release(w.db, w.row, w.deps)
    # a new process: the journal is all that is left
    out = w.sub.recover_swaps(w.db, w.deps)
    assert out["stuck"] == 0
    assert out["back" if expect == "old" else "forward"] == 1
    owner = coherent(w, expect)
    if expect == "new":
        assert w.bg  # the hash build was started again
        w.bg[0]()
        assert w.st.get(w.db, owner["id"])["sha256"]
    # and recovery is idempotent
    assert w.sub.recover_swaps(w.db, w.deps) == {"back": 0, "forward": 0, "stuck": 0, "ids": []}


def test_a_failed_link_puts_the_rows_back(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)

    def bad(*a, **k):
        raise OSError("read-only")
    monkeypatch.setattr(w.sub, "_swap_link", bad)
    r = w.sub.substitute_release(w.db, w.row, w.deps)
    assert not r.ok
    coherent(w, "old")


def test_undo_restores_the_original_and_is_resumable(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    keep_original(w)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    once(monkeypatch, w.sub, "_swap_link")
    with pytest.raises(Crash):
        w.sub.undo_substitute(w.db, nid, w.deps)
    assert w.sub.recover_swaps(w.db, w.deps)["forward"] == 1
    owner = coherent(w, "old", retired=True)
    assert owner["restore_note"] is None
    assert w.st.get(w.db, nid)["state"] == "failed"
    assert [e for e in w.st.events(w.db, OLD) if e["kind"] == "substitute_undone"]
    # nothing to undo twice
    assert not w.sub.undo_substitute(w.db, nid, w.deps).ok


def test_undo_by_command(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    h = RP.hand(tmp_path, monkeypatch, w)
    keep_original(w)
    from offload import wiring
    monkeypatch.setattr(wiring, "undo_deps", lambda cfg, env=None: w.deps)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    h.deps.state = w.st
    env = dict(h.env)
    rc = h.runner.main(["--undo-substitute", nid], env=env, deps=h.deps)
    assert rc == 0
    assert os.path.basename(os.readlink(w.lib)) == os.path.basename(
        w.st.get(w.db, OLD)["stub_path"])


def test_undo_refuses_when_the_original_is_gone(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    os.unlink(w.st.get(w.db, OLD)["stub_path"])
    r = w.sub.undo_substitute(w.db, nid, w.deps)
    assert not r.ok and "gone" in r.reason
    assert TS.new_row(w)["id"] == nid  # nothing moved


def test_the_original_is_held_until_the_substitute_is_proven(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    assert w.sub.original_held(w.db, OLD) is True  # hash build has not run
    w.bg[0]()
    assert w.sub.original_held(w.db, OLD) is False
    # proof restarts the original's grace days
    assert w.st.get(w.db, OLD)["updated_ts"] > 0


def test_failed_hash_verification_keeps_the_original_held(tmp_path, monkeypatch):
    bad = bytearray(TS.DATA)
    bad[30 * TS.MIB:30 * TS.MIB + 200 * TS.KIB] = b"\0" * (200 * TS.KIB)
    w = TS.world(tmp_path, monkeypatch, data=bytes(bad))
    keep_original(w)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    w.bg[0]()
    assert w.sub.original_held(w.db, OLD) is True
    # and the way back is still there
    assert w.sub.undo_substitute(w.db, TS.new_row(w)["id"], w.deps).ok


def test_a_release_that_changes_size_is_not_taken_as_proven(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    nid = TS.new_row(w)["id"]
    w.reader.files[TS.NEW_REMOTE] = TS.DATA + b"x"
    assert w.sub.hash_build(w.db, nid, w.deps) is False
    assert not w.st.get(w.db, nid)["sha256"]


# ---- the pick must be at least as good as the file it replaces

def facts(**kw):
    f = {"duration_s": 7200.0, "audio": ["eng"], "subs": ["eng"], "width": 1920, "height": 1080,
         **kw}
    if "audio_tracks" not in f:  # a 5.1 lossy track per language, unless the test says more
        f["audio_tracks"] = [{"lang": x, "codec": "ac3", "channels": 6, "lossless": False}
                             for x in f["audio"]]
    return f


@pytest.mark.parametrize("new,why", [
    (facts(), None),
    (facts(audio=["eng", "fra"], subs=["eng", "spa"]), None),
    (facts(width=1280, height=720), "resolution"),
    (facts(subs=[]), "subtitle"),
    (facts(subs=["fra"]), "subtitle"),
    (facts(audio=["eng"], subs=["eng"], duration_s=6000.0), "cut"),
    (facts(audio=["fra", "eng"]), "first sound"),
])
def test_same_cut_demands_resolution_audio_and_subtitles_at_least_as_good(
        tmp_path, monkeypatch, new, why):
    w = TS.world(tmp_path, monkeypatch)
    own = facts(audio=["eng"], subs=["eng"])
    got = w.sub.same_cut(own, new, w.deps)
    assert (got is None) if why is None else (why in got)


def test_same_cut_demands_our_english_sound_and_of_a_film_without_it_every_language(tmp_path, monkeypatch):
    # only English matters (the owner, 12-19), for a donor too: a track of ours it lacks gets its best other sound in the rebuilt stretch
    w = TS.world(tmp_path, monkeypatch)
    for donor in (True, False):
        assert w.sub.same_cut(facts(audio=["eng", "fra"]), facts(audio=["eng"]), w.deps, donor=donor) is None
        assert "sound" in w.sub.same_cut(facts(audio=["eng", "fra"]), facts(audio=["fra"]), w.deps, donor=donor)
        assert "sound" in w.sub.same_cut(facts(audio=["fra", "ita"]), facts(audio=["fra"]), w.deps, donor=donor)


def test_the_language_somebody_is_listening_to_is_never_the_dub_that_may_go(tmp_path, monkeypatch):
    # Penn 12-31: "we need it to keep whatever language someone is watching, same for subs"
    w = TS.world(tmp_path, monkeypatch)
    ours, eng = facts(audio=["eng", "fra", "ita"]), facts(audio=["eng"])
    for donor in (True, False):
        assert "no sound track in fra" in w.sub.same_cut(ours, eng, w.deps, donor=donor, keep={"fra"})
        assert w.sub.same_cut(ours, facts(audio=["eng", "fra"]), w.deps, donor=donor, keep={"fra"}) is None
    assert "subtitle" in w.sub.same_cut(facts(subs=["eng", "fra"]), eng, w.deps, donor=True)  # those are always held to
    # ours has the dub first: an English-first release with that dub is taken, one without it is not
    dub = facts(audio=["fra", "eng"])
    assert w.sub.same_cut(dub, facts(audio=["eng", "fra"]), w.deps, donor=True, keep={"fra"}) is None
    assert "no sound track in fra" in w.sub.same_cut(dub, eng, w.deps, donor=True, keep={"fra"})


def test_choose_asks_for_the_language_being_listened_to_first_and_takes_english_when_there_is_none(monkeypatch):
    from tiering.offload import substitute as sub
    asked, found = [], []

    def _choose(db, row, d, apply, avoid=frozenset(), only=None, late=None, keep=()):
        asked.append(set(keep))
        return {"ok": bool(keep) in found, "reason": "none"}
    monkeypatch.setattr(sub, "_choose", _choose)

    def pick(langs, ok, only=None):
        asked.clear()
        found[:] = ok
        d = SimpleNamespace(heard=lambda p: langs() if callable(langs) else langs, plex_idle=None, page_open=False)
        return sub.choose(None, {"id": "x" * 9, "lib_path": "/l", "state": "offloaded"}, d, only=only)["ok"], list(asked)
    assert pick({"fra", "eng"}, [True]) == (True, [{"fra"}])
    assert pick({"fra"}, [False]) == (True, [{"fra"}, set()])
    assert pick({"eng"}, [False]) == (True, [set()])
    assert pick(lambda: 1 / 0, [False]) == (True, [set()])  # Plex does not answer
    assert pick({"fra"}, [False], only="/a.nzb") == (True, [set()])


def test_the_search_for_the_heard_language_does_not_block_the_one_for_english(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch, planned=None)
    w.deps.heard = lambda p: {"fra"}
    score, asked = w.deps.score, []

    def only_the_second_finds(*a, **kw):
        asked.append(1)
        return {"candidate": None, "note": "none", "unsure": False} if len(asked) == 1 else score(*a, **kw)
    w.deps.score = only_the_second_finds
    assert w.sub.choose(w.db, w.row, w.deps)["ok"] and len(asked) == 2


def test_a_pick_with_fewer_subtitles_is_dropped_before_any_change(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch, found=None)  # only the planned alternative exists
    stub = str(tmp_path / "stubs" / f"{OLD}.mkv")
    row = {**w.row, "head_len": 1}
    calls = []

    def probe(data):
        calls.append(1)
        return facts() if len(calls) == 1 else facts(subs=[])  # ours, then the pick's
    w.deps.probe = probe
    r = w.sub.substitute_release(w.db, row, w.deps)
    assert not r.ok
    assert stub and len(calls) == 2
    coherent(w, "old")



@pytest.mark.parametrize("donor, kept, state, ok", [
    (True, True, "offloaded", True), (True, False, "offloaded", False), (False, True, "offloaded", False),
    (True, False, "whole", True), (True, False, "offloading", True), (False, False, "whole", False)])  # not offloaded yet: its offload keeps them
def test_a_donor_with_fewer_subtitles_is_taken_only_when_our_kept_subtitles_cover_the_rebuild(
        tmp_path, monkeypatch, donor, kept, state, ok):
    # a live rebuild puts our own kept subtitle packets back (subkeep), so a donor's subtitles do not matter
    w = TS.world(tmp_path, monkeypatch, found=None)  # only the planned alternative exists
    row = {**w.row, "head_len": 1, "sha256": "ab" * 32, "state": state}
    calls = []

    def probe(data):
        calls.append(1)
        return facts() if len(calls) == 1 else facts(subs=[])  # ours, then the pick's
    w.deps.probe, w.deps.donor = probe, donor
    if kept:
        t = w.sub.subkeep.Tap(0, 0, {5: "S_TEXT/UTF8"}, w.sub.subkeep.path_for(row["stub_path"], row["id"]))
        assert "error" not in t.commit(row["sha256"])
    r = w.sub.choose(w.db, row, w.deps)
    assert r["ok"] is ok
    if not ok:
        assert any("subtitle" in x["why"] for x in r["rejected"])

# ---- Plex: the same item keeps its watched flag and resume point

class FakePlexState:
    """A Plex that keeps the watch state per ratingKey: the original's key has it, a key Plex
    makes for a new item has none until it is applied."""

    def __init__(self, new_key):
        self.new_key, self.applied = new_key, []
        self.states = {"100": {"viewCount": 2, "viewOffset": 123000}}

    def rating_keys(self, paths):
        return {p: self.new_key for p in paths} if self.new_key else {}

    def snapshot(self, rk):
        s = self.states.get(rk)
        return dict(s) if s else None

    def apply(self, rk, state):
        self.applied.append((rk, state))
        self.states[rk] = dict(state)


def swap_with_plex(tmp_path, monkeypatch, new_key):
    w = TS.world(tmp_path, monkeypatch)
    w.st.upsert(w.db, {"id": OLD, "rating_key": "100"})
    w.row = w.st.get(w.db, OLD)
    w.deps.plex = FakePlexState(new_key)
    assert w.sub.substitute_release(w.db, w.row, w.deps).ok
    return w


def test_same_rating_key_keeps_the_state_with_no_write(tmp_path, monkeypatch):
    w = swap_with_plex(tmp_path, monkeypatch, "100")
    assert w.sub.settle_plex(w.db, w.deps) == 1
    assert w.deps.plex.applied == []
    nid = TS.new_row(w)["id"]
    assert TS.new_row(w)["rating_key"] == "100"
    assert [e for e in w.st.events(w.db, nid) if e["kind"] == "substitute_plex_kept"]


def test_a_changed_rating_key_gets_the_watch_state_migrated(tmp_path, monkeypatch):
    w = swap_with_plex(tmp_path, monkeypatch, "777")
    assert w.sub.settle_plex(w.db, w.deps) == 0  # applied; settled only once it reads back
    assert w.deps.plex.applied == [("777", {"viewCount": 2, "viewOffset": 123000})]
    assert w.sub.settle_plex(w.db, w.deps) == 1
    assert TS.new_row(w)["rating_key"] == "777"
    assert w.sub.settle_plex(w.db, w.deps) == 0  # settled once


def test_plex_not_showing_the_item_yet_is_asked_again_later(tmp_path, monkeypatch):
    w = swap_with_plex(tmp_path, monkeypatch, None)
    assert w.sub.settle_plex(w.db, w.deps) == 0
    w.deps.plex.new_key = "100"
    assert w.sub.settle_plex(w.db, w.deps) == 1


# ---- U6: a hash build that gave up is asked again, seldom

def test_a_hash_build_that_gave_up_is_asked_again_later(tmp_path, monkeypatch):
    w = TS.world(tmp_path, monkeypatch)
    h = RP.hand(tmp_path, monkeypatch, w)
    run = h.runner.Runner(h.runner.Config.from_env(h.env), h.deps)
    now = [1000.0]
    run.clock = lambda: now[0]
    for _ in range(h.runner.HASH_RETRY_MAX):
        run.hash_resumed.add("zz")
        run._hash_stopped("zz")
    assert "zz" not in run.hash_resumed
    assert run.hash_retry_at["zz"] == now[0] + h.runner.HASH_GAVE_UP_RETRY
    run._hash_stopped("zz")  # asked again, fails again: still scheduled, never abandoned
    assert run.hash_retry_at["zz"] == now[0] + h.runner.HASH_GAVE_UP_RETRY
