"""Codec units of audio blocks, their recorded hashes at offload, and the rebuild's check of a donor against them."""
import hashlib
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from test_subkeep import SHA, make_mkv  # noqa: E402
from tiering.offload import audunits, subkeep  # noqa: E402
from tiering.offload import stitch as sx  # noqa: E402


def ac3(n, fscod=0, code=0):
    size = 2 * audunits._AC3_WORDS[fscod][code]
    return (b"\x0b\x77\0\0" + bytes([fscod << 6 | code]) + bytes([n]) * (size - 5))


def eac3(n, size=40, strm=0):
    w = size // 2 - 1
    return b"\x0b\x77" + bytes([strm << 6 | w >> 8, w & 255]) + bytes([n]) * (size - 4)


def dts(n, size=60, ext=b""):
    v = (size - 1) << (48 - 28)  # fsize in bits 14..27 of the six bytes after the sync
    return audunits.DTS_SYNC + v.to_bytes(6, "big") + bytes([n]) * (size - 10) + ext


def test_ac3_frames_are_cut_by_their_size_code():
    a, b = ac3(1), ac3(2, 2, 36)
    assert audunits.split("A_AC3", a + b) == [a, b]
    assert audunits.split("A_AC3", a + b[:-1]) == [a + b[:-1]]  # sizes that do not tile the block: the block is the unit


def test_eac3_frames_split_independent_from_dependent():
    a, d = eac3(1, 40), eac3(2, 24, strm=1)
    assert audunits.split("A_EAC3", a + d) == [a, d]


def test_dts_core_frames_keep_their_extension_with_them():
    a, b = dts(1, 60, b"\x64\x58\x20\x25ext"), dts(2)
    assert audunits.split("A_DTS", a + b) == [a, b]


def truehd(words, fill=3):
    return bytes([words >> 8 & 0xF, words & 0xFF, 0, 0]) + bytes([fill]) * (words * 2 - 4)


def dts_hd(n, ext, fill=4):
    """core frame of n bytes and one DTS-HD extension substream of ext bytes: 8 user bits, 2 index, size type 0, an 8-bit header size, a 16-bit frame size"""
    v = 8 << 29 | (ext - 1) << 13
    return dts(fill, n) + audunits.DTS_EXT_SYNC + v.to_bytes(6, "big") + bytes(ext - 10)


def test_truehd_access_units_are_cut_by_their_length_and_regroup_across_blocks():
    us = [truehd(40 + i, i) for i in range(5)]
    assert audunits.split("A_TRUEHD", b"".join(us)) == us
    assert audunits.split("A_TRUEHD", b"".join(us[2:])) == us[2:]
    assert audunits.split("A_TRUEHD", truehd(40)[:-2]) == [truehd(40)[:-2]]  # cut short: the block is the unit


def test_dts_hd_unit_is_core_plus_extension_by_sizes_even_when_the_extension_holds_a_core_sync():
    a = dts_hd(512, 300)
    a = a[:600] + audunits.DTS_SYNC + a[604:]  # a stray core sync inside the extension
    b = dts_hd(512, 200, 5)
    assert [len(u) for u in audunits.split("A_DTS", a + b)] == [812, 712]


