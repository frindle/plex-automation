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


def test_an_ebml_lace_size_that_starts_with_a_zero_byte_is_a_bad_block_not_an_endless_loop():
    with pytest.raises(ValueError):
        audunits.unlace(bytes([1, 0]) + ac3(1) * 2, 0x06)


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
    donor = [(i * per + 0.005 + 1.0, 1, eac3(i, strm=1 if i < 2 else 0), per) for i in range(60)]
    donor = [(t - 0.0, k, d, du) for t, k, d, du in donor]
    g0 = pre[-1][0]
    lo = g0 + 30 * per
    out, err, d = sx.frame_copy(pre, donor, 1.0, lo, lo + 0.5, "A_EAC3", _tk, _sec)
    assert abs(d - per) < 1e-9 and err <= per / 2
    assert out[0][1][0:2] == b"\x0b\x77" and (out[0][1][2] >> 6) != 1
    assert all(abs((g - g0) / per - round((g - g0) / per)) < 0.05 for g, _d, _du in out)
    with pytest.raises(sx.ToolError):
        sx.frame_copy(pre[:3], donor, 1.0, lo, lo + 0.5, "A_EAC3", _tk, _sec)


def _laced(pk, sizes=(8, 8, 5)):
    """the packets as mkvmerge writes them: up to 8 frames in one block (Xiph lacing), fewer where a cluster ends"""
    out, i, k = [], 0, 0
    while i < len(pk):
        grp = pk[i:i + sizes[k % len(sizes)]]
        i, k = i + len(grp), k + 1
        head = bytes([len(grp) - 1]) + b"".join(b"\xff" * (len(x[2]) // 255) + bytes([len(x[2]) % 255]) for x in grp[:-1])
        data = sx.Laced(head + b"".join(x[2] for x in grp))
        data.lace = 0x02
        out.append((grp[0][0], 1, data, None))
    return out


@pytest.mark.parametrize("lace_pre,lace_donor", [(True, False), (False, True), (True, True)])
@pytest.mark.parametrize("codec,per,make", [("A_DTS", 512 / 48000, dts), ("A_EAC3", 0.032, eac3)])
def test_frame_copy_takes_laced_blocks_apart(codec, per, make, lace_pre, lace_donor):
    """4387, 4420: a block of 8 frames read as one gave a period 7 times too long, or a donor without a sync word"""
    ms = lambda x: round(x * 1000) / 1000  # noqa: E731
    pre = [(ms(i * per), 1, make(i % 250), None) for i in range(200)]
    donor = [(ms(i * per + 2.003), 1, make(i % 250), None) for i in range(150, 900)]
    lo, hi = ms(200 * per), ms(800 * per)
    plain, _e, _d = sx.frame_copy(pre, donor, 2.0, lo, hi, codec, _tk, _sec, rate=48000)
    out, _e, d = sx.frame_copy(_laced(pre) if lace_pre else pre, _laced(donor) if lace_donor else donor, 2.0, lo, hi, codec, _tk, _sec, rate=48000)
    assert d == pytest.approx(per) and len(out) == 600
    assert [x[1] for x in out] == [x[1] for x in plain] == [make(i % 250) for i in range(200, 800)]
    assert max(abs(a[0] - b[0]) for a, b in zip(out, plain)) < 0.0015
    assert not any(getattr(x[1], "lace", 0) for x in out)


def test_frame_copy_refuses_a_laced_block_it_cannot_read():
    bad = sx.Laced(bytes([7, 255, 255]))
    bad.lace = 0x02
    with pytest.raises(sx.ToolError, match="cannot be read"):
        sx.frame_copy([(0.0, 1, bad, None)], [], 0.0, 1.0, 2.0, "A_DTS", _tk, _sec, rate=48000)


def test_frame_copy_dts_on_whole_ms_stamps_takes_one_frame_per_grid_step():
    """lab 2891: 10.67 ms DTS frames on whole-ms stamps, a donor nearly half a frame off; each frame to its nearest step put two on one"""
    per = 512 / 48000
    ms = lambda x: round(x * 1000) / 1000  # noqa: E731
    pre = [(ms(i * per), 1, dts(i % 250), None) for i in range(300)]
    lo, hi = ms(300 * per), ms(5900 * per)
    # 4.6 ms off: under half a frame (5.33) once stamps round, so the nearest frame is still the right one
    donor = [(ms(i * per + 0.0046 + 2.0), 1, dts(i % 250), None) for i in range(250, 5950)]
    out, err, d = sx.frame_copy(pre, donor, 2.0, lo, hi, "A_DTS", _tk, _sec, rate=48000)
    assert d == per and len(out) == 5600 and err <= per / 2 + 0.001
    assert [round((g - 299 * per) / per) for g, _d, _du in out] == list(range(1, 5601))
    assert out[0][1] == donor[50][2]  # the frame for 300 * per, not one 5.2 ms early or late
    with pytest.raises(sx.ToolError, match="end before"):
        sx.frame_copy(pre, donor[:3000], 2.0, lo, hi, "A_DTS", _tk, _sec, rate=48000)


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


def _thd(i, sync, tag=b"x"):
    """a synthetic TrueHD unit: header (length, timing = 40 samples a unit), major sync or not, a tag"""
    return b"\x00\x06" + ((i * 40) % 65536).to_bytes(2, "big") + (sx.TRUEHD_MAJOR if sync else b"\0\0\0\0") + tag * 4


def _thd_case(n_lost=300, lead=50, trail=70, donor_shift=0):
    """the original has units 0..199 before the gap, n_lost lost, then units from its sync `trail` units after B on;
    the donor has the same stream (other bytes) with major syncs every 128 units, off by `donor_shift` units"""
    ms = lambda i: round(i / 1.2) / 1000  # noqa: E731
    first_b = 200 + n_lost
    pre = [(ms(i), 1, _thd(i, i % 128 == 0), None) for i in range(200)]
    post = [(ms(i), 1, _thd(i, i == first_b + trail), None) for i in range(first_b, first_b + trail + 1)]
    donor = [(ms(i + donor_shift) + 1.0, 1, _thd(i, i % 128 == lead % 128, b"d"), None) for i in range(0, 900)]
    return pre, post, donor, first_b + trail


def test_frame_copy_truehd_run_starts_on_the_donors_sync_before_the_gap_and_ends_on_the_originals_sync():
    pre, post, donor, sync_at = _thd_case()
    out, err, d = sx.frame_copy(pre, donor, 1.0, 0, 0, "A_TRUEHD", _tk, _sec, post)
    k = sum(1 for g, _d, _du in out if g <= pre[-1][0] + 1e-9)
    assert sx.frame_sync("A_TRUEHD", out[0][1]) and err <= 0.001 + 1e-6
    assert k == 200 - 178  # the donor's sync before the gap is its unit 178
    # whole units from the donor's sync to the one before the original's: no hole, no overlap
    assert [int.from_bytes(x[1][2:4], "big") for x in out] == [(i * 40) % 65536 for i in range(200 - k, sync_at)]
    assert abs(out[-1][0] + d - (post[-1][0])) < 0.0011


def test_frame_copy_truehd_unit_count_follows_the_input_timing_when_stamps_are_a_unit_off():
    pre, post, donor, sync_at = _thd_case()
    # the original's first unit at B is stamped a unit late: the stamps say 301 units lost, the timing says 300
    post = [(t + (1 / 1200 if i == 0 else 0), k, dd, du) for i, (t, k, dd, du) in enumerate(post)]
    out, _e, _d = sx.frame_copy(pre, donor, 1.0, 0, 0, "A_TRUEHD", _tk, _sec, post)
    assert int.from_bytes(out[-1][1][2:4], "big") == ((sync_at - 1) * 40) % 65536


def test_frame_copy_truehd_refuses_without_a_sync_after_the_gap_or_a_donor_sync_before_it():
    pre, post, donor, _s = _thd_case()
    with pytest.raises(sx.ToolError):
        sx.frame_copy(pre, donor, 1.0, 0, 0, "A_TRUEHD", _tk, _sec, post[:-1])
    with pytest.raises(sx.ToolError):
        sx.frame_copy(pre, [x for x in donor if x[2][4:8] != sx.TRUEHD_MAJOR], 1.0, 0, 0, "A_TRUEHD", _tk, _sec, post)
    with pytest.raises(sx.ToolError):
        sx.frame_copy(pre, donor[:300], 1.0, 0, 0, "A_TRUEHD", _tk, _sec, post)


def test_frame_copy_truehd_on_real_units_reads_the_input_timing_and_the_syncs(tmp_path):
    import shutil
    import subprocess
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    raw = tmp_path / "a.thd"
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-f", "lavfi", "-i", "sine=f=440:d=4:r=48000",
                        "-c:a", "truehd", "-strict", "-2", "-f", "truehd", str(raw)], capture_output=True)
    if r.returncode:
        pytest.skip("no truehd encoder: %s" % r.stderr[-200:])
    b, units, p = raw.read_bytes(), [], 0
    while p + 4 <= len(b):
        n = (int.from_bytes(b[p:p + 2], "big") & 0xFFF) * 2
        if n < 4:
            break
        units.append(b[p:p + n])
        p += n
    sync = [i for i, u in enumerate(units) if sx.frame_sync("A_TRUEHD", u)]
    assert len(units) > 3000 and sync[0] == 0 and len(sync) > 3
    ms = lambda i: round(i / 1.2) / 1000  # noqa: E731
    pre = [(ms(i), 1, units[i], None) for i in range(1000)]
    first_b = 1000 + 500
    end = next(i for i in sync if i > first_b)
    post = [(ms(i), 1, units[i], None) for i in range(first_b, end + 1)]
    donor = [(ms(i) + 1.0, 1, units[i], None) for i in range(len(units))]
    out, _e, _d = sx.frame_copy(pre, donor, 1.0, 0, 0, "A_TRUEHD", _tk, _sec, post)
    k = sum(1 for g, _x, _y in out if g <= pre[-1][0] + 1e-9)
    assert [x[1] for x in out] == units[1000 - k:end] and sx.frame_sync("A_TRUEHD", out[0][1])
