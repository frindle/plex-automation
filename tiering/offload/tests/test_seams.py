"""Cue-aligned punch: for Matroska the offload punches only from the first video cue cluster
after the head to the last one before the tail, so a lost middle can be rebuilt from another
release on cluster starts (stitch.py)."""
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import blake3  # noqa: E402
import pytest  # noqa: E402
from tiering.offload import ops  # noqa: E402
from tiering.offload import stitch as sx  # noqa: E402

MIB = 1 << 20


def make_mkv(path, payloads):
    """a Matroska file with one cluster per payload (a video keyframe of that many bytes),
    a cue for each cluster, Cues after the last cluster; returns the absolute cluster starts"""
    ebml = sx.element(sx.EBML_HDR, sx.element(0x4282, b"matroska"))
    info = sx.element(sx.INFO, sx.element(sx.TSCALE, sx.uint(1000000))
                      + sx.element(sx.DURATION, struct.pack(">d", 2000.0 * len(payloads))))
    track = sx.element(sx.TRACKENTRY, sx.element(sx.TRACKNUMBER, sx.uint(1))
                       + sx.element(sx.TRACKTYPE, sx.uint(1)) + sx.element(sx.CODECID, b"V_MPEGH/ISO/HEVC"))
    tracks = sx.element(sx.TRACKS, track)
    clusters = [sx.cluster_bytes(i * 2000, [sx.block_bytes(1, 0, True, bytes([i % 251 + 1]) * n)])
                for i, n in enumerate(payloads)]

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
        for i, r in enumerate(rel)))
    seg = seekhead(pos_info, pos_tracks, cur) + info + tracks + b"".join(clusters) + cues
    with open(path, "wb") as f:
        f.write(ebml + sx.enc_id(sx.SEGMENT) + sx.enc_size(len(seg), 8) + seg)
    seg0 = len(ebml) + 4 + 8
    return [seg0 + r for r in rel]


def test_cut_is_the_first_and_last_cue_inside_the_middle(tmp_path):
    p = str(tmp_path / "a.mkv")
    starts = make_mkv(p, [100_000] * 20)
    size = os.path.getsize(p)
    head = starts[3] + 5000            # inside cluster 3
    tail = size - (starts[16] + 7000)  # the middle ends inside cluster 16
    assert ops.seam_cut(p, size, head, tail) == (starts[4], starts[16])


def test_a_cue_exactly_at_the_head_is_the_cut(tmp_path):
    p = str(tmp_path / "a.mkv")
    starts = make_mkv(p, [100_000] * 20)
    size = os.path.getsize(p)
    assert ops.seam_cut(p, size, starts[2], size - starts[18]) == (starts[2], starts[18])


def test_no_cut_for_a_file_that_is_not_matroska(tmp_path):
    p = str(tmp_path / "r.mkv")
    with open(p, "wb") as f:
        f.write(os.urandom(4 * MIB))
    assert ops.seam_cut(p, 4 * MIB, MIB, MIB) is None


def test_no_cut_when_it_would_punch_less_than_half_the_middle(tmp_path):
    # the middle starts inside one huge cluster and ends inside another: the cues inside it
    # are a few small clusters, so the cut would free a sliver of it
    p = str(tmp_path / "a.mkv")
    starts = make_mkv(p, [10_000, 2_000_000, 10_000, 10_000, 2_000_000])
    size = os.path.getsize(p)
    head, mid_end = starts[1] + 100, starts[4] + 1_900_000
    assert ops.seam_cut(p, size, head, size - mid_end) is None
    # one cue inside the middle is no cut either
    assert ops.seam_cut(p, size, starts[3] + 100, size - (starts[4] + 100)) is None


def test_punch_range_falls_back_to_the_whole_middle():
    row = {"head_len": 10, "tail_len": 20, "size": 100}
    assert ops.punch_range(row) == (10, 80)
    assert ops.punch_range({**row, "punch_lo": 15, "punch_hi": 70}) == (15, 70)


def test_punch_released_counts_the_seams_as_kept():
    size, head, tail = 1000 * MIB, 200 * MIB, 33 * MIB
    lo, hi = head + 3 * MIB, size - tail - 2 * MIB
    kept = size - (hi - lo)
    assert ops._punch_released(kept, size, head, tail, lo, hi)
    assert ops._punch_released(kept + ops.PUNCH_SLACK, size, head, tail, lo, hi)
    assert not ops._punch_released(kept + ops.PUNCH_SLACK + 1, size, head, tail, lo, hi)
    # the old count (head and tail only) would call a correct cut punch a failure
    assert not ops._punch_released(kept + ops.PUNCH_SLACK, size, head, tail)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="hole punching is Linux only")
def test_punch_keeps_both_seams_and_frees_the_cut(tmp_path):
    p = str(tmp_path / "a.mkv")
    starts = make_mkv(p, [512 * 1024] * 24)
    size = os.path.getsize(p)
    head, tail = starts[2] + 4096 * 3, size - (starts[21] + 4096 * 5)
    lo, hi = ops.seam_cut(p, size, head, tail)
    with open(p, "rb") as f:
        before = f.read()
    s = os.stat(p)
    cur = {"id": "x", "nzb_path": "n", "size": size, "head_len": head, "tail_len": tail, "punch_lo": lo, "punch_hi": hi,
           "dev": s.st_dev, "ino": s.st_ino, "mtime_ns": s.st_mtime_ns,
           "head_b3": blake3.blake3(before[:head]).hexdigest(),
           "tail_b3": blake3.blake3(before[size - tail:]).hexdigest(),
           "seams_b3": ops.seams_b3(p, size, head, tail, lo, hi)}
    assert ops._punch_and_verify(None, "x", cur, p) == ""
    with open(p, "rb") as f:
        after = f.read()
    assert after[:lo] == before[:lo] and after[hi:] == before[hi:]
    assert after[lo:hi] == bytes(hi - lo)
    assert os.stat(p).st_blocks * 512 <= size - (hi - lo) + MIB
