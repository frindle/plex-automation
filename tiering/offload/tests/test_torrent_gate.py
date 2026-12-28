"""The gate for a file whose only exact copy is a torrent: the whole-file check (torrent.find_whole),
the qualify step that uses it, and the refusal in front of the punch (ops)."""
import hashlib
import json
import os
import sys
import urllib.error

import pytest

from tiering.offload import ops
from tiering.offload import qualify as qualify_mod
from tiering.offload import state as st
from tiering.offload import substitute as sub
from tiering.offload import torrent as tt
from tiering.offload.tests.test_ops import ID, MIB, Crash, Env, _punch_supported
from tiering.offload.tests.test_torrent import benc, blob, cfg_for, res

sys.path.insert(0, os.path.dirname(__file__))
from test_qualify import REL, World  # noqa: E402
from test_runner_contract import Rig  # noqa: E402

PL = 4096
NAME = "Movie.2020.1080p.BluRay-GRP"


def torrent_of(parts, pl=PL, extra=None):
    """parts: bytes of each file of a multi-file torrent, in order; the second is ours."""
    data = b"".join(parts)
    pieces = b"".join(hashlib.sha1(data[i:i + pl]).digest() for i in range(0, len(data), pl))
    info = {"name": "T", "piece length": pl, "pieces": pieces, **(extra or {})}
    if len(parts) == 1:
        info["length"] = len(data)
    else:
        info["files"] = [{"length": len(d), "path": [f"f{i}"]} for i, d in enumerate(parts)]
    return benc({"info": info})


def gate(tmp_path, raw, mine, seeders=15, **kw):
    f = tmp_path / "L.mkv"
    f.write_bytes(mine)
    row = {"id": "r1", "size": len(mine), "release_name": NAME}
    args = dict(search=lambda c, q: [res(NAME, len(mine), "l", seeders)], fetch=lambda c, link: raw)
    take = kw.pop("take", lambda: True)
    return tt.find_whole(cfg_for(tmp_path), row, str(f), take, **{**args, **kw})


def test_every_piece_is_checked_and_the_sha256_comes_from_the_read(tmp_path):
    d = blob(100 * PL + 17)
    t = gate(tmp_path, torrent_of([d]), d)
    assert (t["sha256"], t["lead"], t["trail"], t["verified"]) == (hashlib.sha256(d).hexdigest(), 0, 0, 101)
    bad = bytearray(d)
    bad[70 * PL + 5] ^= 1  # past the 64 pieces the sampling check looked at
    assert gate(tmp_path, torrent_of([d]), bytes(bad)) is None


def test_pieces_shared_with_a_neighbour_are_recorded_not_verified(tmp_path):
    a, b, c = blob(PL + 100, 1), blob(30 * PL + 50, 2), blob(PL, 3)
    mine = bytearray(b)
    mine[3] ^= 1  # in the lead piece, which the neighbour shares: not checked
    mine[-3] ^= 1  # in the trail piece
    t = gate(tmp_path, torrent_of([a, b, c]), bytes(mine))
    off = len(a)
    assert t["lead"] == PL - off % PL and t["trail"] == (off + len(b)) % PL
    assert t["verified"] == 29 and t["sha256"] == hashlib.sha256(bytes(mine)).hexdigest()
    mine[len(b) - t["trail"] - 1] ^= 1  # the last byte of the last whole piece
    assert gate(tmp_path, torrent_of([a, b, c]), bytes(mine)) is None


def test_seeders_v2_and_unreadable_files_are_not_usable(tmp_path):
    d = blob(20 * PL)
    raw = torrent_of([d])
    assert gate(tmp_path, raw, d, seeders=14) is None and gate(tmp_path, raw, d, seeders=15)
    assert gate(tmp_path, torrent_of([d], extra={"meta version": 2}), d) is None
    assert gate(tmp_path, torrent_of([d], extra={"file tree": {}}), d) is None
    f = tmp_path / "L.mkv"
    f.write_bytes(d[:-1])  # shorter than the row's size: a read error, not a verdict
    row = {"id": "r1", "size": len(d), "release_name": NAME}
    assert tt.find_whole(cfg_for(tmp_path), row, str(f), lambda: True, search=lambda c, q: [res(NAME, len(d), "l", 20)],
                         fetch=lambda c, link: raw) is None


