"""The MKV offload on the file shapes a library holds: every combination of audio and subtitle
tracks (none, one, several), laced audio, BlockGroups, a tap failing while the other works,
and a resume after a crash at each step. Containers are built from bytes; nothing is encoded."""
import hashlib
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from test_ops import MTIME_NS, Crash, Env, FakeReader, _punch_supported  # noqa: E402
from tiering.offload import ops, subkeep  # noqa: E402
from tiering.offload import state as st  # noqa: E402
from tiering.offload import stitch as sx  # noqa: E402

pytestmark = pytest.mark.skipif(not _punch_supported(), reason="filesystem does not support PUNCH_HOLE")

N = 70
VID, AUD, AUD2, SUB, SUB2 = 1, 2, 4, 3, 5


class Laced(bytes):
    def __new__(cls, b, lace):
        o = super().__new__(cls, b)
        o.lace = lace
        return o


def build(tracks, blocks, payload=1_000_000, between=None, front=b""):
    """Matroska bytes with a video track (1) and `tracks` [(number, type, codec)]; `blocks(i)` gives
    cluster i's non-video blocks. One cluster and one video cue per cluster."""
    ebml = sx.element(sx.EBML_HDR, sx.element(0x4282, b"matroska"))
    info = sx.element(sx.INFO, sx.element(sx.TSCALE, sx.uint(1000000))
                      + sx.element(sx.DURATION, struct.pack(">d", 2000.0 * N)))

    def entry(n, ty, codec):
        return sx.element(sx.TRACKENTRY, sx.element(sx.TRACKNUMBER, sx.uint(n))
                          + sx.element(sx.TRACKTYPE, sx.uint(ty)) + sx.element(sx.CODECID, codec))
    tr = sx.element(sx.TRACKS, entry(VID, 1, b"V_MPEGH/ISO/HEVC") + b"".join(entry(*t) for t in tracks))
    clusters = [sx.cluster_bytes(i * 2000, [sx.block_bytes(VID, 0, True, bytes([i % 251 + 1]) * payload)] + blocks(i))
                + (between(i) if between else b"") for i in range(N)]

    def seek(eid, pos):
        return sx.element(sx.SEEK, sx.element(sx.SEEKID, sx.enc_id(eid)) + sx.element(sx.SEEKPOS, sx.uint(pos, 4)))

    def seekhead(pi, pt, pc):
        return sx.element(sx.SEEKHEAD, seek(sx.INFO, pi) + seek(sx.TRACKS, pt) + seek(sx.CUES, pc))
    pos_info = len(seekhead(0, 0, 0))
    pos_tracks = pos_info + len(info)
    rel, cur = [], pos_tracks + len(tr) + len(front)
    for c in clusters:
        rel.append(cur)
        cur += len(c)
    cues = sx.element(sx.CUES, b"".join(
        sx.element(sx.CUEPOINT, sx.element(sx.CUETIME, sx.uint(i * 2000)) + sx.element(
            sx.CUETRACKPOS, sx.element(sx.CUETRACK, sx.uint(1)) + sx.element(sx.CUECLUSTERPOS, sx.uint(r))))
        for i, r in enumerate(rel)))
    seg = seekhead(pos_info, pos_tracks, cur) + info + tr + front + b"".join(clusters) + cues
    return ebml + sx.enc_id(sx.SEGMENT) + sx.enc_size(len(seg), 8) + seg


def env_for(tmp_path, data, name=None):
    e = Env(tmp_path, size=1 << 20)
    if name:
        e.lib = os.path.join(os.path.dirname(e.lib), name)
        e.row["lib_path"] = e.lib
    with open(e.lib, "wb") as f:
        f.write(data)
    os.utime(e.lib, ns=(MTIME_NS, MTIME_NS))
    e.data, e.sha = data, hashlib.sha256(data).hexdigest()
    e.row["sha256"] = e.sha
    st.upsert(e.db, e.row)
    return e


def ac3(i):
    return b"a%03d" % i * 175


def pgs(i):
    return b"PGS-%03d-" % i * 40


