"""Kept subtitles (subkeep): the offload keeps the original's subtitle packets of the punched
range beside the stub, so a live rebuild puts picture subtitles back exactly."""
import hashlib
import os
import sqlite3
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from test_ops import MTIME_NS, Env, FakeReader, _punch_supported  # noqa: E402
from tiering.offload import ops, subkeep  # noqa: E402
from tiering.offload import state as st  # noqa: E402
from tiering.offload import stitch as sx  # noqa: E402

MIB = 1 << 20
SUB = 3


def sub_blocks(i):
    """cluster i's subtitle packets: (rel ticks, data, duration or None)"""
    if i % 3 == 0:
        return [(100, b"PGS-%03d-" % i * 40, 1500)]
    if i % 3 == 1:
        return [(200, b"txt-%03d" % i, None), (900, b"end-%03d" % i, 50)]
    return []


def make_mkv(payloads, extra_cluster=None, subs=True, video=None, vtracks=()):
    """Matroska bytes: video (1), audio (2), PGS subtitles (3); one cluster per payload with a
    cue each. Returns (bytes, absolute cluster starts)."""
    ebml = sx.element(sx.EBML_HDR, sx.element(0x4282, b"matroska"))
    info = sx.element(sx.INFO, sx.element(sx.TSCALE, sx.uint(1000000))
                      + sx.element(sx.DURATION, struct.pack(">d", 2000.0 * len(payloads))))

    def entry(n, ty, codec):
        return sx.element(sx.TRACKENTRY, sx.element(sx.TRACKNUMBER, sx.uint(n))
                          + sx.element(sx.TRACKTYPE, sx.uint(ty)) + sx.element(sx.CODECID, codec))
    tracks = sx.element(sx.TRACKS, entry(1, 1, b"V_MPEGH/ISO/HEVC") + entry(2, 2, b"A_AC3")
                        + (entry(SUB, 17, b"S_HDMV/PGS") if subs else b"")
                        + b"".join(entry(n, 1, b"V_MPEGH/ISO/HEVC") for n in vtracks))
    clusters = []
    for i, n in enumerate(payloads):
        vid = [(1, 0, bytes([i % 251 + 1]) * n)] if video is None else video(i, n)  # video(i, n): [(track, rel ticks, data)]
        blocks = [sx.block_bytes(tr, rel, True, d) for tr, rel, d in vid] + [sx.block_bytes(2, 10, True, b"a" * 700)]
        blocks += [sx.block_bytes(SUB, rel, True, d, du) for rel, d, du in sub_blocks(i)] if subs else []
        clusters.append(sx.cluster_bytes(i * 2000, blocks))
        if extra_cluster is not None and i == extra_cluster[0]:
            clusters.append(extra_cluster[1])

    def seek(eid, pos):
        return sx.element(sx.SEEK, sx.element(sx.SEEKID, sx.enc_id(eid)) + sx.element(sx.SEEKPOS, sx.uint(pos, 4)))

    def seekhead(pi, pt, pc):
        return sx.element(sx.SEEKHEAD, seek(sx.INFO, pi) + seek(sx.TRACKS, pt) + seek(sx.CUES, pc))
    pos_info = len(seekhead(0, 0, 0))
    pos_tracks = pos_info + len(info)
    rel, cur = [], pos_tracks + len(tracks)
    for c in clusters:
        rel.append(cur)
        cur += len(c)
    cues = sx.element(sx.CUES, b"".join(
        sx.element(sx.CUEPOINT, sx.element(sx.CUETIME, sx.uint(i * 2000)) + sx.element(
            sx.CUETRACKPOS, sx.element(sx.CUETRACK, sx.uint(1)) + sx.element(sx.CUECLUSTERPOS, sx.uint(r))))
        for i, r in enumerate(rel[:len(payloads)])))
    seg = seekhead(pos_info, pos_tracks, cur) + info + tracks + b"".join(clusters) + cues
    seg0 = len(ebml) + 4 + 8
    return ebml + sx.enc_id(sx.SEGMENT) + sx.enc_size(len(seg), 8) + seg, [seg0 + r for r in rel]


def expected(starts, i0, i1):
    return [(starts[i], SUB, i * 2000 + rel, du, d) for i in range(i0, i1) for rel, d, du in sub_blocks(i)]