def test_stop_budget_and_search_failure_give_no_verdict(tmp_path):
    d = blob(20 * PL)
    raw = torrent_of([d])
    with pytest.raises(tt.Stop):
        gate(tmp_path, raw, d, stop=lambda: True)
    with pytest.raises(OSError):
        gate(tmp_path, raw, d, take=lambda: False)

    def down(c, q):
        raise OSError("jackett down")
    with pytest.raises(OSError):
        gate(tmp_path, raw, d, search=down)


# --- qualify

@pytest.fixture
def tw(tmp_path, monkeypatch):
    w = World(tmp_path)
    w.nz.releases.pop("exact")  # no exact NZB
    cfgf = tmp_path / "torrent.json"
    cfgf.write_text(json.dumps({"enabled": True, "offload": True, "torrent_dir": str(tmp_path / "t")}))
    monkeypatch.setenv("TIERING_TORRENT_FILE", str(cfgf))
    raw = torrent_of([w.content])
    monkeypatch.setattr(tt, "search", lambda cfg, q: [res(REL, len(w.content), "l", 15)])
    monkeypatch.setattr(tt, "fetch_torrent", lambda cfg, link: raw)
    w.cfgf = cfgf
    yield w
    w.close()


def test_qualify_torrent_only(tw):
    r = tw.run(row={**tw.row, "size": len(tw.content)})
    twin = r.steps["torrent"]["twin"]
    assert r.ok and r.fields["nzb_path"] is None and r.fields["remote_path"] == f"/torrent/{twin['info_hash']}"
    assert r.fields["sha256"] == twin["sha256"] == hashlib.sha256(tw.content).hexdigest()
    assert r.fields["nzb_path2"] and r.fields["restore_score"] == 1


def test_qualify_unchanged_unless_every_condition_holds(tw, monkeypatch, tmp_path):
    row = {**tw.row, "size": len(tw.content)}
    tw.cfgf.write_text(json.dumps({"enabled": True, "torrent_dir": str(tmp_path / "t")}))  # offload is off
    assert tw.run(row=row).reasons == ["no_exact_nzb"]
    tw.cfgf.write_text(json.dumps({"enabled": True, "offload": True, "torrent_dir": str(tmp_path / "t")}))
    monkeypatch.setattr(tt, "search", lambda cfg, q: [res(REL, len(tw.content), "l", 14)])
    assert tw.run(row=row).reasons == ["no_exact_nzb"]  # 14 seeders
    monkeypatch.setattr(tt, "search", lambda cfg, q: [res(REL, len(tw.content), "l", 15)])
    tw.nz.releases.pop("alt")
    assert tw.run(row=row).reasons == ["no_exact_nzb"]  # no other Usenet release


def test_a_row_a_test_request_names_qualifies_with_the_setting_off_and_no_other_row_does(tw, monkeypatch, tmp_path):
    row = {**tw.row, "size": len(tw.content)}
    tw.cfgf.write_text(json.dumps({"enabled": True, "torrent_dir": str(tmp_path / "t")}))  # offload is off
    monkeypatch.setattr(tt, "OFFLOAD_IDS", {"other"})
    assert tw.run(row=row).reasons == ["no_exact_nzb"]
    monkeypatch.setattr(tt, "OFFLOAD_IDS", {row.get("id")})
    assert tw.run(row=row).ok


def test_qualify_unsure_when_the_search_or_the_read_budget_fails(tw, monkeypatch):
    row = {**tw.row, "size": len(tw.content)}

    class Empty:
        def take(self):
            return False
    assert tw.run(row=row, reads=Empty()).reasons == ["torrent_unsure"]

    def down(cfg, q):
        raise OSError("down")
    monkeypatch.setattr(tt, "search", down)
    assert tw.run(row=row).reasons == ["torrent_unsure"]


