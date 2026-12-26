"""PAR2 repair of lost articles in a promote: capacity before any download, the needed recovery
volumes only, every rebuilt slice and chunk verified, the retry cap, the strike. Synthetic data."""
import hashlib
import os
import random
import struct
from types import SimpleNamespace

import blake3
import pytest

from fakes_intake import FakeNntp
from test_ops import ID, MIB, Env, FakeReader, assert_whole
from test_qualify_par2 import build_par2, packet
from test_usenet_read import nzb_of, rar_set, rar_volume
from tiering.offload import ops, par2, par2rec, repair
from tiering.offload import qualify as q
from tiering.offload import state as st
from tiering.offload import usenet_read as ur
from tiering.offload.repair import RepairFailed

S = 4096
C = 8 * S  # chunk size of the unit tests
RNG = random.Random(7)


def main_of(index):
    """The index's first packet: the Main packet a vol file carries too."""
    return index[:struct.unpack("<Q", index[8:16])[0]]


def vol_of(index, slices, exps, flip=None):
    """A recovery volume: the Main packet and one RecvSlic packet per exponent (``flip``: an exponent
    whose block has a bit flipped, the packet's own MD5 made right again)."""
    sid = par2.set_id(index)
    out = main_of(index)
    for e, d in zip(exps, par2rec.encode(slices, exps)):
        if e == flip:
            d = bytes([d[0] ^ 1]) + d[1:]
        out += packet(par2.T_RECV, struct.pack("<I", e) + d, sid)
    return out


def slices_of(files, size=S):
    """Input slices in the Main packet's order (not the names')."""
    idx = par2.parse(build_par2(files, size))[1]
    by = {n.encode(): d for n, d in files}
    return [by[d.name][i:i + size].ljust(size, b"\0") for d in idx for i in range(0, len(by[d.name]), size)]


class FakeUsenet:
    """A UsenetFile stand-in: the index, the volumes by message-id, and a count of what was fetched."""

    def __init__(self, index, parts, rar=None, plain=True):
        self.index, self.parts, self.rar, self.plain = index, parts, rar, plain
        self.fetched = []

    def par2_index(self):
        return self.index

    def plain_parts(self):
        if not self.plain:
            raise ur.CannotTell("not posted as itself")
        return 1

    def rar_volumes(self):
        if self.rar is None:
            raise ur.CannotTell("no rar")
        return self.rar

    def fetch_parts(self, ids):
        self.fetched.append(list(ids))
        try:
            return b"".join(self.parts[i] for i in ids)
        except KeyError:
            raise ur.ArticleMissing("gone") from None


