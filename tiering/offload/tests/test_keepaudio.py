"""Kept audio (subkeep): the offload keeps every audio block of the punched range as stored, and a
rebuild writes them back byte for byte, reading one cluster of them at a time."""
import hashlib
import json
import os
import struct
import sys
import tracemalloc
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import blake3  # noqa: E402
import pytest  # noqa: E402
from test_ops import MTIME_NS, Env  # noqa: E402
from test_subkeep import SHA, SUB, make_mkv, needs_punch  # noqa: E402
from tiering.offload import state as st  # noqa: E402
from tiering.offload import stitch as sx  # noqa: E402
from tiering.offload import subkeep  # noqa: E402

AUD = 2


def hdr(rel, flags, tr=AUD):
    return sx.enc_size(tr) + struct.pack(">hB", rel, flags)


def audio_blocks(i):
    """what mkvmerge writes for sound: a plain block, Xiph / EBML / fixed lacing, a BlockGroup with
    its duration, a reference and Opus's DiscardPadding, and a block with odd flag bits"""
    d = bytes([i % 200 + 1])
    xiph = b"\x02\x05\x03" + d * 5 + d * 3 + d * 4  # 3 frames: lace sizes 5, 3, the rest 4
    ebml = b"\x02\x85\xbf" + d * 5 + d * 6 + d * 4  # 3 frames: first 5, then +1 (6), the rest 4
    fixed = b"\x02" + d * 12  # 3 frames of 4
    group = (sx.element(sx.BLOCK, hdr(40, 0x00) + d * 30) + sx.element(sx.BLOCKDUR, sx.uint(20))
             + sx.element(sx.REFBLOCK, b"\x81") + sx.element(0x75A2, struct.pack(">q", 6500)))
    return [sx.element(sx.SIMPLEBLOCK, hdr(10, 0x80) + d * 700),
            sx.element(sx.SIMPLEBLOCK, hdr(20, 0x82) + xiph),
            sx.element(sx.SIMPLEBLOCK, hdr(30, 0x86) + ebml),
            sx.element(sx.SIMPLEBLOCK, hdr(35, 0x84) + fixed),
            sx.element(sx.BLOCKGROUP, group),
            sx.element(sx.SIMPLEBLOCK, hdr(50, 0x89) + d * 9)]


def raw_blocks(cluster, track=AUD):
    """[(flags, block after its flags, bytes after the block in its group or None)] of the cluster's blocks
    of one track: all but the track number and the time relative to the cluster"""
    out = []
    (cp, ce), = [(p, e) for i, p, e in sx.children(cluster) if i == sx.CLUSTER]
    for eid, a, z in sx.children(cluster, cp, ce):
        for e, ps, pe in ([(eid, a, z)] if eid == sx.SIMPLEBLOCK else list(sx.children(cluster, a, z)) if eid == sx.BLOCKGROUP else []):
            if e in (sx.SIMPLEBLOCK, sx.BLOCK):
                tr, p = sx.read_size(cluster, ps)
                if tr == track:
                    out.append((cluster[p + 2], bytes(cluster[p + 3:pe]), bytes(cluster[pe:z]) if eid == sx.BLOCKGROUP else None))
    return out


def keep(tmp_path, data, lo, hi, step=1 << 20, audio=None):
    p = str(tmp_path / ".subs-x")
    tap = subkeep.Tap(lo, hi, {SUB: "S_HDMV/PGS"}, p, {AUD: "A_OPUS"} if audio is None else audio)
    try:
        for off in range(0, len(data), step):
            tap.feed(off, data[off:off + step])
        return p, tap.commit(SHA)
    finally:
        tap.close()


def cluster_at(data, pos):
    _eid, q = sx.read_id(data, pos)
    size, q = sx.read_size(data, q)
    return data[pos:q + size]