# --- the refusal in front of the punch

@pytest.fixture
def env(tmp_path):
    if not _punch_supported():
        pytest.skip("no PUNCH_HOLE")
    e = Env(tmp_path)
    e.row["nzb_path"] = None
    st.upsert(e.db, e.row)
    yield e
    e.db.close()


def twin(env, **kw):
    tt.set_twin(env.db, ID, {"info_hash": "ab" * 20, "sha256": env.sha, "lead": 0, "trail": 0, **kw})


def blocks(env):
    return os.stat(env.stub).st_blocks * 512


def test_no_nzb_and_no_twin_or_another_file_is_refused(env):
    assert "twin" in env.offload().reason
    twin(env, sha256="0" * 64)
    assert not env.offload().ok and not os.path.exists(env.stub)


def test_twin_that_does_not_cover_the_cut_is_refused(env):
    twin(env, lead=30 * MIB)
    r = env.offload()
    assert not r.ok and "no torrent piece" in r.reason and not os.path.exists(env.stub)


def test_the_punch_itself_refuses_on_a_resume(env):
    twin(env)
    with pytest.raises(Crash):
        env.offload(after_step=env.hook(crash_at=5))
    full = blocks(env)
    twin(env, trail=40 * MIB)  # the verified span shrank since step 1
    r = env.offload()
    assert not r.ok and blocks(env) == full and st.get(env.db, ID)["state"] == "offloading"
    twin(env)
    assert env.offload().ok and blocks(env) < full


def test_a_verified_twin_offloads(env):
    twin(env)
    assert env.offload().ok and ops.punch_range(st.get(env.db, ID))[0] > 0


# --- the fixes of the review round

def test_a_failed_download_is_a_question_not_asked_and_reads_are_counted_per_read(tmp_path):
    d = blob(20 * PL)

    def down(c, link):
        raise OSError("indexer timeout")
    with pytest.raises(OSError):
        gate(tmp_path, torrent_of([d]), d, fetch=down)  # not "no torrent"

    def one_of(how):
        def fetch(c, link):
            return torrent_of([d]) if link == "good" else how(link)
        cands = [res(NAME, len(d), k, s) for k, s in (("bad", 90), ("good", 20))]
        return {"fetch": fetch, "search": lambda c, q: cands}
    assert gate(tmp_path, None, d, **one_of(lambda k: down(0, k)))["seeders"] == 20  # the others are still asked

    def http(code):
        def get(url, timeout):
            raise urllib.error.HTTPError(url, code, "no", None, None)
        return lambda c, link: tt.fetch_torrent(c, link, get=get)
    for code in (302, 403, 404):  # a magnet link or a tracker that says no does not hold the movie for good
        assert gate(tmp_path, None, d, fetch=http(code)) is None
    for code in (408, 429, 503):
        with pytest.raises(OSError):
            gate(tmp_path, None, d, fetch=http(code))
    with pytest.raises(tt.Refused):
        tt.fetch_torrent(None, "magnet:?xt=urn:btih:00")
    # three torrents whose last piece is wrong: two reads, then the question ends without an answer
    bad = {f"l{i}": torrent_of([d[:-1] + bytes([i])]) for i in range(3)}
    takes = []
    row = {"id": "r1", "size": len(d), "release_name": NAME}
    f = tmp_path / "L.mkv"
    f.write_bytes(d)
    got = tt.find_whole(cfg_for(tmp_path), row, str(f), lambda: takes.append(1) or True,
                        search=lambda c, q: [res(NAME, len(d), k, 20) for k in bad], fetch=lambda c, k: bad[k])
    assert got is None and len(takes) == tt.MAX_WHOLE_READS
    # a candidate of another size is not read and takes no slot
    takes.clear()
    assert gate(tmp_path, torrent_of([d + b"x"]), d, take=lambda: takes.append(1) or True) is None and not takes