SHA = "ab" * 32


def keep(tmp_path, data, lo, hi, step=MIB, upto=None):
    p = str(tmp_path / ".subs-x")
    tap = subkeep.Tap(lo, hi, {SUB: "S_HDMV/PGS"}, p)
    try:
        data = data if upto is None else data[:upto]
        for off in range(0, len(data), step):
            tap.feed(off, data[off:off + step])
        return p, tap.commit(SHA)
    finally:
        tap.close()


@pytest.mark.parametrize("step", [MIB, 4099, 7])
def test_the_kept_file_holds_the_subtitle_packets_of_the_clusters_in_the_range_only(tmp_path, step):
    data, starts = make_mkv([30_000] * 12)
    p, kept = keep(tmp_path, data, starts[2], starts[9], step)
    want = expected(starts, 2, 9)
    assert kept == {"tracks": 1, "packets": len(want), "bytes": sum(len(x[4]) for x in want)}
    assert subkeep.load(p, starts[2], starts[9], SHA) == ({SUB: "S_HDMV/PGS"}, want)
    assert not os.path.exists(p + ".tmp")


def test_load_gives_only_the_asked_clusters_and_refuses_another_file_or_range(tmp_path):
    data, starts = make_mkv([30_000] * 12)
    p, _ = keep(tmp_path, data, starts[2], starts[9])
    assert subkeep.load(p, starts[4], starts[7], SHA)[1] == expected(starts, 4, 7)
    with pytest.raises(ValueError, match="another file"):
        subkeep.load(p, starts[4], starts[7], "cd" * 32)
    with pytest.raises(ValueError, match="cover"):
        subkeep.load(p, starts[1], starts[7], SHA)
    assert subkeep.load(str(tmp_path / "missing"), 0, 1) is None