@pytest.mark.parametrize("lace", [0x02, 0x04, 0x06])
def test_a_laced_block_gives_the_hashes_of_its_frames(lace):
    f = [ac3(1), ac3(1), ac3(1)]  # three frames of one size: every lacing holds them
    n = len(f[0])
    sizes = {0x02: bytes([255] * (n // 255) + [n % 255]) * 2,
             0x04: b"",
             0x06: struct.pack(">H", 0x4000 | n) + b"\xbf"}[lace]
    data = bytes([2]) + sizes + b"".join(f)
    assert audunits.unlace(data, lace) == f
    assert audunits.unit_hashes("A_AC3", data, lace) == b"".join(hashlib.sha1(x).digest()[:audunits.HASH_LEN] for x in f)


def h(*units):
    return [hashlib.sha1(u).digest()[:5] for u in units]


def test_units_blocker_wants_the_originals_units_in_one_run_less_the_edges():
    us = [ac3(i) for i in range(40)]
    want = h(*us)
    pk = lambda frames: [(0.0, True, f, None) for f in frames]  # noqa: E731
    big = us[:5] + us[:]  # the donor repeats nothing: a longer read still holds the run
    assert sx.units_blocker(want, "A_AC3", pk(big)) is None
    # a donor grouping the same units differently (all in one block) is the same audio
    assert sx.units_blocker(want, "A_AC3", pk([b"".join(us)])) is None
    # one different unit inside the run, or one at the very edge (not checked)
    bad = list(us)
    bad[20] = ac3(99)
    assert "not the original's" in sx.units_blocker(want, "A_AC3", pk(bad))
    edge = list(us)
    edge[1] = ac3(98)
    assert sx.units_blocker(want, "A_AC3", pk(edge)) is None
    assert sx.units_blocker(None, "A_AC3", pk(us)) is None
    assert "only" in sx.units_blocker(want[:5], "A_AC3", pk(us))


def test_the_offload_records_unit_hashes_of_audio_clusters_in_the_range(tmp_path):
    data, starts = make_mkv([30_000] * 12)
    p = str(tmp_path / ".ahash-x")
    tap = subkeep.HashTap(starts[2], starts[9], {2: "A_AC3"}, p)
    try:
        for off in range(0, len(data), 4099):
            tap.feed(off, data[off:off + 4099])
        kept = tap.commit(SHA)
    finally:
        tap.close()
    assert kept["packets"] == 7 and kept["bytes"] == 7 * audunits.HASH_LEN  # make_mkv: one 700-byte block per cluster
    tr, rec = subkeep.load(p, starts[3], starts[8], SHA)
    assert tr == {2: "A_AC3"} and [r[0] for r in rec] == starts[3:8]
    want = sx.kept_units((tr, rec), 2, starts[3], starts[8])
    assert want == h(b"a" * 700) * 5
    assert sx.kept_units((tr, rec), 3, starts[3], starts[8]) is None
    assert not os.path.exists(p + ".tmp")


def _tk(s):
    return round(s * 1000)


def _sec(t):
    return t / 1000


def test_frame_copy_stamps_donor_frames_on_the_originals_grid_and_starts_on_a_sync_point():
    per = 0.032
    pre = [(i * per, 1, b"", per) for i in range(10)]
    # the donor sits 5 ms late; its frames 0-1 are dependent-first (no sync), the gap starts at 1.0 s
    donor = [(i * per + 0.005 + 1.0, 1, eac3(i, strm=1 if i < 2 else 0), per) for i in range(40)]
    donor = [(t - 0.0, k, d, du) for t, k, d, du in donor]
    g0 = pre[-1][0]
    lo = g0 + 30 * per
    out, err, d = sx.frame_copy(pre, donor, 1.0, lo, lo + 0.5, "A_EAC3", _tk, _sec)
    assert abs(d - per) < 1e-9 and err <= per / 2
    assert out[0][1][0:2] == b"\x0b\x77" and (out[0][1][2] >> 6) != 1
    assert all(abs((g - g0) / per - round((g - g0) / per)) < 0.05 for g, _d, _du in out)
    with pytest.raises(sx.ToolError):
        sx.frame_copy(pre[:3], donor, 1.0, lo, lo + 0.5, "A_EAC3", _tk, _sec)


def test_frame_sync_per_codec_and_donor_must_match_the_original_stream():
    assert sx.frame_sync("A_TRUEHD", b"\0\0\0\0" + sx.TRUEHD_MAJOR + b"x")
    assert not sx.frame_sync("A_TRUEHD", b"\0" * 12)
    assert sx.frame_sync("A_DTS", audunits.DTS_SYNC + b"x")
    assert not sx.frame_sync("A_EAC3", eac3(0, strm=1))
    t = {"codec": "A_TRUEHD", "private": b""}
    p = {"codec_name": "truehd", "profile": "Dolby TrueHD + Dolby Atmos", "channels": 8, "channel_layout": "7.1", "sample_rate": "48000"}
    assert sx.frame_donor_ok(t, dict(t), p, dict(p))
    assert not sx.frame_donor_ok(t, dict(t), p, dict(p, profile="Dolby TrueHD"))
    assert not sx.frame_donor_ok(t, dict(t, private=b"x"), p, dict(p))


def test_frame_copy_truehd_units_that_share_a_millisecond_stamp_keep_their_count():
    unit = b"\0" * 4 + sx.TRUEHD_MAJOR + b"x" * 8
    plain = b"\0" * 12
    pre = [(round(i / 1.2) / 1000, 1, b"", None) for i in range(200)]
    donor = [(round(i / 1.2) / 1000 + 1.0, 1, unit if i % 128 == 0 else plain, None) for i in range(1200)]
    lo = pre[-1][0] + 0.2
    out, err, d = sx.frame_copy(pre, donor, 1.0, lo, lo + 0.5, "A_TRUEHD", _tk, _sec)
    assert len(out) in range(int(0.5 * 1200) - 130, int(0.5 * 1200) + 2) and out[0][1] == unit and err <= 0.001 + 1e-6