@pytest.mark.parametrize("step", [1 << 20, 4099, 7])
def test_laced_blocks_and_block_groups_come_back_byte_for_byte(tmp_path, step):
    data, starts = make_mkv([30_000] * 12, acodec=b"A_OPUS", audio=audio_blocks)
    p, kept = keep(tmp_path, data, starts[2], starts[9], step)
    assert "error" not in kept and kept["tracks"] == 2
    tracks, recs = subkeep.load(p, starts[2], starts[9], SHA)
    assert tracks == {SUB: "S_HDMV/PGS", AUD: "A_OPUS"}
    for i in range(2, 9):
        (span,) = [r[4] for r in recs if r[0] == starts[i] and r[1] == 0]
        span.keep = {AUD}
        got = span.read()
        # written into a cluster that starts elsewhere: the time relative to it changes, nothing else
        new = sx.cluster_bytes(i * 2000 + 7, [sx.block_bytes(tr, t - i * 2000 - 7, True, d, du) for tr, t, d, du in got])
        want = raw_blocks(cluster_at(data, starts[i]))
        assert len(want) == 6 and raw_blocks(new) == want
        assert [x[1] - i * 2000 for x in got] == [10, 20, 30, 35, 40, 50]


def test_load_reads_the_audio_of_one_cluster_at_a_time_not_the_file(tmp_path):
    data, starts = make_mkv([2000] * 40, acodec=b"A_OPUS", audio=lambda i: [sx.block_bytes(AUD, 10, True, bytes([i + 1]) * 400_000)])
    p, kept = keep(tmp_path, data, starts[1], starts[39])
    assert kept["bytes"] > 38 * 400_000
    tracemalloc.start()
    try:
        _tracks, recs = subkeep.load(p, starts[1], starts[39], SHA)
        peak = tracemalloc.get_traced_memory()[1]
        assert peak < 3 << 20  # 15 MB of audio in the file, a 1 MiB read at a time
        spans = [r[4] for r in recs if r[1] == 0]
        assert len(spans) == 38
        spans[5].keep = {AUD}
        tracemalloc.reset_peak()
        (blk,) = spans[5].read()
        assert blk[2] == bytes([7]) * 400_000
        assert tracemalloc.get_traced_memory()[1] < 1 << 20
    finally:
        tracemalloc.stop()


def test_a_version_1_file_of_subtitles_only_still_loads(tmp_path):
    # the bytes an offload wrote before audio was kept: no "audio" in the header, records of position, track, ticks, duration, data
    hd = json.dumps({"v": 1, "lo": 100, "hi": 900, "tracks": {"3": "S_HDMV/PGS"}}).encode()
    body = (subkeep.MAGIC + struct.pack(">I", len(hd)) + hd + struct.pack(">QHqqI", 150, 3, 1234, 40, 3) + b"abc"
            + struct.pack(">QHqqI", 250, 3, 2234, -1, 2) + b"de" + bytes.fromhex(SHA))
    p = tmp_path / ".subs-old"
    p.write_bytes(body + blake3.blake3(body).digest())
    loaded = subkeep.load(str(p), 100, 900, SHA)
    assert loaded == ({3: "S_HDMV/PGS"}, [(150, 3, 1234, 40, b"abc"), (250, 3, 2234, None, b"de")])
    assert sx.kept_subs([dict(number=3, type=17, codec="S_HDMV/PGS")], loaded, [dict(pos=100)], 900)[1] == [
        [(3, 1234, b"abc", 40), (3, 2234, b"de", None)]]
    # and a Tap with no audio still writes version 1
    data, starts = make_mkv([30_000] * 6)
    q, _ = keep(tmp_path, data, starts[1], starts[5], audio={})
    raw = open(q, "rb").read()
    n = len(subkeep.MAGIC)
    assert json.loads(raw[n + 4:n + 4 + struct.unpack(">I", raw[n:n + 4])[0]]) ["v"] == 1


def test_a_block_group_not_led_by_its_block_keeps_nothing(tmp_path):
    odd = sx.element(sx.BLOCKGROUP, sx.element(sx.BLOCKDUR, b"\x14") + sx.element(sx.BLOCK, hdr(5, 0) + b"xx"))
    data, starts = make_mkv([30_000] * 8, acodec=b"A_OPUS", audio=lambda i: [odd] if i == 4 else audio_blocks(i))
    p, kept = keep(tmp_path, data, starts[1], starts[7])
    assert "not led" in kept["error"] and not os.path.exists(p)