@pytest.mark.parametrize("cut", ["flip", "short"])
def test_a_damaged_kept_file_is_refused(tmp_path, cut):
    data, starts = make_mkv([30_000] * 12)
    p, _ = keep(tmp_path, data, starts[2], starts[9])
    b = bytearray(open(p, "rb").read())
    if cut == "flip":
        b[len(b) // 2] ^= 1
    else:
        del b[-100:]
    open(p, "wb").write(bytes(b))
    with pytest.raises(ValueError):
        subkeep.load(p, starts[2], starts[9], SHA)


def test_a_laced_subtitle_block_keeps_nothing(tmp_path):
    laced = sx.cluster_bytes(99_000, [sx.element(sx.SIMPLEBLOCK, sx.enc_size(SUB) + struct.pack(">hB", 0, 0x82)
                                                 + b"\x01" + b"xx")])
    data, starts = make_mkv([30_000] * 8, extra_cluster=(4, laced))
    p, kept = keep(tmp_path, data, starts[1], starts[7])
    assert "laced" in kept["error"]
    assert not os.path.exists(p) and not os.path.exists(p + ".tmp")


def test_a_cluster_of_unknown_size_keeps_nothing(tmp_path):
    unknown = sx.enc_id(sx.CLUSTER) + b"\x01\xff\xff\xff\xff\xff\xff\xff" + sx.element(sx.TIMESTAMP, sx.uint(1))
    data, starts = make_mkv([30_000] * 8, extra_cluster=(4, unknown))
    p, kept = keep(tmp_path, data, starts[1], starts[7])
    assert "unknown size" in kept["error"] and not os.path.exists(p)


def test_a_read_that_stops_short_keeps_nothing_and_drops_an_older_kept_file(tmp_path):
    data, starts = make_mkv([30_000] * 8)
    p, _ = keep(tmp_path, data, starts[1], starts[7])
    assert os.path.exists(p)
    p, kept = keep(tmp_path, data, starts[1], starts[7], upto=starts[5] + 100)
    assert "error" in kept and not os.path.exists(p) and not os.path.exists(p + ".tmp")


def test_a_write_error_costs_only_the_kept_file(tmp_path):
    # a full disk: close flushes and raises the write error again; commit must still answer
    import errno
    import io
    data, starts = make_mkv([30_000] * 8)
    p = str(tmp_path / ".subs-x")
    tap = subkeep.Tap(starts[1], starts[7], {SUB: "S_HDMV/PGS"}, p)

    class Full(io.FileIO):
        def write(self, b):
            raise OSError(errno.ENOSPC, "No space left on device")
    tap.f.close()
    tap.f = io.BufferedWriter(Full(p + ".tmp", "w"))
    for off in range(0, len(data), MIB):
        tap.feed(off, data[off:off + MIB])
    assert "error" in tap.commit(SHA)
    tap.close()
    assert not os.path.exists(p + ".tmp") and not os.path.exists(p)


def test_close_without_commit_leaves_nothing(tmp_path):
    p = str(tmp_path / ".subs-x")
    tap = subkeep.Tap(0, 10, {SUB: "S_HDMV/PGS"}, p)
    assert os.path.exists(p + ".tmp")
    tap.close()
    assert not os.path.exists(p + ".tmp") and not os.path.exists(p)


def test_kept_packets_go_to_the_interval_that_held_their_cluster():
    otr = [dict(number=1, type=1, codec="V_MPEGH/ISO/HEVC"), dict(number=3, type=17, codec="S_HDMV/PGS"),
           dict(number=4, type=17, codec="S_TEXT/UTF8")]
    ivs = [dict(pos=1000), dict(pos=2000), dict(pos=3000)]
    recs = [(1000, 3, 5, 10, b"a"), (1500, 3, 6, None, b"b"), (2000, 3, 7, 1, b"c"), (3999, 3, 8, 1, b"d"),
            (4000, 3, 9, 1, b"past B"), (999, 3, 1, 1, b"before A"), (2500, 4, 2, 1, b"codec changed"),
            (2500, 9, 2, 1, b"no such track")]
    keep_, by = sx.kept_subs(otr, ({3: "S_HDMV/PGS", 4: "S_TEXT/ASS", 9: "S_HDMV/PGS"}, recs), ivs, 4000)
    assert keep_ == {3}
    assert by == [[(3, 5, b"a", 10), (3, 6, b"b", None)], [(3, 7, b"c", 1)], [(3, 8, b"d", 1)]]
    assert sx.kept_subs(otr, None, ivs, 4000) == (set(), [[], [], []])


needs_punch = pytest.mark.skipif(not _punch_supported(), reason="filesystem does not support PUNCH_HOLE")


@needs_punch
def test_an_offload_keeps_the_punched_ranges_subtitles_and_a_promote_drops_them(tmp_path):
    e = Env(tmp_path, size=MIB)
    data, starts = make_mkv([1_000_000] * 70)
    with open(e.lib, "wb") as f:
        f.write(data)
    os.utime(e.lib, ns=(MTIME_NS, MTIME_NS))
    e.data, e.sha = data, hashlib.sha256(data).hexdigest()
    e.row["sha256"] = e.sha
    st.upsert(e.db, e.row)
    try:
        r = e.offload()
        assert r.ok, r
        row = st.get(e.db, e.row["id"])
        lo, hi = row["punch_lo"], row["punch_hi"]
        assert lo in starts and hi in starts
        side = subkeep.path_for(e.stub, e.row["id"])
        tracks, recs = subkeep.load(side, lo, hi, e.sha)
        assert tracks == {SUB: "S_HDMV/PGS"}
        assert recs == expected(starts, starts.index(lo), starts.index(hi))
        ev = [x for x in st.events(e.db, e.row["id"]) if x["kind"] == "offload_start"]
        assert ev[-1]["detail"]["subs_kept"]["packets"] == len(recs)
        r = e.promote(FakeReader(data))
        assert r.ok, r
        assert not os.path.exists(side)
    finally:
        e.db.close()


@needs_punch
def test_a_second_tap_that_cannot_open_closes_the_first_and_the_offload_goes_on_without_sidecars(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise OSError("no room for the audio hashes")
    monkeypatch.setattr(subkeep, "HashTap", boom)
    e = Env(tmp_path, size=MIB)
    data, _starts = make_mkv([1_000_000] * 70)
    with open(e.lib, "wb") as f:
        f.write(data)
    os.utime(e.lib, ns=(MTIME_NS, MTIME_NS))
    e.data, e.sha = data, hashlib.sha256(data).hexdigest()
    e.row["sha256"] = e.sha
    st.upsert(e.db, e.row)
    opened = []
    real = subkeep.Tap.__init__
    monkeypatch.setattr(subkeep.Tap, "__init__", lambda self, *a, **k: (real(self, *a, **k), opened.append(self))[0])
    try:
        r = e.offload()
        assert r.ok, r
        assert opened and opened[0].f.closed
        assert not [n for n in os.listdir(os.path.dirname(e.stub)) if n.endswith(".tmp")]
    finally:
        e.db.close()


@needs_punch
def test_a_file_with_audio_and_no_subtitles_offloads_and_keeps_only_the_audio_hashes(tmp_path):
    e = Env(tmp_path, size=MIB)
    data, starts = make_mkv([1_000_000] * 70, subs=False)
    with open(e.lib, "wb") as f:
        f.write(data)
    os.utime(e.lib, ns=(MTIME_NS, MTIME_NS))
    e.data, e.sha = data, hashlib.sha256(data).hexdigest()
    e.row["sha256"] = e.sha
    st.upsert(e.db, e.row)
    try:
        r = e.offload()
        assert r.ok, r
        row = st.get(e.db, e.row["id"])
        assert not os.path.exists(subkeep.path_for(e.stub, e.row["id"]))
        ah = subkeep.ahash_path(e.stub, e.row["id"])
        assert os.path.exists(ah)
        ev = [x for x in st.events(e.db, e.row["id"]) if x["kind"] == "offload_start"]
        assert ev[-1]["detail"]["subs_kept"]["freed"] == row["punch_hi"] - row["punch_lo"] - os.path.getsize(ah)
    finally:
        e.db.close()


@needs_punch
def test_a_file_without_subtitle_tracks_keeps_no_file_and_drops_an_old_one(tmp_path):
    e = Env(tmp_path)
    side = subkeep.path_for(e.stub, e.row["id"])
    os.makedirs(os.path.dirname(side), exist_ok=True)
    with open(side, "wb") as f:
        f.write(b"left by an earlier cycle")
    try:
        assert e.offload().ok
        assert not os.path.exists(side)
    finally:
        e.db.close()


def _pgs_env(tmp_path):
    e = Env(tmp_path, size=MIB)
    data, _starts = make_mkv([1_000_000] * 70)
    with open(e.lib, "wb") as f:
        f.write(data)
    os.utime(e.lib, ns=(MTIME_NS, MTIME_NS))
    e.data, e.sha = data, hashlib.sha256(data).hexdigest()
    e.row["sha256"] = e.sha
    st.upsert(e.db, e.row)
    return e


@needs_punch
def test_a_failed_seam_hash_or_row_write_leaves_no_sidecar(tmp_path, monkeypatch):
    e = _pgs_env(tmp_path)
    side = subkeep.path_for(e.stub, e.row["id"])

    def broken(*a):
        raise ops.OpsError("read error")
    try:
        real_seams = ops.seams_b3
        monkeypatch.setattr(ops, "seams_b3", broken)
        r = e.offload()
        assert not r.ok and "read error" in r.reason
        assert not os.path.exists(side) and st.get(e.db, e.row["id"])["state"] == "whole"
        monkeypatch.setattr(ops, "seams_b3", real_seams)  # not undo(): that drops the conftest env too
        real = st.upsert

        def upsert(db, row):
            if row.get("state") == "offloading":
                raise sqlite3.OperationalError("disk I/O error")
            return real(db, row)
        monkeypatch.setattr(st, "upsert", upsert)
        with pytest.raises(sqlite3.OperationalError):
            e.offload()
        assert not os.path.exists(side)
    finally:
        e.db.close()


def test_scan_feeds_the_tap_every_block_in_order(tmp_path):
    data, starts = make_mkv([300_000] * 12)
    p = str(tmp_path / "a.mkv")
    with open(p, "wb") as f:
        f.write(data)
    side = str(tmp_path / ".subs-x")
    tap = subkeep.Tap(starts[2], starts[9], {SUB: "S_HDMV/PGS"}, side)
    try:
        ops._scan(p, len(data), MIB, MIB, tap=tap)
        assert "error" not in tap.commit(SHA)
    finally:
        tap.close()
    assert subkeep.load(side, starts[2], starts[9], SHA)[1] == expected(starts, 2, 9)


@pytest.mark.parametrize("step", [1, 7, 1000])
def test_an_mp4_keeps_every_byte_beside_the_video_samples_and_gives_them_back(tmp_path, step):
    data = bytes(range(256)) * 4
    lo, hi, spans = 100, 900, [(90, 20), (300, 50), (351, 9), (880, 40)]
    p = str(tmp_path / "keep")
    t = subkeep.KeepTap(lo, hi, spans, p)
    for off in range(0, len(data), step):
        t.feed(off, data[off:off + step])
    assert "error" not in t.commit("ab" * 32)
    k = subkeep.load(p, 120, 880, "ab" * 32)
    assert k.read(120, 300) == data[120:300] and k.read(350, 351) == data[350:351]
    assert k.read(360, 880) == data[360:880]
    with pytest.raises(ValueError):
        k.read(299, 301)  # a video byte
    with pytest.raises(ValueError):
        subkeep.load(p, 50, 880)


def test_covers_subs_reads_only_the_header_and_the_sha(tmp_path):
    data, starts = make_mkv([30_000] * 12)
    keep(tmp_path, data, starts[2], starts[9])  # .subs-x, one subtitle track
    stub = str(tmp_path / "stub.mkv")
    assert subkeep.covers_subs(stub, "x", SHA, 1)
    assert not subkeep.covers_subs(stub, "x", SHA, 2)  # ours has more subtitle tracks than were kept
    assert not subkeep.covers_subs(stub, "x", "cd" * 32, 1)  # kept for another file
    assert not subkeep.covers_subs(stub, "y", SHA, 0)  # nothing kept
    assert not subkeep.covers_subs(None, "x", SHA, 0)
    k = subkeep.KeepTap(0, 4, [], subkeep.path_for(stub, "m"))
    k.feed(0, b"abcd")
    assert "error" not in k.commit(SHA)
    assert subkeep.covers_subs(stub, "m", SHA, 9)  # an MP4 keeps every byte but the video samples


@pytest.mark.parametrize("step", [1, 7, 1000])
def test_an_mp4_punches_audio_samples_whole_and_keeps_only_a_hash_of_each(tmp_path, step):
    from tiering.offload import mp4audio
    data = bytes(range(256)) * 4
    lo, hi = 100, 900
    p = str(tmp_path / "keep")
    t = subkeep.KeepTap(lo, hi, [(300, 50)], p, aud=[(120, 60), (360, 100), (500, 1)])
    for off in range(0, len(data), step):
        t.feed(off, data[off:off + step])
    r = t.commit("ab" * 32)
    assert r["hashed"] == 3
    k = subkeep.load(p, lo, hi, "ab" * 32)
    assert k.hashes == {120: (60, mp4audio.hash8(data[120:180])), 360: (100, mp4audio.hash8(data[360:460])),
                        500: (1, mp4audio.hash8(data[500:501]))}
    assert k.read(180, 300) == data[180:300] and k.read(350, 360) == data[350:360]
    with pytest.raises(ValueError):
        k.read(100, 180)  # an audio sample the rebuild did not give
    got = k.read(100, 180, {120: b"x" * 60})
    assert got == data[100:120] + b"x" * 60
    with pytest.raises(ValueError):
        k.read(100, 180, {120: b"x" * 59})  # not the size the original's sample had
    assert r["bytes"] == 800 - 50 - 161  # only the kept bytes were stored, not the sound


def test_a_header_without_its_range_is_a_damaged_file_and_a_track_over_65535_keeps_nothing(tmp_path):
    p = str(tmp_path / ".subs-h")
    hdr = b'{"v": 1}'
    body = subkeep.MAGIC + struct.pack(">I", len(hdr)) + hdr
    open(p, "wb").write(body)
    with pytest.raises(ValueError, match="damaged header"):  # livestitch catches ValueError: no sidecar, logged
        subkeep.load(p, 0, 1)
    blk = sx.element(sx.SIMPLEBLOCK, sx.enc_size(70000) + struct.pack(">hB", 0, 0) + b"x")
    c = sx.cluster_bytes(0, [blk])
    w = str(tmp_path / ".subs-w")
    tap = subkeep.Tap(0, len(c), {70000: "S_TEXT/UTF8"}, w)
    tap.feed(0, c)
    assert tap.err and tap.commit(SHA) == {"error": tap.err[:200]}
    assert not os.path.exists(w + ".tmp")
