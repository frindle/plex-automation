"""A swapped or born release was never hashed (manifest `pending`). Its promote makes the chunk list and the sha256
from the bytes it fetches: no run of zeros, or right by its articles' CRC32, stands in for the chunk's hash."""
import fcntl
import hashlib
import json
import os

import blake3
import pytest

from tiering.offload import livestitch as ls
from tiering.offload import ops
from tiering.offload import state as st
from tiering.offload.tests.test_livestitch import FakeRescue, _events, _no_fetch_pauses, env  # noqa: F401
from tiering.offload.tests.test_ops import ID, MIB, Env, FakeReader, assert_whole
from tiering.offload.tests.test_par2_repair import LossyReader, Promoted
from tiering.offload.usenet_read import Checked

CS = ops.CHUNK_SIZE
RUN = 200 << 10  # of zeros: an article AltMount lacks holds more


@pytest.fixture
def big(env, tmp_path):  # noqa: F811
    """A middle of 12 chunks (env's has 2)."""
    (tmp_path / "big").mkdir()
    e = Env(tmp_path / "big", size=100 * MIB)
    assert e.offload().ok
    yield e
    e.db.close()


def pend(e):
    """The offloaded row as a swap or a born import leaves it."""
    man = json.load(open(e.manifest))
    del man["chunks_b3"]
    with open(e.manifest, "w") as f:
        json.dump({**man, "pending": True, "born": True}, f)
    os.unlink(e.chunks)
    with e.db:
        e.db.execute("UPDATE files SET sha256=NULL WHERE id=?", (ID,))
    return st.get(e.db, ID)


def digests(e, row):
    mid = e.data[row["head_len"]:row["size"] - row["tail_len"]]
    return [blake3.blake3(mid[i:i + CS]).digest() for i in range(0, len(mid), CS)]


def listed(e):
    blob = open(e.chunks, "rb").read()
    return [blob[i:i + 32] for i in range(0, len(blob), 32)]


class Articles(LossyReader):
    """Its direct article reads are strict: bytes of articles that are all there come back Checked."""

    def read_articles(self, path, off, n):
        b = self._zeroed(off, n)
        return Checked(b) if b == self.data[off:off + n] else b


def test_a_play_promotes_the_row_and_leaves_its_chunk_list_and_sha256(env):  # noqa: F811
    row = pend(env)
    seen = {}
    hook = env.hook()

    def step(n):
        seen.setdefault(n, listed(env) if os.path.exists(env.chunks) else None)
        hook(n)
    reader = FakeReader(env.data)
    r = env.promote(reader, urgent=lambda: True, rescue=FakeRescue(), after_step=step)
    assert r.ok and r.state == "whole", r
    assert_whole(env)
    assert st.get(env.db, ID)["sha256"] == env.sha and not _events(env, "stitched")
    assert seen[1] == digests(env, row)
    assert sum(n for _, n in reader.calls) < row["size"]  # nothing was read twice


def test_a_lost_article_is_rebuilt_and_its_chunk_never_gets_a_digest(big):
    row = pend(big)
    lo = row["head_len"] + 2 * CS + MIB
    seen = []
    hook = big.hook()
    fake = FakeRescue()
    r = big.promote(LossyReader(big.data, [(lo, lo + 700_000)]), urgent=lambda: True, rescue=fake,
                    after_step=lambda n: (n == 1 and seen.extend(listed(big)), hook(n)))
    assert r.ok and r.state == "whole", r
    a, b = fake.span()
    want = big.data[:a] + b"\x5a" * (b - a) + big.data[b:]
    assert fake.taken == 2 and big.read_lib() == want
    assert st.get(big.db, ID)["sha256"] == hashlib.sha256(want).hexdigest()
    assert seen == [bytes(32) if k == 2 else d for k, d in enumerate(digests(big, row))]
    # it never passes for the release's own file: the follow-up is queued, with no hash to go back to
    assert json.loads(_events(big, "stitched")[0][1])["was"] is None
    assert st.kv_get(big.db, "stitched_pending", {})[ID]["was"] is None