def test_kept_audio_goes_to_the_interval_of_its_cluster_and_a_changed_codec_is_dropped():
    otr = [dict(number=1, type=1, codec="V_MPEGH/ISO/HEVC"), dict(number=2, type=2, codec="A_OPUS"),
           dict(number=4, type=2, codec="A_AC3")]
    ivs = [dict(pos=1000), dict(pos=2000)]
    audio = {2: "A_OPUS", 4: "A_AC3"}
    a, b = subkeep.Span("p", 1000, 0, audio), subkeep.Span("p", 2500, 0, audio)
    keep_, by = sx.kept_subs(otr, ({2: "A_OPUS", 4: "A_EAC3"}, [(1000, 0, 0, None, a), (2500, 0, 0, None, b)]), ivs, 4000)
    assert keep_ == {2} and a.keep == b.keep == {2}
    assert [[x[2] for x in iv] for iv in by] == [[a], [b]]


def test_a_kept_block_written_back_keeps_its_flags_and_group_and_a_far_time_refuses():
    s = sx.Stored(b"xyz")
    s.flags, s.group = 0x82, sx.element(sx.BLOCKDUR, b"\x05")
    assert sx.block_bytes(2, 9, True, s, None) == sx.element(
        sx.BLOCKGROUP, sx.element(sx.BLOCK, sx.enc_size(2) + struct.pack(">hB", 9, 0x82) + b"xyz") + s.group)
    s.group = None
    assert sx.block_bytes(2, 9, False, s) == sx.element(sx.SIMPLEBLOCK, sx.enc_size(2) + struct.pack(">hB", 9, 0x82) + b"xyz")
    with pytest.raises(sx.OrigRefuse):
        sx.block_bytes(2, 40000, True, s)


def test_a_rebuilt_gap_holds_the_original_audio_blocks_byte_for_byte(tmp_path):
    """aux_block (a long gap's reader of kept packets) and interval_blob (an interval's cluster), as the
    rebuild runs them with the picture encode left out, for clusters with sound and subtitles"""
    data, starts = make_mkv([30_000] * 12, acodec=b"A_OPUS", audio=audio_blocks)
    p, _ = keep(tmp_path, data, starts[2], starts[9])
    loaded = subkeep.load(p, starts[2], starts[9], SHA)
    otr = [dict(number=1, type=1, codec="V_MPEGH/ISO/HEVC"), dict(number=AUD, type=2, codec="A_OPUS"),
           dict(number=SUB, type=17, codec="S_HDMV/PGS")]
    ivs = [dict(pos=starts[i], t=i * 2000) for i in range(2, 9)]
    keep_, kept_by = sx.kept_subs(otr, loaded, ivs, starts[9])
    assert keep_ == {AUD, SUB}
    S = SimpleNamespace(ivt=[iv["t"] for iv in ivs], end_t=18000, lay={}, tol=2, tk=round, secs=float, edge={}, rmap={},
                        aux_enc=[], kept_by=kept_by)
    for lo, hi in ((0, 7), (0, 3), (3, 7)):  # one block, or two that meet
        by = sx.aux_block(S, lo, hi)
        for k, i in enumerate(range(2 + lo, 2 + hi)):
            blob, _blocks = sx.interval_blob(i * 2000, 1, [], by[k], 1 << 20)
            got = raw_blocks(blob)
            assert got == raw_blocks(cluster_at(data, starts[i])) and len(got) == 6


def test_the_gate_asks_for_no_encoder_of_a_kept_audio_track(tmp_path):
    data, _ = make_mkv([30_000] * 8, acodec=b"A_VORBIS")
    p = tmp_path / "v.mkv"
    p.write_bytes(data)
    assert "no encoder for audio A_VORBIS" in (sx.rebuild_blockers(str(p)) or "")
    assert "audio" not in (sx.rebuild_blockers(str(p), kept_audio=True) or "")
    assert sx.audio_blocker([dict(type=2, codec="A_TRUEHD"), dict(type=17, codec="S_HDMV/PGS")]) is None