def test_a_short_torrent_a_longer_file_and_the_idle_class(tmp_path, monkeypatch):
    d = blob(3 * PL)  # fewer verified pieces than cfg.min_verified
    assert gate(tmp_path, torrent_of([d]), d) is None
    d = blob(20 * PL)
    f = tmp_path / "L.mkv"
    f.write_bytes(d + b"x")  # the file is longer than the row's size and the torrent's
    row = {"id": "r1", "size": len(d), "release_name": NAME}
    ask = dict(search=lambda c, q: [res(NAME, len(d), "l", 20)], fetch=lambda c, link: torrent_of([d]))
    assert tt.find_whole(cfg_for(tmp_path), row, str(f), lambda: True, **ask) is None
    f.write_bytes(d)
    seen, real = [], tt.subprocess.Popen
    monkeypatch.setattr(tt.shutil, "which", lambda n: "/usr/bin/ionice")
    monkeypatch.setattr(tt.subprocess, "Popen", lambda cmd, **k: seen.append(cmd) or real(cmd[3:], **k))
    assert tt.find_whole(cfg_for(tmp_path), row, str(f), lambda: True, **ask)
    assert seen[0][:3] == ["ionice", "-c", "3"]


def test_the_torrent_way_is_only_for_no_exact_nzb(tw, monkeypatch):
    tw.nz.releases["exact"] = {"title": REL, "nzb": tw.nzb}
    tw.dav.files[f"/movies/{REL}/{REL}.mkv"] = os.urandom(len(tw.content))  # a Usenet copy that is not ours
    monkeypatch.setattr(tt, "find_whole", lambda *a, **k: pytest.fail("the torrent was asked"))
    r = tw.run(row={**tw.row, "size": len(tw.content)})
    assert r.reasons == ["hash_mismatch"]


def test_stopped_and_the_restore_search_that_cannot_answer(tw, monkeypatch):
    row = {**tw.row, "size": len(tw.content)}
    assert tw.run(row=row, stop=lambda: True).reasons == ["stopped"]
    for sc in ({"partial": True, "unsure": False, "count": 0}, {"partial": False, "unsure": True, "count": 0}):
        monkeypatch.setattr(qualify_mod, "score_with_packs", lambda *a, sc=sc, **k: {"note": "", **sc})
        assert tw.run(row=row).reasons == ["torrent_unsure"]


def test_a_refuted_guess_is_cleaned_up_when_the_torrent_answers(tw):
    from test_loose_candidates import OBF, rel_size
    tw.nz.releases["obf"] = {"title": OBF, "nzb": tw.nzb, "size": rel_size(tw, 1.04)}
    tw.dav.files[f"/movies/{REL}/{REL}.mkv"] = tw.content + b"x"  # imported, then another size than ours
    r = tw.run(row={**tw.row, "size": len(tw.content)})
    assert r.ok and tw.am.deleted


def test_a_failed_download_in_qualify_is_asked_again(tw, monkeypatch):
    def down(cfg, link):
        raise OSError("indexer timeout")
    monkeypatch.setattr(tt, "fetch_torrent", down)
    assert tw.run(row={**tw.row, "size": len(tw.content)}).reasons == ["torrent_unsure"]


# --- the whole way: qualify, the runner, ops