@pytest.mark.parametrize("lo,hi,right", [
    (CS, 2 * CS, False),                          # the whole chunk
    (CS - RUN, CS + 50_000, False),               # only its first bytes are the lost article's
    (2 * CS - 50_000, 2 * CS + RUN, False),       # only its last ones
    (CS - 20_000, CS + 50_000, False),            # a short run, and its articles are gone
    (2 * CS, 3 * CS, True),                       # the next chunk's
])
def test_an_article_cut_by_the_edge_of_a_chunk_is_seen(lo, hi, right):
    data = bytes(range(1, 256)) * (4 * CS // 255)
    rd = ops._Unhashed(LossyReader(data, [(lo, hi)]), {"remote_path": "/r/a.mkv", "size": len(data)})
    assert ops._right(rd.read_range("/r/a.mkv", CS, CS), None) is right
    assert ops._right(rd.read_range("/r/other.mkv", 3 * CS, 1000), None) is False  # nothing vouches for another copy


@pytest.mark.parametrize("reader,ok", [(Articles, True), (LossyReader, False)])
def test_real_zeros_count_when_their_articles_prove_them(env, reader, ok):  # noqa: F811
    row = pend(env)
    at = row["head_len"] + CS + 1000
    # the file really has the zeros: only the stand-in for the articles differs
    env.data = env.data[:at] + bytes(RUN) + env.data[at + RUN:]
    fake = FakeRescue()
    r = env.promote(reader(env.data, []), urgent=lambda: True, rescue=fake)
    assert r.ok, r
    assert (fake.taken is None) is ok and bool(_events(env, "stitched")) is not ok
    assert (env.read_lib() == env.data) is ok


@pytest.mark.parametrize("rescue", [None, FakeRescue])
def test_zeros_nobody_can_settle_are_no_loss(big, rescue):
    """No article can be read: the row is not failed, rebuilt or replaced, and each play after the first reads only
    that chunk again."""
    row = pend(big)
    at = row["head_len"] + 2 * CS + 1000
    big.data = big.data[:at] + bytes(RUN) + big.data[at + RUN:]
    fill = big.chunks[:-len("chunks")] + "fill"

    def play(rd):
        fake = rescue and rescue()
        r = big.promote(rd, **({"rescue": fake, "urgent": lambda: True} if fake else {}))
        assert not fake or fake.taken is None
        return r, {(off - row["head_len"]) // CS for off, n in rd.calls if n > RUN}
    for want in (set(range(12)), {2}, {2}):
        r, got = play(FakeReader(big.data))
        assert (r.ok, r.state, r.reason) == (False, "offloaded", ops.REASON_UNDECIDED) and got == want
        now = st.get(big.db, ID)
        assert now["state"] == "offloaded" and now["sha256"] is None and json.load(open(big.manifest))["pending"]
        assert [k for k, d in enumerate(listed(big)) if not any(d)] == [2]
        assert ops._read_fill(fill, row["head_len"], CS, 12) == set(range(12))  # all of it plays from the stub
    assert os.path.islink(big.lib) and not _events(big, "failed") and not _events(big, "stitched")
    assert st.kv_get(big.db, "stitched_pending", {}) == {}
    with open(big.stub, "rb") as f:
        f.seek(row["head_len"])
        assert f.read(12 * CS) == big.data[row["head_len"]:][:12 * CS]
    r, got = play(Articles(big.data, []))  # they can be read again: settled, and nothing else is fetched
    assert r.ok and got == {2} and big.read_lib() == big.data, r
    assert st.get(big.db, ID)["sha256"] == hashlib.sha256(big.data).hexdigest()


def test_the_last_word_is_the_articles_also_when_they_answer_late(big):
    row = pend(big)
    lo = row["head_len"] + 2 * CS + MIB

    class Late(LossyReader):
        asked = 0

        def read_articles(self, path, off, n):
            self.asked += 1
            return super().read_articles(path, off, n) if self.asked > 1 else None  # a provider was down
    fake = FakeRescue()
    r = big.promote(Late(big.data, [(lo, lo + 700_000)]), urgent=lambda: True, rescue=fake)
    assert r.ok and fake.taken == 2, r


def test_tierfs_sees_by_the_manifest_s_lock_whether_a_promote_runs(big):
    pend(big)

    def alive():
        with open(big.manifest) as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False
    seen = []

    class Looks(FakeReader):
        def read_range(self, *a):
            seen.append(alive())
            return super().read_range(*a)
    r = big.promote(Looks(big.data), stop=lambda: len(seen) >= 3)
    assert not r.ok and seen and all(seen) and not alive()


class LateOnce(Articles):
    """AltMount answers an article it had no time for with zeros, once: the next read has it."""

    def read_range(self, path, off, n):
        b = super().read_range(path, off, n)
        self.lost = [(lo, hi) for lo, hi in self.lost if not (lo < off + n and off < hi)]
        return b


@pytest.mark.parametrize("cut", [True, False])
def test_zeros_too_short_for_an_article_are_settled_by_the_articles(big, cut):
    """An article cut by the chunk's edge that is there again for the look past the edge, and the last, shorter
    article of a RAR volume."""
    row = pend(big)
    at = row["head_len"] + 2 * CS
    lo = at if cut else at + MIB
    rd = LateOnce(big.data, [(lo, lo + 100_000)])
    r = big.promote(rd)
    assert r.ok, r
    assert_whole(big)
    assert st.get(big.db, ID)["sha256"] == big.sha


def test_a_lost_short_article_is_rebuilt(big):
    row = pend(big)
    lo = row["head_len"] + 2 * CS + MIB
    fake = FakeRescue()
    r = big.promote(LossyReader(big.data, [(lo, lo + 100_000)]), urgent=lambda: True, rescue=fake)
    assert r.ok and fake.taken == 2, r


def test_short_zeros_nobody_can_tell_are_the_files(big):
    row = pend(big)
    lo = row["head_len"] + 2 * CS + MIB
    big.data = big.data[:lo] + bytes(100_000) + big.data[lo + 100_000:]
    r = big.promote(FakeReader(big.data))  # no direct reader
    assert r.ok and big.read_lib() == big.data, r


def _stopped(e, n=3):
    """A promote that was stopped after n chunks."""
    r = e.promote(stop=lambda: os.path.exists(e.chunks) and sum(map(any, listed(e))) >= n)
    assert not r.ok and st.get(e.db, ID)["state"] == "promoting", r
    have = [k for k, d in enumerate(listed(e)) if any(d)]
    assert n <= len(have) < 12
    return have


def test_a_restart_keeps_what_has_a_digest_and_fetches_the_rest(big):
    row = pend(big)
    have = _stopped(big)
    with open(big.chunks, "r+b") as f:  # a listed chunk without one: a rebuilt chunk whose record is gone
        f.seek(32 * have[0])
        f.write(bytes(32))
    rd = FakeReader(big.data)
    r = big.promote(rd)
    assert r.ok, r
    assert_whole(big)
    got = {(off - row["head_len"]) // CS for off, n in rd.calls if n > RUN}
    assert got == set(range(len(digests(big, row)))) - set(have[1:])


@pytest.mark.parametrize("rescue", [None, FakeRescue])
def test_a_digest_is_on_disk_before_its_chunk_is_listed(big, monkeypatch, rescue):
    """One lost in a power cut would have a chunk fetched again, over what a rebuild patched in it."""
    row = pend(big)
    fill, real, synced, seen = big.chunks[:-len("chunks")] + "fill", os.fdatasync, set(), set()

    def fdatasync(fd):
        seen.update(ops._read_fill(fill, row["head_len"], CS, 12))
        assert seen <= synced
        have = {k for k, d in enumerate(listed(big)) if any(d)}
        real(fd)
        if os.readlink(f"/proc/self/fd/{fd}") == big.chunks:
            synced.update(have)
    monkeypatch.setattr(os, "fdatasync", fdatasync)
    r = big.promote(**({"rescue": rescue(), "urgent": lambda: True} if rescue else {}))
    assert r.ok, r
    assert seen and synced == set(range(12))


def test_bytes_that_changed_after_their_digest_are_never_swapped_in(big):
    row = pend(big)
    have = _stopped(big)
    with open(big.stub, "r+b") as f:
        f.seek(row["head_len"] + have[0] * CS + 5)
        f.write(b"\x00\x01\x02")
    r = big.promote()
    assert not r.ok and r.state == "failed" and os.path.islink(big.lib)
    assert st.get(big.db, ID)["sha256"] is None


def test_a_hash_build_that_has_the_row_keeps_it(env):  # noqa: F811
    pend(env)
    with ops._id_lock(env.db, f"{ID}.hash") as free:
        assert free
        r = env.promote()
        assert not r.ok and r.reason == ops._BUSY and st.get(env.db, ID)["state"] == "offloaded"
    assert env.promote().ok


def test_a_chunk_repaired_from_par2_gets_its_digest(tmp_path):
    p = Promoted(tmp_path)
    pend(p.env)
    lo = 12 * MIB + 1000
    r = p.promote([(lo, lo + 300_000)])
    assert r.ok, r
    assert_whole(p.env)
    assert st.get(p.env.db, ID)["sha256"] == p.env.sha


def test_once_promoted_it_is_offloaded_and_shortened_like_any_row(tmp_path):
    from tiering.offload.tests import test_shorten as S
    e = S.offloaded(tmp_path / "a")
    row = pend(e)
    assert not S.shorten(e).ok
    assert e.promote().ok
    e.row = st.get(e.db, ID)
    assert e.offload().ok
    r = S.shorten(e)
    assert r.ok, r
    S.assert_short(e, row["head_len"])
    e.db.close()


def test_a_hashed_row_is_judged_by_its_list_as_before(env):  # noqa: F811
    row = st.get(env.db, ID)
    fake = FakeRescue()
    r = env.promote(FakeReader(env.data, corrupt_at=row["head_len"] + 10), urgent=lambda: True, rescue=fake)
    assert r.ok and fake.taken == 0  # one wrong byte, no zeros: a list tells it, a row without one could not
    assert not os.path.exists(ls.work_dir(env.stub, ID))


@pytest.mark.parametrize("spoilt", [False, True])
def test_a_chunk_beside_the_head_that_is_on_disk_needs_no_article(big, spoilt):
    """The stretch up to the first video cue: no rebuild can make it, so the stub's own bytes count, also without a digest."""
    row = pend(big)
    lo, hi = row["head_len"] + CS + 1000, row["size"] - row["tail_len"]
    with open(row["stub_path"], "r+b") as f:
        f.seek(row["head_len"])
        f.write(big.data[row["head_len"]:lo])
    b3 = ops.seams_b3(row["stub_path"], row["size"], row["head_len"], row["tail_len"], lo, hi)
    st.update_if(big.db, ID, "offloaded", punch_lo=lo, punch_hi=hi, seams_b3="0" * 64 if spoilt else b3)
    reader = LossyReader(big.data, [(row["head_len"] + MIB, row["head_len"] + 2 * MIB)])
    seen, hook = [], big.hook()
    r = big.promote(reader, after_step=lambda n: (n == 1 and seen.extend(listed(big)), hook(n)))
    assert r.ok is not spoilt, r
    if not spoilt:
        assert_whole(big)
        assert seen == digests(big, row) and st.get(big.db, ID)["sha256"] == big.sha