def _env(tmp_path, **kw):
    tmp_path.mkdir()
    e = Env(tmp_path, size=1 << 20)
    data, _starts = make_mkv([1_000_000] * 70, **kw)
    with open(e.lib, "wb") as f:
        f.write(data)
    os.utime(e.lib, ns=(MTIME_NS, MTIME_NS))
    e.data, e.sha = data, hashlib.sha256(data).hexdigest()
    e.row["sha256"] = e.sha
    st.upsert(e.db, e.row)
    return e


@needs_punch
def test_a_file_whose_audio_could_not_be_kept_stays_local_only_when_no_encoder_makes_it(tmp_path):
    unknown = sx.enc_id(sx.CLUSTER) + b"\x01\xff\xff\xff\xff\xff\xff\xff" + sx.element(sx.TIMESTAMP, sx.uint(1))
    bad = {"extra_cluster": (25, unknown)}  # inside the punched range: the tap takes nothing
    e = _env(tmp_path / "a", acodec=b"A_VORBIS", **bad)
    try:
        r = e.offload()
        assert not r.ok and "A_VORBIS" in r.reason and "not kept" in r.reason
        assert not os.path.exists(subkeep.path_for(e.stub, e.row["id"]))
    finally:
        e.db.close()
    e = _env(tmp_path / "b", acodec=b"A_AC3", **bad)
    try:
        assert e.offload().ok  # a rebuild can encode it
    finally:
        e.db.close()


@needs_punch
def test_a_row_whose_net_freed_is_under_the_minimum_stays_local_and_a_normal_row_reports_net_freed(tmp_path, monkeypatch):
    from tiering.offload import ops
    monkeypatch.setattr(ops, "MIN_FREED_FRAC", 0.5)  # the gate itself; a tiny fixture cannot reach the real 90% cheaply
    big = lambda i: [sx.block_bytes(AUD, 10, True, b"a" * 3_000_000)]  # noqa: E731  # audio 3x the picture
    e = _env(tmp_path / "a", audio=big)
    try:
        r = e.offload()
        assert not r.ok and "side file" in r.reason and "frees only" in r.reason
        assert not os.path.exists(subkeep.path_for(e.stub, e.row["id"]))
        assert st.get(e.db, e.row["id"])["state"] == "whole"
    finally:
        e.db.close()
    e = _env(tmp_path / "b")
    try:
        assert e.offload().ok
        ev = [x for x in st.events(e.db, e.row["id"]) if x["kind"] == "offload_start"][-1]["detail"]
        row = st.get(e.db, e.row["id"])
        side = os.path.getsize(subkeep.path_for(e.stub, e.row["id"]))
        assert ev["freed"] == row["punch_hi"] - row["punch_lo"] - side
    finally:
        e.db.close()


@needs_punch
def test_a_file_with_no_keyframe_cut_and_audio_no_encoder_makes_stays_local(tmp_path, monkeypatch):
    from tiering.offload import ops
    monkeypatch.setattr(ops, "seam_cut", lambda *a: None)  # nothing would be kept
    e = _env(tmp_path / "a", acodec=b"A_VORBIS")
    try:
        r = e.offload()
        assert not r.ok and "A_VORBIS" in r.reason
    finally:
        e.db.close()
    e = _env(tmp_path / "b", acodec=b"A_AC3")
    try:
        assert e.offload().ok  # a rebuild can encode it
    finally:
        e.db.close()


def test_a_live_rebuild_without_its_kept_audio_refuses_and_a_short_gap_of_much_audio_is_built_as_a_long_one():
    otr = [dict(number=1, type=1, codec="V_MPEGH/ISO/HEVC"), dict(number=2, type=2, codec="A_VORBIS"),
           dict(number=3, type=2, codec="A_AC3")]
    live, cli = SimpleNamespace(at=5), SimpleNamespace()
    assert "A_VORBIS" in sx.unkept_audio(live, otr, set())
    assert sx.unkept_audio(live, otr, {2}) is None and sx.unkept_audio(cli, otr, set()) is None
    sp = subkeep.Span("p", 0, 10, {2: "A_VORBIS"})
    sp.end = 10 + sx.AUX_KEPT_MAX + 1
    assert sx.kept_audio_bytes([[], [(0, 0, sp, None), (5, 1, b"sub", 9)]]) == sx.AUX_KEPT_MAX + 1