def test_twin_goes_the_whole_way_and_the_second_source_is_proven(tmp_path, monkeypatch):
    if not _punch_supported():
        pytest.skip("no PUNCH_HOLE")
    for d in ("e", "w", "r"):
        (tmp_path / d).mkdir()
    e = Env(tmp_path / "e")
    w = World(tmp_path / "w", content=e.data)
    w.nz.releases.pop("exact")
    cfgf = tmp_path / "torrent.json"
    cfgf.write_text(json.dumps({"enabled": True, "offload": True, "torrent_dir": str(tmp_path / "t")}))
    monkeypatch.setenv("TIERING_TORRENT_FILE", str(cfgf))
    raw = torrent_of([e.data], pl=MIB)
    monkeypatch.setattr(tt, "search", lambda cfg, q: [res(REL, len(e.data), "l", 15)])
    monkeypatch.setattr(tt, "fetch_torrent", lambda cfg, link: raw)
    rig = Rig(tmp_path / "r", monkeypatch)
    try:
        st.upsert(rig.db, {**e.row, "state": "whole", "nzb_path": None, "remote_path": None, "sha256": None,
                           "size": len(e.data), "release_name": REL, "title": "Movie", "year": 2020,
                           "play_ms": 2 * 3600 * 1000})
        rig.runner.disk[ID] = e.lib
        rig.runner.complete, rig.deps.weekly = True, None
        proofs, done = [], []
        rig.deps.qualify = lambda r: w.run(row={**w.row, **r})

        def prove(db, row, path, donor):
            proofs.append((row["remote_path"], path))
            assert donor  # the rules of a live rebuild, not those for replacing our file
            if isinstance(verdict[0], Exception):
                raise verdict[0]
            return verdict[0]
        rig.deps.prove_backup = prove
        replaced = []
        rig.runner._replace_on = lambda: True
        rig.runner._spawn = lambda fn: fn()
        rig.runner._replace_one = lambda id, why: replaced.append(why)
        rig.deps.demote = lambda db, row, apply, **k: done.append(ops.offload(db, row, **e.kw(after_step=e.hook()))) or done[-1]
        verdict = [None]
        for v in (OSError("a provider is silent"), {"ok": False, "why": "a stretch cannot be read (OSError)", "durable": False}):
            verdict[0] = v  # no answer: no offload tonight, and nothing is held against the row
            rig.runner._demote_one(rig.db, ID, rig.clock())
            assert not done and not replaced and ID not in rig.runner.nzb_miss and sub.bad_releases(rig.db, ID) == []
            rig.runner._tonight(rig.clock())["tried"].remove(ID)
        verdict[0] = {"ok": False, "why": "other sound", "durable": False}
        rig.runner._demote_one(rig.db, ID, rig.clock())
        assert len(proofs) == 3 and not done and tt.twin_of(rig.db, ID) is None  # an unproven second source: no offload
        assert st.get(rig.db, ID)["nzb_path"] is None and st.get(rig.db, ID)["remote_path"] is None
        assert rig.runner.nzb_miss[ID] and replaced == []  # as if there were no torrent; a whole movie waits
        bad = sub.bad_releases(rig.db, ID)
        assert bad == [proofs[-1][1]]
        again = {**st.get(rig.db, ID), "lib_path": e.lib}
        assert rig.deps.qualify(again).ok
        assert rig.deps.qualify({**again, "bad_sources": bad}).reasons == ["no_exact_nzb"]  # not picked again
        st.kv_set(rig.db, f"{sub.BAD_KEY}:{ID}", [])
        rig.runner.nzb_miss.clear()
        rig.runner._tonight(rig.clock())["tried"].remove(ID)
        verdict[0] = {"ok": True}
        rig.runner._demote_one(rig.db, ID, rig.clock())
        row = st.get(rig.db, ID)
        assert proofs[-1][0] == row["remote_path"] and proofs[-1][1] == row["nzb_path2"]
        assert tt.twin_of(rig.db, ID)["sha256"] == e.sha
        assert done and done[0].ok and ops.punch_range(st.get(rig.db, ID))[0] > 0
    finally:
        rig.close()
        w.close()
        e.db.close()


def test_a_twin_one_byte_short_of_the_cut_is_refused_before_anything_is_removed(env):
    twin(env)
    with pytest.raises(Crash):
        env.offload(after_step=env.hook(crash_at=5))
    full = blocks(env)
    lo, hi = ops.punch_range(st.get(env.db, ID))
    for kw in ({"lead": lo + 1}, {"trail": len(env.data) - hi + 1}):
        twin(env, **kw)
        r = env.offload()
        assert not r.ok and "no torrent piece" in r.reason and blocks(env) == full
    twin(env, lead=lo, trail=len(env.data) - hi)
    assert env.offload().ok and blocks(env) < full