class Plain:
    """A plain media file with a PAR2 set: 100 slices, the last one short, volumes of 2 and 3 blocks."""

    def __init__(self, tmp_path, vols=((0, 1), (2, 3, 4)), flip=None, size=100 * S - 1000):
        self.data = RNG.randbytes(size)
        self.index = build_par2([("m.mkv", self.data)], S)
        self.slices = slices_of([("m.mkv", self.data)])
        self.parts, files = {}, [("m.mkv yEnc (1/1)", ["a@t"], size), ('m.par2 yEnc (1/1)', ["i@t"], 100)]
        for k, exps in enumerate(vols):
            self.parts[f"v{k}@t"] = vol_of(self.index, self.slices, list(exps), flip)
            files.append((f'[{k}] - m.vol{exps[0]:03d}+{len(exps):02d}.par2 yEnc (1/1)', [f"v{k}@t"], 100))
        self.raw = nzb_of(*files)
        self.usenet = FakeUsenet(self.index, self.parts)
        self.stub = str(tmp_path / "stub")

    def digests(self, n=None):
        return [blake3.blake3(self.data[o:o + C]).digest() for o in range(0, len(self.data), C)]

    def go(self, lost, usenet=None):
        """Rebuild after zeroing the byte ranges ``lost`` in the chunks they fall in."""
        bad = {}
        for lo, hi in lost:
            for o in range(lo // C * C, hi, C):
                b = bad.get(o) or bytearray(self.data[o:o + C])
                a, z = max(lo, o), min(hi, o + C)
                b[a - o:z - o] = bytes(z - a)
                bad[o] = b
        with open(self.stub, "wb") as f:
            f.write(self.data)  # the stub's bad chunks are overlaid: what they hold does not matter
        return repair.rebuild(usenet or self.usenet, self.raw, self.stub, len(self.data),
                              {o: bytes(b) for o, b in bad.items()}, self.digests(), 0, C, len(self.data)), bad


def chunk(p, o):
    return p.data[o:o + C]


def test_plan_reads_the_block_counts_from_the_volume_names():
    raw = nzb_of(("m.mkv yEnc", ["a@t"], 9), ('m.vol003+05.par2 yEnc (1/1)', ["x@t"], 9),
                 ('m.vol000+02.par2 yEnc (1/1)', ["y@t"], 9), ('m.par2 yEnc (1/1)', ["i@t"], 9),
                 ("garbled yEnc", ["g@t"], 9))
    assert repair.plan_vols(raw) == [(2, ["y@t"]), (5, ["x@t"])]
    assert repair.plan_vols(nzb_of(("m.mkv", ["a@t"], 9))) == []


def test_one_lost_article_in_a_plain_file_is_rebuilt_from_the_smallest_volume(tmp_path):
    p = Plain(tmp_path)
    (out, stats), _ = p.go([(3 * S + 100, 3 * S + 600)])
    assert out == {0: chunk(p, 0)}
    assert stats["lost"] == 1 and stats["capacity"] == 5
    assert p.usenet.fetched == [["v0@t"]]  # the 2-block volume only


def test_several_slices_in_two_chunks_use_both_volumes(tmp_path):
    p = Plain(tmp_path)
    (out, stats), _ = p.go([(3 * S, 4 * S), (9 * S + 5, 10 * S + 5)])  # slices 3, 9 and 10
    assert out == {0: chunk(p, 0), C: chunk(p, C)}
    assert stats["lost"] == 3 and p.usenet.fetched == [["v0@t"], ["v1@t"]]


def test_the_last_short_slice_is_rebuilt_to_its_real_length(tmp_path):
    p = Plain(tmp_path)
    n = len(p.data)
    (out, _), _ = p.go([(n - 300, n)])
    o = n // C * C
    assert out[o] == chunk(p, o) and len(out[o]) == n - o


def test_lost_count_equal_to_the_capacity_is_repaired(tmp_path):
    p = Plain(tmp_path)
    (out, stats), _ = p.go([(0, 5 * S)])
    assert out == {0: chunk(p, 0)} and stats["lost"] == 5


def test_more_lost_than_recoverable_is_refused_before_any_download(tmp_path):
    p = Plain(tmp_path)
    with pytest.raises(RepairFailed) as e:
        p.go([(0, 6 * S)])
    assert e.value.reason == "too_many_lost" and e.value.final
    assert e.value.detail == {"lost": 6, "capacity": 5}
    assert p.usenet.fetched == []


def test_a_present_slice_inside_a_bad_chunk_is_not_counted_lost(tmp_path):
    p = Plain(tmp_path)
    (_, stats), bad = p.go([(2 * S, 3 * S)])
    assert stats["lost"] == 1 and len(bad[0]) == C  # 7 of the chunk's 8 slices matched and were fed


def test_a_chunk_with_no_bytes_at_all_loses_all_its_slices(tmp_path):
    p = Plain(tmp_path, vols=((0, 1, 2, 3), (4, 5, 6, 7)))
    with open(p.stub, "wb") as f:
        f.write(p.data)
    (out, stats) = repair.rebuild(p.usenet, p.raw, p.stub, len(p.data), {0: None}, p.digests(), 0, C, len(p.data))
    assert out == {0: chunk(p, 0)} and stats["lost"] == 8


def test_a_missing_or_damaged_volume_gives_way_to_the_next(tmp_path):
    p = Plain(tmp_path)
    del p.parts["v0@t"]  # gone
    (out, _), _ = p.go([(0, 3 * S)])
    assert out == {0: chunk(p, 0)} and p.usenet.fetched == [["v0@t"], ["v1@t"]]
    p = Plain(tmp_path)
    bad = bytearray(p.parts["v0@t"])
    bad[-20] ^= 1  # a packet's own MD5 no longer holds
    p.parts["v0@t"] = bytes(bad)
    (out, _), _ = p.go([(0, S)])
    assert out == {0: chunk(p, 0)}


def test_all_volumes_gone_is_no_recovery_and_final(tmp_path):
    p = Plain(tmp_path)
    p.parts.clear()
    with pytest.raises(RepairFailed) as e:
        p.go([(0, S)])
    assert e.value.reason == "no_recovery" and e.value.final


def test_volumes_that_leave_too_few_blocks_are_no_recovery(tmp_path):
    p = Plain(tmp_path)
    del p.parts["v1@t"]  # 2 blocks left for 3 lost slices
    with pytest.raises(RepairFailed) as e:
        p.go([(0, 3 * S)])
    assert e.value.reason == "no_recovery"


def test_a_usenet_error_is_not_final(tmp_path):
    p = Plain(tmp_path)

    def boom(ids):
        raise ur.NoConnection("provider down")
    p.usenet.fetch_parts = boom
    with pytest.raises(RepairFailed) as e:
        p.go([(0, S)])
    assert e.value.reason == "usenet" and not e.value.final


def test_another_set_is_a_set_mismatch(tmp_path):
    p = Plain(tmp_path)
    other = Plain(tmp_path)
    p.usenet.index = other.index  # an index of other bytes, other length class
    with pytest.raises(RepairFailed) as e:
        p.go([(0, S)])
    assert e.value.reason == "set_mismatch" and p.usenet.fetched == []


def test_a_media_file_whose_head_differs_from_the_index_is_a_set_mismatch(tmp_path):
    p = Plain(tmp_path)
    p.data = bytes([p.data[0] ^ 1]) + p.data[1:]
    with pytest.raises(RepairFailed) as e:
        p.go([(3 * S, 4 * S)])
    assert e.value.reason == "set_mismatch"


def test_a_vol_file_of_another_set_is_skipped(tmp_path):
    p = Plain(tmp_path)
    other = Plain(tmp_path)
    p.parts["v0@t"] = other.parts["v0@t"]  # a valid file, of another set id
    (out, _), _ = p.go([(0, S)])
    assert out == {0: chunk(p, 0)} and p.usenet.fetched == [["v0@t"], ["v1@t"]]


def test_a_rebuilt_slice_that_fails_its_md5_is_never_returned(tmp_path):
    p = Plain(tmp_path, flip=0)  # exponent 0 is damaged in a way the packet MD5 does not show
    with pytest.raises(RepairFailed) as e:
        p.go([(0, S)])
    assert e.value.reason == "slice_md5" and e.value.final


def test_a_repair_over_a_tenth_of_the_file_is_refused(tmp_path):
    p = Plain(tmp_path, vols=((0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11),))
    with pytest.raises(RepairFailed) as e:
        p.go([(0, 11 * S)])
    assert e.value.reason == "too_big" and p.usenet.fetched == []


# ---- a stored RAR set: the volumes are the PAR2's files; head and tail are not in the media ----

class Rar:
    def __init__(self, tmp_path):
        self.data = RNG.randbytes(60 * S + 123)
        cuts = [0, 30 * S + 77, len(self.data)]
        self.vols, self.rar = [], []
        for k in range(2):
            head, tail = RNG.randbytes(300 + k), RNG.randbytes(150 + k)
            body = self.data[cuts[k]:cuts[k + 1]]
            self.vols.append(head + body + tail)
            self.rar.append((cuts[k], len(body), head, tail))
        files = [(f"m.part{k + 1}.rar", v) for k, v in enumerate(self.vols)]
        self.index = build_par2(files, S)
        self.slices = slices_of(files)
        self.parts = {"v0@t": vol_of(self.index, self.slices, [0, 1, 2])}
        self.raw = nzb_of(("m.part1.rar yEnc", ["r1@t"], 9), ('m.vol000+03.par2 yEnc (1/1)', ["v0@t"], 9))
        self.usenet = FakeUsenet(self.index, self.parts, rar=self.rar, plain=False)
        self.stub = str(tmp_path / "stub")

    def go(self, lost):
        d = self.data
        digests = [blake3.blake3(d[o:o + C]).digest() for o in range(0, len(d), C)]
        bad = {}
        for lo, hi in lost:
            for o in range(lo // C * C, hi, C):
                b = bad.get(o) or bytearray(d[o:o + C])
                b[max(lo, o) - o:min(hi, o + C) - o] = bytes(min(hi, o + C) - max(lo, o))
                bad[o] = b
        open(self.stub, "wb").write(d)
        return repair.rebuild(self.usenet, self.raw, self.stub, len(d), {o: bytes(b) for o, b in bad.items()},
                              digests, 0, C, len(d))


def test_a_lost_article_in_a_stored_rar_set_is_rebuilt_with_head_and_tail(tmp_path):
    r = Rar(tmp_path)
    # in volume 1 (its slices are shifted by the 300-byte head), and in volume 2 near the tail
    out, stats = r.go([(5 * S + 10, 5 * S + 900), (len(r.data) - 400, len(r.data) - 100)])
    for o, b in out.items():
        assert b == r.data[o:o + C]
    assert stats["lost"] >= 2 and r.usenet.fetched == [["v0@t"]]


def test_a_rar_volumes_lost_first_article_and_anothers_lost_last_one_are_rebuilt(tmp_path):
    data, srv = RNG.randbytes(60 * S), FakeNntp([])
    vols = [rar_volume(j + 1, 5, len(data), data[j * 12 * S:(j + 1) * 12 * S]) for j in range(5)]
    files = [(f"x.part{j + 1:02d}.rar", v) for j, v in enumerate(vols)]
    index, exps = build_par2(files, S), list(range(5))
    u = ur.UsenetFile(rar_set(srv, data, [12 * S] * 5, parts=12), srv.cfg(), len(data))
    # both hold bytes that are not in the media: volume 3's header, volume 4's end
    del srv.bodies["v3p0@t"], srv.bodies["v4p11@t"]
    stub = tmp_path / "stub"
    stub.write_bytes(data)
    try:
        bad = {o: u.read(o, C, lenient=True) for o in (24 * S, 40 * S)}
        assert all(b != data[o:o + C] for o, b in bad.items())
        out, stats = repair.rebuild(
            FakeUsenet(index, {"r@t": vol_of(index, slices_of(files), exps)}, rar=u.rar_volumes(), plain=False),
            nzb_of(("m.vol000+05.par2 yEnc (1/1)", ["r@t"], 9)), str(stub), len(data), bad,
            [blake3.blake3(data[o:o + C]).digest() for o in range(0, len(data), C)], 0, C, len(data))
        assert out == {o: data[o:o + C] for o in bad} and 2 <= stats["lost"] <= 5
    finally:
        u.close()
        srv.close()


def test_two_rar_volumes_that_cannot_be_told_apart_are_a_set_mismatch(tmp_path):
    r = Rar(tmp_path)
    r.usenet.rar = [(0, 10, b"x" * 5, b"y" * 5), (10, 10, b"x" * 5, b"y" * 5)]
    with pytest.raises(RepairFailed) as e:
        r.go([(0, 100)])
    assert e.value.reason == "set_mismatch"


# ---- the retry cap and the hook ----

@pytest.fixture
def db(tmp_path):
    d = st.open_db(tmp_path / "state.db")
    yield d
    d.close()


def hook(db, p, clock, usenet=None):
    return repair.Hook(db, "id1", "/n/m.nzb", lambda path: p.raw, lambda: usenet or p.usenet, clock)


def test_allowed_follows_the_last_outcome():
    now = 1000.0
    assert repair.allowed(None, "k", now)
    assert repair.allowed({"key": "old", "final": True}, "k", now)  # another upload
    assert not repair.allowed({"key": "k", "final": True}, "k", now)
    assert repair.allowed({"key": "k", "final": False, "n": 2, "first": now}, "k", now)
    assert not repair.allowed({"key": "k", "final": False, "n": 3, "first": now}, "k", now + 60)
    assert repair.allowed({"key": "k", "final": False, "n": 3, "first": now}, "k", now + repair.TRY_SPAN_S)


def test_an_unrepairable_upload_is_not_tried_again(tmp_path, db):
    p = Plain(tmp_path)
    h = hook(db, p, lambda: 1000.0)
    for k in range(5):
        assert h.park(k * C, None)
    assert not h.park(5 * C, None) and h.bad == {}  # a sixth bad chunk: past the 5 blocks
    assert load(db)["outcome"] == "too_many_lost" and load(db)["final"]
    h2 = hook(db, p, lambda: 2000.0)  # the next promote
    assert not h2.park(0, None) and h2.bad == {} and p.usenet.fetched == []
    kinds = [e["kind"] for e in st.events(db, "id1")]
    assert kinds.count("parity_repair_failed") == 1  # said once, not every night


def load(db):
    return repair.load_state(db, "id1")


def test_usenet_errors_give_three_tries_a_day(tmp_path, db):
    p = Plain(tmp_path)
    t = [1000.0]

    def down(ids):
        raise ur.NoConnection("down")
    p.usenet.fetch_parts = down
    for n in range(3):
        h = hook(db, p, lambda: t[0])
        assert h.park(0, p.data[:3 * S] + bytes(S) + p.data[4 * S:C])
        with open(p.stub, "wb") as f:
            f.write(p.data)
        with pytest.raises(RepairFailed) as e:
            h.run(p.stub, len(p.data), C, 0, len(p.data), p.digests())
        assert not e.value.final and load(db)["n"] == n + 1
    assert not hook(db, p, lambda: t[0] + 60).park(0, None)  # the fourth waits
    t[0] += repair.TRY_SPAN_S + 1
    assert hook(db, p, lambda: t[0]).park(0, None)  # a day later it may try again


def test_an_upload_without_recovery_volumes_is_not_parked(tmp_path, db):
    p = Plain(tmp_path, vols=())
    h = hook(db, p, lambda: 1000.0)
    assert not h.park(0, None)
    assert load(db)["outcome"] == "no_recovery"


def test_a_repair_leaves_the_upload_to_be_struck_once(tmp_path, db):
    p = Plain(tmp_path)
    (out, _), bad = p.go([(3 * S, 4 * S)])
    h = hook(db, p, lambda: 1000.0)
    assert h.park(0, bytes(bad[0]))
    fixed = h.run(p.stub, len(p.data), C, 0, len(p.data), p.digests())
    assert fixed == out
    assert repair.pending_strike(db, "id1") == q.content_key(p.raw)
    assert "parity_repaired" in [e["kind"] for e in st.events(db, "id1")]
    repair.mark_struck(db, "id1")
    assert repair.pending_strike(db, "id1") is None
    assert not hook(db, p, lambda: 5000.0).park(0, None)  # repaired is final for this upload


def test_the_runner_strikes_the_key_and_forgets_the_nzb(tmp_path, db):
    from tiering.offload import runner
    st.upsert(db, {"id": "id1", "lib_path": "/l/x.mkv", "remote_path": "/r/x", "nzb_path": "/n/m.nzb",
                   "kind": "movie", "state": "whole"})
    st.kv_set(db, repair.KEY + "id1", {"key": "K1", "outcome": "repaired", "final": True, "struck": False})
    struck = []
    me = SimpleNamespace(deps=SimpleNamespace(strike=lambda keys: struck.append(list(keys)) or len(keys)),
                         state=st)
    runner.Runner._strike_repaired(me, db, "id1")
    assert struck == [["K1"]] and st.get(db, "id1")["nzb_path"] is None
    assert repair.pending_strike(db, "id1") is None
    runner.Runner._strike_repaired(me, db, "id1")  # nothing pending: nothing struck again
    assert struck == [["K1"]]


def test_strike_uploads_marks_each_content_key_once():
    seen = []
    ix = SimpleNamespace(strike=lambda rel, **kw: seen.append(rel.guid))
    assert q.strike_uploads(ix, ["K1", "K1", "", "K2"]) == 2
    assert seen == ["K1", "K2"]


# ---- inside a promote (test_ops's stub, fill and swap) ----

class LossyReader(FakeReader):
    """The copy answers zeros where articles are gone, on the WebDAV read and on the direct one."""

    def __init__(self, data, lost):
        super().__init__(data)
        self.lost = lost

    def _zeroed(self, off, n):
        b = bytearray(self.data[off:off + n])
        for lo, hi in self.lost:
            a, z = max(lo, off), min(hi, off + n)
            if a < z:
                b[a - off:z - off] = bytes(z - a)
        return bytes(b)

    def read_range(self, path, off, n):
        self.calls.append((off, n))
        return self._zeroed(off, n)

    def read_articles(self, path, off, n):
        return self._zeroed(off, n)


class Promoted:
    """test_ops's 50 MiB file offloaded, its PAR2 set (256 KiB slices) and the hook that repairs it."""

    SL = 256 * 1024

    def __init__(self, tmp_path, vols=((0, 1), (2, 3))):
        self.env = Env(tmp_path)
        self.env.offload()
        d = self.env.data
        files = [("Movie.mkv", d)]
        self.index = build_par2(files, self.SL)
        sl = slices_of(files, self.SL)
        parts, nz = {}, [("Movie.mkv yEnc", ["a@t"], 9), ("Movie.par2 yEnc", ["i@t"], 9)]
        for k, exps in enumerate(vols):
            parts[f"v{k}@t"] = vol_of(self.index, sl, list(exps))
            nz.append((f"Movie.vol{exps[0]:03d}+{len(exps):02d}.par2 yEnc", [f"v{k}@t"], 9))
        self.raw = nzb_of(*nz)
        self.usenet = FakeUsenet(self.index, parts)
        self.hook = repair.Hook(self.env.db, ID, "/n/Movie.nzb", lambda p: self.raw, lambda: self.usenet)

    def promote(self, lost):
        return self.env.promote(LossyReader(self.env.data, lost), repair=self.hook)


def test_a_promote_rebuilds_a_lost_article_and_swaps_a_whole_file(tmp_path):
    p = Promoted(tmp_path)
    lo = 12 * MIB + 1000
    r = p.promote([(lo, lo + 300_000)])  # two or three slices
    assert r.ok, r.reason
    assert_whole(p.env)
    ev = [e["kind"] for e in st.events(p.env.db, ID)]
    assert "parity_repaired" in ev and "parity_repair_failed" not in ev
    assert repair.pending_strike(p.env.db, ID) == q.content_key(p.raw)
    assert p.usenet.fetched == [["v0@t"], ["v1@t"]] or p.usenet.fetched == [["v0@t"]]


def test_a_promote_with_more_lost_than_recoverable_fails_without_a_download_or_swap(tmp_path):
    p = Promoted(tmp_path, vols=((0, 1),))
    lo = 12 * MIB
    link = os.readlink(p.env.lib)
    r = p.promote([(lo, lo + 5 * p.SL)])
    assert not r.ok and r.state == "failed" and r.reason == ops.REASON_CHUNK_MISMATCH
    assert p.usenet.fetched == []
    assert os.readlink(p.env.lib) == link and os.path.exists(p.env.stub)
    assert repair.load_state(p.env.db, ID)["outcome"] == "too_many_lost"
    ev = [e for e in st.events(p.env.db, ID) if e["kind"] == "failed"]
    assert "PAR2 repair" in ev[-1]["detail"]["reason"]
    # the next promote does not look again: the upload cannot be repaired
    r2 = p.promote([(lo, lo + 5 * p.SL)])
    assert not r2.ok and p.usenet.fetched == []


def test_without_a_hook_the_promote_fails_as_before(tmp_path):
    p = Promoted(tmp_path)
    lo = 12 * MIB
    r = p.env.promote(LossyReader(p.env.data, [(lo, lo + 1000)]))
    assert not r.ok and r.reason == ops.REASON_CHUNK_MISMATCH and p.usenet.fetched == []


# ---- fix round ----

def test_a_damaged_index_is_a_final_set_mismatch(tmp_path):
    p = Plain(tmp_path)
    p.usenet.index = p.index[:20] + b"\xff" * 40 + p.index[60:]
    with pytest.raises(RepairFailed) as e:
        p.go([(0, 100)], usenet=p.usenet)
    assert e.value.reason == "set_mismatch" and e.value.final


def test_a_structural_problem_is_final_but_a_down_provider_is_not(tmp_path):
    p = Plain(tmp_path)

    def structural():
        raise ur.Permanent("posted in rar volumes")
    p.usenet.plain_parts = structural
    with pytest.raises(RepairFailed) as e:
        p.go([(0, 100)])
    assert e.value.reason == "set_mismatch" and e.value.final
    p2 = Plain(tmp_path)  # CannotTell without Permanent: a transient error, as before
    p2.usenet.plain = False
    with pytest.raises(RepairFailed) as e:
        p2.go([(0, 100)])
    assert not e.value.final


def test_a_damaged_vol_article_gives_way_to_the_next_volume(tmp_path):
    p = Plain(tmp_path)
    real = p.usenet.fetch_parts

    def fetch(ids):
        if ids == ["v0@t"]:
            raise ur.Permanent("part crc")
        return real(ids)
    p.usenet.fetch_parts = fetch
    (out, _), _ = p.go([(3 * S + 100, 3 * S + 600)])
    assert out == {0: chunk(p, 0)}


def test_too_many_bad_chunks_are_refused_before_the_layout_is_read(tmp_path):
    p = Plain(tmp_path)  # 5 recovery blocks, 4096-byte slices, 32 KiB chunks: 12 bad chunks lose 6 slices at least
    calls = []
    p.usenet.plain_parts = lambda: calls.append(1) or 1
    with pytest.raises(RepairFailed) as e:
        p.go([(o + 10, o + 20) for o in range(0, 12 * C, C)])
    assert e.value.reason == "too_many_lost" and calls == []


def test_a_singular_block_set_is_retried_with_another_subset(tmp_path, monkeypatch):
    p = Plain(tmp_path)
    real, seen = par2rec.Repair, []

    def once_singular(*a):
        seen.append(a[3][0][0])
        if len(seen) == 1:
            raise par2rec.RepairError("the chosen recovery blocks cannot rebuild these slices (singular)")
        return real(*a)
    monkeypatch.setattr(par2rec, "Repair", once_singular)
    (out, _), _ = p.go([(3 * S, 4 * S)])
    assert out == {0: chunk(p, 0)} and seen == [0, 1]


def test_the_strike_forgets_the_nzb_even_when_it_cannot_go_and_a_pass_retries_it(tmp_path, db):
    from tiering.offload import runner
    st.upsert(db, {"id": "id1", "lib_path": "/l/x.mkv", "remote_path": "/r/x", "nzb_path": "/n/m.nzb",
                   "kind": "movie", "state": "whole"})
    st.kv_set(db, repair.KEY + "id1", {"key": "K1", "outcome": "repaired", "final": True, "struck": False})
    struck, up = [], [False]

    def strike(keys):
        if not up[0]:
            raise OSError("down")
        struck.append(list(keys))
    me = SimpleNamespace(deps=SimpleNamespace(strike=strike), state=st)
    me._strike_repaired = lambda db, id: runner.Runner._strike_repaired(me, db, id)
    runner.Runner._strike_pending(me, db)
    assert st.get(db, "id1")["nzb_path"] is None and struck == [] and repair.pending_ids(db) == ["id1"]
    up[0] = True
    runner.Runner._strike_pending(me, db)
    assert struck == [["K1"]] and repair.pending_ids(db) == []


# ---- a test row (test-dead stretches) ----

def _rows(p):
    return {"id": ID, "nzb_path": "/n/Movie.nzb", "remote_path": "/r/x"}


def _dead_promote(p, tmp_path, monkeypatch, opt_in, lo):
    from tiering.offload import runner
    monkeypatch.setattr(ops, "_read_restore_nzb", lambda path: p.raw)
    f = tmp_path / "test-par2.json"
    f.write_text('{"%s": true}' % ID if opt_in else "{}")
    monkeypatch.setenv("TIERING_TEST_PAR2_FILE", str(f))
    dead = [(lo, lo + MIB)]
    hook = runner._repair_hook(p.env.db, _rows(p), SimpleNamespace(usenet=lambda r: p.usenet), dead, True)
    rd = runner._ZeroRanges(LossyReader(p.env.data, []), dead)
    return hook, p.env.promote(rd, repair=hook)


def test_a_test_dead_stretch_is_repaired_when_the_row_opts_in_and_nothing_is_kept(tmp_path, monkeypatch):
    p = Promoted(tmp_path)
    hook, r = _dead_promote(p, tmp_path, monkeypatch, True, 12 * MIB)
    assert hook is not None and hook.test
    assert r.ok, r.reason
    assert_whole(p.env)
    ev = {e["kind"]: e for e in st.events(p.env.db, ID)}
    assert "parity_repair_started" in ev and ev["parity_repaired"]["detail"]["test"] is True
    assert "skipped" in ev["parity_repaired"]["detail"]["strike"]
    assert repair.load_state(p.env.db, ID) is None and repair.pending_ids(p.env.db) == []


def test_a_test_dead_stretch_without_the_opt_in_fails_as_before_with_no_par2_reads(tmp_path, monkeypatch):
    p = Promoted(tmp_path)
    hook, r = _dead_promote(p, tmp_path, monkeypatch, False, 12 * MIB)
    assert hook is None
    assert not r.ok and r.reason == ops.REASON_CHUNK_MISMATCH
    assert p.usenet.fetched == [] and repair.load_state(p.env.db, ID) is None


class _WaitingRescue:
    """A rescue whose job needs chunk 0 and never finishes: it can only end through the fill."""

    def __call__(self, *a):
        return self

    ANSWERS = {"owned": set(), "finished": set(), "needed": [0], "pending": True, "dead_offsets": [],
               "error": None, "active": False, "idle": False, "abandon": False}

    def __getattr__(self, name):  # the rest (seen, close, prewarm, warm ...) does nothing
        return lambda *a, **k: self.ANSWERS.get(name)


def test_a_rescue_needing_a_parked_chunk_ends_the_fill_instead_of_waiting_for_ever(tmp_path):
    p = Promoted(tmp_path)
    lo = 12 * MIB + 1000  # chunk 0 of the middle
    r = p.env.promote(LossyReader(p.env.data, [(lo, lo + 300_000)]), repair=p.hook, rescue=_WaitingRescue())
    assert not r.ok and r.reason == ops.REASON_CHUNK_MISMATCH


def test_a_rebuild_that_gives_up_to_the_torrent_does_not_list_a_parked_chunk(tmp_path, monkeypatch):
    p = Promoted(tmp_path)
    lo, wrote = 12 * MIB + 1000, []  # chunk 0 of the middle
    rescue = _WaitingRescue()
    rescue.ANSWERS = {**rescue.ANSWERS, "needed": [], "abandon": True}  # it had rebuilt bytes in the stub
    rescue.error = lambda: RuntimeError("gave up") if p.hook.bad else None

    class Torrent:  # it answers only once the chunk is parked
        path = "/torrent/x"
        start = starting = eta = lambda self, *a: None

        def alive(self):
            return bool(p.hook.bad)

    atomic = ops._write_atomic
    monkeypatch.setattr(ops, "_write_atomic", lambda path, b: (wrote.append((str(path), b)), atomic(path, b))[1])
    p.env.promote(LossyReader(p.env.data, [(lo, lo + 300_000)]), repair=p.hook, rescue=rescue, torrent=Torrent())
    lists = [b.decode().split() for path, b in wrote if path.endswith(".fill")]
    parked = {str(o) for o in p.hook.bad}
    assert parked and lists and not parked & set(lists[0])


# ---- after a live stitch: the exact original back (Hook.restore)

class Reader(FakeUsenet):
    """The upload's articles: the original's bytes, zeros where ``gone`` ranges are."""

    def __init__(self, p, gone):
        super().__init__(p.index, p.parts)
        self.data, self.gone = p.data, gone

    def read(self, off, n, lenient=False):
        b = bytearray(self.data[off:off + n])
        for lo, hi in self.gone:
            a, z = max(lo, off), min(hi, off + n)
            if a < z:
                b[a - off:z - off] = bytes(z - a)
        return bytes(b)


def stitched(p, tmp_path, spans=((9 * S, 11 * S),)):
    """The library file as a live stitch leaves it: other bytes where the original's were lost."""
    b = bytearray(p.data)
    for lo, hi in spans:
        b[lo:hi] = RNG.randbytes(hi - lo)
    lib = tmp_path / "lib.mkv"
    lib.write_bytes(bytes(b))
    return str(lib)


def hook_for(p, tmp_path, usenet):
    db = st.open_db(str(tmp_path / "t.db"))
    return repair.Hook(db, "r1", "n.nzb", lambda _p: p.raw, lambda: usenet), db


def test_a_stitched_file_gets_its_original_bytes_back_from_articles_and_recovery_data(tmp_path):
    p = Plain(tmp_path)
    lib = stitched(p, tmp_path)  # slices 9 and 10 are another release's; no article has slice 9
    u = Reader(p, [(9 * S, 10 * S)])
    h, db = hook_for(p, tmp_path, u)
    tmp = str(tmp_path / "lib.par2")
    stats = h.restore(lib, len(p.data), C, tmp, hashlib.sha256(p.data).hexdigest())
    assert open(tmp, "rb").read() == p.data and stats["lost"] == 1
    assert u.fetched == [["v0@t"]]  # the smallest volume, 2 blocks
    assert open(lib, "rb").read() != p.data  # the library file is not touched
    h.repaired(stats["chunks"], stats)
    ev = [e for e in st.events(db, "r1") if e["kind"] == "parity_repaired"]
    assert ev and ev[0]["detail"]["bytes"] == stats["bytes"] == 2 * S
    assert repair.pending_strike(db, "r1")


def test_a_stitched_file_that_is_not_the_original_after_the_repair_is_refused_and_not_retried(tmp_path):
    p = Plain(tmp_path)
    lib = stitched(p, tmp_path)
    h, db = hook_for(p, tmp_path, Reader(p, []))
    tmp = str(tmp_path / "lib.par2")
    with pytest.raises(RepairFailed) as e:
        h.restore(lib, len(p.data), C, tmp, "0" * 64)  # the row was not the upload's file before the stitch
    assert e.value.reason == "sha_mismatch" and e.value.final and not os.path.exists(tmp)
    h2, _ = hook_for(p, tmp_path, Reader(p, []))
    assert h2.restore(lib, len(p.data), C, tmp, "0" * 64) is None  # a final outcome: not tried again


def test_more_lost_than_the_recovery_data_covers_is_refused_before_any_volume_is_fetched(tmp_path):
    p = Plain(tmp_path)
    lib = stitched(p, tmp_path, ((9 * S, 15 * S),))
    u = Reader(p, [(9 * S, 15 * S)])  # 6 slices lost, 5 recovery blocks
    h, _ = hook_for(p, tmp_path, u)
    with pytest.raises(RepairFailed) as e:
        h.restore(lib, len(p.data), C, str(tmp_path / "x"), "0" * 64)
    assert e.value.reason == "too_many_lost" and u.fetched == []


def test_a_long_stitched_stretch_with_one_lost_article_is_repaired_not_refused(tmp_path):
    p = Plain(tmp_path)
    lib = stitched(p, tmp_path, ((8 * S, 80 * S),))  # 9 chunks of another release's bytes, more than MAX_BAD_CHUNKS
    h, _ = hook_for(p, tmp_path, Reader(p, [(20 * S, 21 * S)]))  # the articles have all but slice 20
    tmp = str(tmp_path / "lib.par2")
    stats = h.restore(lib, len(p.data), C, tmp, hashlib.sha256(p.data).hexdigest())
    assert open(tmp, "rb").read() == p.data and stats["lost"] == 1 and stats["chunks"] == 1


def test_a_file_that_already_is_the_original_is_rebuilt_to_the_same_bytes(tmp_path):
    p = Plain(tmp_path)  # a crash between the exchange and the row's sha256: the next try finds the original
    lib = stitched(p, tmp_path, ())
    h, _ = hook_for(p, tmp_path, Reader(p, []))
    tmp = str(tmp_path / "lib.par2")
    stats = h.restore(lib, len(p.data), C, tmp, hashlib.sha256(p.data).hexdigest())
    assert stats["lost"] == 0
    assert open(tmp, "rb").read() == p.data
    h.repaired(0, stats)  # the upload lost nothing: it is not struck and the row keeps its NZB
    assert repair.pending_strike(h.db, h.id) is None


# ---- after a live stitch, before any recovery data: the stretches read again from the upload's own articles

class Strict(Reader):
    def read(self, off, n, lenient=False):
        if any(max(lo, off) < min(hi, off + n) for lo, hi in self.gone):
            raise ur.ArticleMissing("gone")
        return self.data[off:off + n]


SPANS = ((9 * S, 11 * S),)


def own(tmp_path, u, want=None, vols=(), clock=lambda: 1000.0):
    p = Plain(tmp_path, vols=vols)  # no recovery volumes at all
    lib = stitched(p, tmp_path, SPANS)
    db = st.open_db(str(tmp_path / "t.db"))
    h = repair.Hook(db, "r1", "n.nzb", lambda _p: p.raw, lambda: u(p), clock)
    tmp = str(tmp_path / "lib.par2")
    return p, lib, h, tmp, want or hashlib.sha256(p.data).hexdigest()


def test_a_stitched_file_whose_articles_are_all_there_is_whole_again_without_recovery_volumes(tmp_path):
    p, lib, h, tmp, want = own(tmp_path, lambda p: Strict(p, []))
    before = open(lib, "rb").read()
    stats = h.restore_own(lib, C, tmp, want, SPANS)
    assert open(tmp, "rb").read() == p.data and stats["lost"] == 0 and stats["bytes"] == 2 * S
    assert open(lib, "rb").read() == before  # the library file is not touched
    h.repaired(stats["chunks"], stats)
    assert repair.pending_strike(h.db, "r1") is None  # nothing was lost: the upload is not struck
    assert st.kv_get(h.db, "par2_repair:r1")["outcome"] == "intact"


def test_a_file_rebuilt_but_not_swapped_in_is_built_again_at_the_next_try(tmp_path):
    p, lib, h, tmp, want = own(tmp_path, lambda p: Strict(p, []))
    assert h.restore_own(lib, C, tmp, want, SPANS)
    os.unlink(tmp)  # somebody opened the file meanwhile: the runner did not swap
    assert h.restore_own(lib, C, tmp, want, SPANS) and open(tmp, "rb").read() == p.data


def test_an_upload_that_lost_nothing_may_be_repaired_from_par2_later(tmp_path):
    p, lib, h, tmp, want = own(tmp_path, lambda p: Strict(p, []), vols=((0, 1),))
    h._open()
    h._done("usenet", False)  # an earlier PAR2 try ended on a provider error and left its state
    stats = h.restore_own(lib, C, tmp, want, SPANS)
    h.repaired(stats["chunks"], stats)
    s = st.kv_get(h.db, "par2_repair:r1")
    assert s["outcome"] == "intact" and repair.allowed(s, h.key, 1000.0)


def test_one_article_gone_ends_the_try_quietly_and_the_par2_way_still_has_all_its_tries(tmp_path):
    p, lib, h, tmp, want = own(tmp_path, lambda p: Strict(p, [(9 * S, 10 * S)]))
    assert h.restore_own(lib, C, tmp, want, SPANS) is None and not os.path.exists(tmp)
    assert st.kv_get(h.db, "own_articles:r1")["outcome"] == "article_missing"
    assert st.kv_get(h.db, "par2_repair:r1") is None  # no PAR2 try used, none recorded
    assert h.restore(lib, len(p.data), C, tmp, want) is None  # today's path goes on as it was
    assert st.kv_get(h.db, "par2_repair:r1")["outcome"] == "no_recovery"


def test_a_missing_article_is_met_before_the_file_is_copied(tmp_path, monkeypatch):
    p, lib, h, tmp, want = own(tmp_path, lambda p: Strict(p, [(10 * S, 11 * S)]))
    monkeypatch.setattr(repair, "build_exact", lambda *a: pytest.fail("the file was copied"))
    assert h.restore_own(lib, C, tmp, want, SPANS) is None
    assert st.kv_get(h.db, "own_articles:r1")["outcome"] == "article_missing"


def test_an_unclear_answer_from_the_provider_is_not_a_loss(tmp_path):
    class Down(Strict):
        def read(self, off, n, lenient=False):
            raise ur.ProviderDown("provider timeout")
    p, lib, h, tmp, want = own(tmp_path, lambda p: Down(p, []))
    assert h.restore_own(lib, C, tmp, want, SPANS) is None
    assert st.kv_get(h.db, "own_articles:r1")["outcome"] == "usenet"


def test_a_wrong_hash_removes_the_temp_file_and_leaves_the_library_file(tmp_path):
    now = [1000.0]
    p, lib, h, tmp, want = own(tmp_path, lambda p: Strict(p, []), clock=lambda: now[0])
    before = open(lib, "rb").read()
    assert h.restore_own(lib, C, tmp, "0" * 64, SPANS) is None
    assert not os.path.exists(tmp) and open(lib, "rb").read() == before
    assert st.kv_get(h.db, "own_articles:r1")["outcome"] == "sha_mismatch"
    now[0] += repair.TRY_SPAN_S  # the same bytes give the same hash: the whole file is not copied again every day
    assert h.restore_own(lib, C, tmp, want, SPANS) is None and not os.path.exists(tmp)


def test_the_own_articles_try_is_limited_like_the_par2_way(tmp_path):
    now = [1000.0]
    p, lib, h, tmp, want = own(tmp_path, lambda p: Strict(p, [(9 * S, 10 * S)]), clock=lambda: now[0])
    for _ in range(repair.TRIES):
        assert h.restore_own(lib, C, tmp, want, SPANS) is None
    assert st.kv_get(h.db, "own_articles:r1")["n"] == repair.TRIES
    h.usenet = lambda: Strict(p, [])  # the articles are back, but today's tries are used
    assert h.restore_own(lib, C, tmp, want, SPANS) is None and not os.path.exists(tmp)
    now[0] += repair.TRY_SPAN_S
    assert h.restore_own(lib, C, tmp, want, SPANS)["lost"] == 0