A1 = (AUD, 2, b"A_EAC3")
A2 = (AUD2, 2, b"A_AAC")
S1 = (SUB, 17, b"S_HDMV/PGS")
S2 = (SUB2, 17, b"S_TEXT/UTF8")


def blk(a=(), s=(), group=False, lace=None):
    def f(i):
        out = []
        for t in a:
            d = ac3(i) if lace is None else Laced(bytes([2]) + ac3(i) * 3, lace)
            out.append(sx.block_bytes(t, 10, True, d, 5 if group else None))
        for t in s:
            out.append(sx.block_bytes(t, 100, True, pgs(i), 1500))
        return out
    return f


SHAPES = {
    "video_only": ([], blk()),
    "audio_only": ([A1], blk([AUD])),
    "subs_only": ([S1], blk(s=[SUB])),
    "audio_and_subs": ([A1, S1], blk([AUD], [SUB])),
    "two_audio_no_subs": ([A1, A2], blk([AUD, AUD2])),
    "two_audio_two_subs": ([A1, A2, S1, S2], blk([AUD, AUD2], [SUB, SUB2])),
    "audio_blockgroups": ([A1], blk([AUD], group=True)),
    "audio_fixed_lace": ([A1], blk([AUD], lace=0x04)),
}


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_every_audio_and_subtitle_shape_offloads_and_promotes(tmp_path, shape):
    tracks, blocks = SHAPES[shape]
    e = env_for(tmp_path, build(tracks, blocks))
    try:
        r = e.offload()
        assert r.ok, r
        row = st.get(e.db, e.row["id"])
        side, ah = (p(e.stub, e.row["id"]) for p in (subkeep.path_for, subkeep.ahash_path))
        kinds = {t[1] for t in tracks}
        assert os.path.exists(side) == (17 in kinds) and os.path.exists(ah) == (2 in kinds)
        ev = [x for x in st.events(e.db, e.row["id"]) if x["kind"] == "offload_start"][-1]["detail"]
        if kinds - {1}:
            assert ev["subs_kept"]["freed"] == row["punch_hi"] - row["punch_lo"] - sum(
                os.path.getsize(p) for p in (side, ah) if os.path.exists(p))
        else:
            assert "subs_kept" not in ev
        r = e.promote(FakeReader(e.data))
        assert r.ok, r
        assert not os.path.exists(side) and not os.path.exists(ah)
    finally:
        e.db.close()


def test_a_punch_the_live_rebuild_would_refuse_keeps_the_file_whole(tmp_path, monkeypatch):
    e = env_for(tmp_path, build([A1], blk([AUD])))
    asked = []
    monkeypatch.setattr(sx, "lost_blocker", lambda p, A, B: asked.append((A, B)) or "the frame times step 9 ms")
    try:
        r = e.offload()
        assert not r.ok and r.reason == "mkv: the frame times step 9 ms", r
        assert len(asked) == 1 and asked[0][0] < asked[0][1]
        with open(e.lib, "rb") as f:
            assert f.read() == e.data
        assert not os.path.exists(subkeep.ahash_path(e.stub, e.row["id"]))
    finally:
        e.db.close()


def test_the_rebuild_gate_off_skips_that_check(tmp_path, monkeypatch):
    e = env_for(tmp_path, build([A1], blk([AUD])))
    monkeypatch.setenv("TIERING_REBUILD_GATE", "0")  # the e2e stack's fake media
    monkeypatch.setattr(sx, "lost_blocker", lambda p, A, B: "asked")
    try:
        r = e.offload()
        assert r.ok, r
    finally:
        e.db.close()


def test_a_subtitle_tap_failing_leaves_the_audio_hashes_and_the_offload_going(tmp_path):
    laced_sub = Laced(b"\x01xx", 0x04)
    tracks, blocks = [A1, S1], blk([AUD])

    def f(i):
        return blocks(i) + ([sx.block_bytes(SUB, 0, True, laced_sub)] if i == 30 else [])
    e = env_for(tmp_path, build(tracks, f))
    try:
        r = e.offload()
        assert r.ok, r
        side, ah = (p(e.stub, e.row["id"]) for p in (subkeep.path_for, subkeep.ahash_path))
        assert not os.path.exists(side) and not os.path.exists(side + ".tmp") and os.path.exists(ah)
        assert subkeep.load(ah, *ops.punch_range(st.get(e.db, e.row["id"])), e.sha)
        ev = [x for x in st.events(e.db, e.row["id"]) if x["kind"] == "offload_start"][-1]["detail"]
        assert "laced" in ev["subs_kept"]["error"]
    finally:
        e.db.close()


def test_an_audio_tap_failing_leaves_the_subtitles_and_the_offload_going(tmp_path):
    def f(i):
        b = blk(s=[SUB])(i)
        return b + [sx.block_bytes(AUD, 0, True, Laced(b"", 0x02))] if i == 30 else b + [
            sx.block_bytes(AUD, 10, True, ac3(i))]
    e = env_for(tmp_path, build([A1, S1], f))
    try:
        r = e.offload()
        assert r.ok, r
        side, ah = (p(e.stub, e.row["id"]) for p in (subkeep.path_for, subkeep.ahash_path))
        assert os.path.exists(side) and not os.path.exists(ah) and not os.path.exists(ah + ".tmp")
        assert subkeep.covers_subs(e.stub, e.row["id"], e.sha, 1)
    finally:
        e.db.close()


@pytest.mark.parametrize("shape", ["audio_only", "subs_only", "two_audio_two_subs"])
@pytest.mark.parametrize("crash_at", [1, 2, 3, 4, 5, 6])
def test_a_crash_at_any_step_resumes_and_keeps_the_sidecars(tmp_path, shape, crash_at):
    tracks, blocks = SHAPES[shape]
    e = env_for(tmp_path, build(tracks, blocks))
    try:
        with pytest.raises(Crash):
            e.offload(after_step=e.hook(crash_at=crash_at))
        side, ah = (p(e.stub, e.row["id"]) for p in (subkeep.path_for, subkeep.ahash_path))
        before = {p: open(p, "rb").read() for p in (side, ah) if os.path.exists(p)}
        r = e.offload()
        assert r.ok and r.state == "offloaded", r
        after = {p: open(p, "rb").read() for p in (side, ah) if os.path.exists(p)}
        # step 3's single read writes them: a crash before it leaves none, the resumed read makes them
        assert after == before if crash_at >= 3 else after and not before
        assert e.promote(FakeReader(e.data)).ok
        assert not os.path.exists(side) and not os.path.exists(ah)
    finally:
        e.db.close()


def test_a_name_with_an_apostrophe_a_plus_an_ampersand_and_unicode_offloads(tmp_path):
    tracks, blocks = SHAPES["audio_only"]
    e = env_for(tmp_path, build(tracks, blocks), name="Don't Stop + Rock & Roll é日 (2020).mkv")
    try:
        assert e.offload().ok
        assert e.promote(FakeReader(e.data)).ok
    finally:
        e.db.close()


def test_two_byte_track_numbers_and_elements_between_the_clusters_keep_both_sidecars(tmp_path):
    a, sb = (200, 2, b"A_TRUEHD"), (201, 17, b"S_HDMV/PGS")
    front = (sx.element(0x1941A469, sx.element(0x61A7, sx.element(0x466E, b"font.ttf") + sx.element(0x465C, b"x" * 300)))
             + sx.element(0x1043A770, sx.element(0x45B9, sx.element(0x73C4, sx.uint(1)))))  # attachments, chapters

    def between(i):  # a Void after every cluster, Tags after some
        return sx.void(40) + (sx.element(0x1254C367, sx.element(0x7373, b"t")) if i % 7 == 0 else b"")
    e = env_for(tmp_path, build([a, sb], blk([200], [201]), between=between, front=front))
    try:
        assert e.offload().ok
        side, ah = (p(e.stub, e.row["id"]) for p in (subkeep.path_for, subkeep.ahash_path))
        assert os.path.exists(side) and os.path.exists(ah)
        lo, hi = ops.punch_range(st.get(e.db, e.row["id"]))
        assert subkeep.load(side, lo, hi, e.sha)[0] == {201: "S_HDMV/PGS"}
        assert subkeep.load(ah, lo, hi, e.sha)[0] == {200: "A_TRUEHD"}
    finally:
        e.db.close()
