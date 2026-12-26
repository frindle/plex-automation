"""A stretch of a TrueHD track made from any donor: encoded in the original's layout, cut to whole units on the original's grid,
re-timed to continue it, ending on the original's next major sync, at the first significant bits that fit the room.
The plan's closures need a whole mkv and the GPU; these tests run the same steps on the same module functions."""
import array
import base64
import json
import math
import os
import pathlib
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))
import pytest  # noqa: E402

from tiering.offload import stitch  # noqa: E402

D = 1 / 1200
CH = {"5.1": 6, "stereo": 2}
DONORS = {"ac3": ("ac3", 6, []), "eac3": ("eac3", 6, []), "dts": ("dca", 6, ["-strict", "-2"]), "aac": ("aac", 2, []),
          "truehd-stereo": ("truehd", 2, ["-strict", "-2"])}


def ff(*a):
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-vn", *a], capture_output=True)
    if r.returncode:
        pytest.skip("ffmpeg cannot do this here: %s" % r.stderr[:200].decode(errors="replace"))
    return r.stdout


def noise(seed, ch, secs):
    pan = "pan=5.1|FL=c0|FR=c0|FC=c0|LFE=c0|BL=c0|BR=c0" if ch == 6 else "pan=stereo|FL=c0|FR=c0"
    return ["-f", "lavfi", "-i", "anoisesrc=r=48000:d=%s:a=0.2:c=pink:seed=%d,%s" % (secs, seed, pan)]


def mkv_units(path):
    m, pk = stitch.read_stream(str(path))
    m.f.close()
    return [x[3] for x in pk]


def original(tmp, name, layout, secs, seed=1):
    p = tmp / (name + ".mka")
    ff(*noise(seed, CH[layout], secs), "-af", "aformat=sample_fmts=s32", "-c:a", "truehd", "-strict", "-2", str(p))
    return mkv_units(p)


def donor(tmp, kind, secs, seed=2):
    codec, ch, extra = DONORS[kind]
    p = tmp / ("d_" + kind + ".mka")
    ff(*noise(seed, ch, secs), "-c:a", codec, *extra, str(p))
    return p


def stretch(src, ss, n, ch, bits, dch):
    """what thd_make does: n units from donor `src` at ss seconds, in `ch` channels, at `bits`, from a major sync"""
    out = os.path.join(os.path.dirname(str(src)), "enc.mka")
    af = ",".join(x for x in (stitch.donor_filter(ch, dch, 0), stitch.thd_quant(bits, ch, 48000)) if x)
    ff("-ss", "%.6f" % ss, "-t", "%.6f" % ((n + 2) * D), "-i", str(src), "-map", "0:a:0", "-vn", "-c:a", "truehd", "-strict", "-2",
       "-af", af, out)
    return stitch.thd_whole(mkv_units(out), n)


def major(u):
    return u[4:8] == stitch.TRUEHD_MAJOR


def join(orig, a, b, run):
    """the original's units a..b-1 replaced by `run`, each re-timed to follow unit a-1 at the original's own step"""
    tm = [stitch.truehd_timing(x) for x in orig[max(0, a - 9):a]]
    pre = [(0, 0, x, None) for x in orig[max(0, a - 9):a]]
    post = [(b * D, 0, orig[b], None)]
    n_b, tmf, _om = stitch.truehd_grid(pre, post, (a - 1) * D, D)
    assert n_b == b - a + 1 and tmf(0) == tm[-1]
    return orig[:a] + [stitch.truehd_retime(x, tmf(1 + i)) for i, x in enumerate(run)] + orig[b:]


def pcm(tmp, us, ch):
    f = tmp / "j.thd"
    f.write_bytes(b"".join(us))
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(f), "-f", "s16le", "-"], capture_output=True)
    a = array.array("h")
    a.frombytes(r.stdout[:len(r.stdout) // 2 * 2])
    return [x.decode() for x in r.stderr.splitlines() if x.strip()], a


def db(a):
    return 10 * math.log10(max(sum(x * x for x in a) / max(len(a), 1), 1.0))


def next_major(orig, i):
    return next(j for j in range(i + 1, len(orig)) if major(orig[j]))


def parity_ok(x):
    """the header's first nibble makes the nibbles of the header and the substream directory (2 bytes each, 1 to 4 substreams) XOR to 0xF"""
    for k in range(1, 5):
        n = 0
        for byte in x[:4 + 2 * k]:
            n ^= byte >> 4 ^ byte & 15
        if n == 15:
            return True
    return False


def check(tmp, orig, joined, ch, a, b, level_ref=None):
    tm = [stitch.truehd_timing(x) for x in joined]
    assert all((y - x) % 65536 == 40 for x, y in zip(tm, tm[1:]))  # no gap, no overlap at either join
    assert len(joined) == len(orig) and major(joined[a]) and major(joined[b])
    for x in joined:
        assert (major(x) or parity_ok(x)) and (int.from_bytes(x[:2], "big") & 0xFFF) * 2 == len(x)
    errs, a_pcm = pcm(tmp, joined, ch)
    assert errs == []
    assert abs(len(a_pcm) // ch - len(orig) * 40) <= 80
    # ffmpeg only warns (not errors) at a join about its running check byte, so the original's own samples on both sides are what pin it
    o_pcm = pcm(tmp, orig, ch)[1]
    assert a_pcm[:a * 40 * ch] == o_pcm[:a * 40 * ch] and a_pcm[(b + 16) * 40 * ch:] == o_pcm[(b + 16) * 40 * ch:]
    if level_ref is not None:  # the stretch plays as loud as the donor's window
        seg = a_pcm[a * 40 * ch + 4000 * ch:(b - 1) * 40 * ch]
        assert abs(db(seg) - level_ref) < 1.0


def donor_level(tmp, src, ss, secs, ch):
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", str(ss), "-t", str(secs), "-i", str(src), "-map", "0:a:0",
                        "-af", stitch.donor_filter(ch, DONORS_CH(src), 0) or "anull", "-ac", str(ch), "-f", "s16le", "-"],
                       capture_output=True)
    x = array.array("h")
    x.frombytes(r.stdout[:len(r.stdout) // 2 * 2])
    return db(x)


def DONORS_CH(src):
    return next(c for k, (_c, c, _e) in DONORS.items() if os.path.basename(str(src)) == "d_%s.mka" % k)


@pytest.mark.parametrize("kind", list(DONORS))
@pytest.mark.parametrize("layout", ["5.1", "stereo"])
def test_a_stretch_from_any_donor_joins_both_ends_clean_off_the_original_s_syncs(tmp_path, kind, layout):
    ch = CH[layout]
    orig = original(tmp_path, "o", layout, 8)
    don = donor(tmp_path, kind, 8)
    a = next(i for i in range(5 * 16 + 5, len(orig)) if not major(orig[i]))  # the gap starts off a sync
    b = next_major(orig, a + 3 * 16 + 7)                                     # and the original resumes on its next one
    run = stretch(don, a * D, b - a, ch, 24, DONORS_CH(don))
    assert major(run[0]) and len(run) == b - a
    check(tmp_path, orig, join(orig, a, b, run), ch, a, b, donor_level(tmp_path, don, a * D + 0.1, (b - a) * D - 0.15, ch))


def test_a_room_too_small_for_24_bits_takes_fewer_and_says_which(tmp_path):
    orig = original(tmp_path, "o", "5.1", 6)
    don = donor(tmp_path, "ac3", 6)
    a, n = 5 * 16, 4 * 16
    sizes = {}

    def make(bits):
        sizes[bits] = stitch.thd_whole(stretch(don, a * D, n, 6, bits, 6), n)
        return sizes[bits]
    full = sum(map(len, make(24)))
    us, bits = stitch.thd_fit(make, full * 0.8)
    assert bits < 24 and sum(map(len, us)) <= full * 0.8 and sum(map(len, make(16))) < full
    b = next_major(orig, a + n)
    check(tmp_path, orig, join(orig, a, b, stretch(don, a * D, b - a, 6, bits, 6)), 6, a, b)
    with pytest.raises(stitch.ToolError, match="significant bits"):
        stitch.thd_fit(make, 1000)


def test_blocks_encoded_apart_on_the_major_grid_join_with_the_syncs_a_whole_encode_has(tmp_path):
    orig = original(tmp_path, "o", "5.1", 10)
    don = donor(tmp_path, "eac3", 10)
    a, n1, n2 = 3 * 16, 5 * 16, 4 * 16
    b = next_major(orig, a + n1 + n2 - 1)
    n2 = b - a - n1
    assert n2 % 16 == 0 or major(orig[b])
    whole = stretch(don, a * D, b - a, 6, 24, 6)
    first = stretch(don, a * D, n1, 6, 24, 6)
    second = stretch(don, (a + n1) * D, n2, 6, 24, 6)  # the second block's encode starts a whole number of 16 units on
    run = first + second
    assert len(run) == len(whole)
    assert [major(x) for x in run] == [major(x) for x in whole]
    check(tmp_path, orig, join(orig, a, b, run), 6, a, b)


@pytest.mark.parametrize("later_first", [False, True])
def test_two_blocks_that_meet_inside_the_16_units_play_as_each_encode_alone(tmp_path, later_first):
    # a long gap's blocks are cut on cue intervals; the dither under 24 bits gives every encode units of its own
    don, at = donor(tmp_path, "eac3", 6), 3205
    a, b = ([(2, s + i, stitch.truehd_retime(x, (s + i) * 40 & 0xFFFF), 1) for i, x in enumerate(stretch(don, s * D, 3600, 6, 16, 6))]
            for s in (0, 1600))

    def play(us):
        f = tmp_path / "p.thd"
        f.write_bytes(b"".join(x[2] for x in us))
        r = subprocess.run(["ffmpeg", "-nostdin", "-v", "warning", "-i", str(f), "-f", "s32le", "-"], capture_output=True)
        return r.stdout, r.stderr.count(b"ossless check failed")

    def met(a, b):
        return play([x for x in a if x[1] < at] + [x for x in b if x[1] >= at])
    size, (pa, wa), (pb, wb) = 40 * 6 * 4, play(a), play(b)
    assert wa == wb == 0

    def whole(edge):  # each encode's own samples up to and from unit `edge`
        return pa[:edge * size] + pb[(edge - 1600) * size:]
    cut = met(a, b)  # as cut: a wrong check byte, and the units up to the next sync are neither encode's sound
    assert cut[1] and cut[0] not in (whole(3200), whole(3205), whole(3216))
    kept = {}
    if later_first:
        b = stitch.thd_group(kept, 0, b, at)
    a = stitch.thd_group(kept, 0, a, at)
    b = stitch.thd_group(kept, 0, b, at)
    assert met(a, b) == (whole(3200 if later_first else 3216), 0)


def test_retiming_a_donor_that_already_continues_the_timing_changes_no_byte(tmp_path):
    orig = original(tmp_path, "o", "5.1", 4)
    a = 3 * 16 + 4
    pre = [(0, 0, x, None) for x in orig[a - 9:a]]
    n_b, tmf, _om = stitch.truehd_grid(pre, [((a + 1) * D, 0, orig[a + 1], None)], (a - 1) * D, D)
    assert n_b == 2
    tm, u = tmf(0), 40
    assert all(stitch.truehd_retime(x, stitch.truehd_timing(x)) == x for x in orig)
    run = orig[a:a + 20]
    assert [stitch.truehd_retime(x, tm + (1 + i) * u) for i, x in enumerate(run)] == run  # the timing is the original's own, shifted by one unit
    other = [stitch.truehd_retime(x, 12345 + 40 * i) for i, x in enumerate(run)]  # another release's timing jumps
    assert [stitch.truehd_timing(stitch.truehd_retime(x, tm + (1 + i) * u)) for i, x in enumerate(other)] == \
        [(tm + (1 + i) * u) % 65536 for i in range(20)]


def test_a_layout_or_rate_the_encoder_cannot_write_is_refused():
    stitch.thd_guard({"ch": 6, "rate": 48000})
    stitch.thd_guard({"ch": 8, "rate": 48000})
    for t in ({"ch": 5, "rate": 48000}, {"ch": 7, "rate": 48000}, {"ch": 10, "rate": 48000}, {"ch": 6, "rate": 44100}, {"ch": 8, "rate": 44100}):
        with pytest.raises(stitch.ToolError):
            stitch.thd_guard(t)


def test_encoder_packets_that_are_not_whole_units_raise_instead_of_playing_silent():
    good = b"\x00\x04" + bytes(2) + stitch.TRUEHD_MAJOR + bytes(0)
    for bad in ([], [bytes(8)], [good, good[:6]]):
        with pytest.raises(stitch.ToolError):
            stitch.thd_whole(bad, 2)


def test_thd_stamp_same_tick_from_any_block():
    # the tick aux_block gives a unit (ms + round(stamp * 1000)) must not depend on which block made it
    d, g1 = 1 / 1200, 0.00083
    for j in range(0, 60000, 7):
        ticks = {ms + round(stitch.thd_stamp(g1, j, d, ms) * 1000) for ms in (0, 1, 999, 4321, 123457, 899999)}
        assert len(ticks) == 1, j
        assert ticks == {round((g1 + j * d) * 1000)}


T8 = {"number": 1, "codec": "A_TRUEHD", "ch": 8, "rate": 48000}
# 7.1: the 5.1 encode's substreams 0-1 and the second one of a 4.0 encode (the back pair) as substream 2, merged unit by unit
AMP = [.30, .25, .20, .15, .10, .08, .06, .04]  # a level of its own for every channel: a swap shows


def encode8(tmp, src, ss, n, bits, af=None):
    """what thd_make does for 7.1: the 5.1 encode's n whole units and the 4.0 encode's; skips when this ffmpeg writes 5.1 as one substream"""
    out = str(tmp / "e8.mka")
    ff("-ss", "%.6f" % ss, "-t", "%.6f" % ((n + 2) * D), "-i", str(src), "-strict", "-2", *stitch.aux_map(T8, 0, af, {1: {"bits": bits}})[0], out)
    m, pk = stitch.read_stream(out)
    m.f.close()
    two = [[x[3] for x in pk if x[0] == k] for k in sorted({x[0] for x in pk})]
    if len(two) != 2 or two[0][0][20] >> 4 != 2:
        pytest.skip("this ffmpeg writes 5.1 TrueHD as one substream")
    return [stitch.thd_whole(x, n) for x in two]


def tones(tmp, name, layout, amp, secs, codec):
    ex = "|".join("%g*(random(%d)*2-1)*0.5+%g*sin(2*PI*%d*t)" % (a, i, a, 200 + 110 * i) for i, a in enumerate(amp))
    p = tmp / name
    ff("-f", "lavfi", "-i", "aevalsrc=exprs='%s':c=%s:s=48000:d=%g" % (ex, layout, secs), "-strict", "-2", "-c:a", *codec, str(p))
    return p


def original8(tmp, secs=6):
    """(units, the original's last major sync unit as the encode's 5.1 one announcing 7.1): 7.1 noise and tones of 48000 * secs samples"""
    src = tones(tmp, "o8.mka", "7.1", AMP, secs, ["pcm_s32le"])
    a, b = encode8(tmp, src, 0, secs * 1200, 24)
    sync = bytearray(a[0])
    sync[11] = 0x4F
    return [stitch.thd8_merge(x, y, bytes(sync)) for x, y in zip(a, b)], bytes(sync)


def decode8(tmp, us):
    """(returncode, samples, messages) of ffmpeg decoding the units at -v warning, every message an error"""
    f = tmp / "j8.thd"
    f.write_bytes(b"".join(us))
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "warning", "-xerror", "-err_detect", "explode", "-f", "truehd", "-i", str(f), "-f", "s16le", "-"],
                       capture_output=True)
    a = array.array("h")
    a.frombytes(r.stdout[:len(r.stdout) // 2 * 2])
    return r.returncode, a, [x for x in r.stderr.decode(errors="replace").splitlines() if x.strip()]


def levels(a, lo, hi):
    return [10 * math.log10(max(sum(x * x for x in a[lo * 8 + c:hi * 8:8]) / (hi - lo), .01)) for c in range(8)]


def test_a_7_1_original_announces_3_substreams_and_decodes_as_7_1(tmp_path):
    orig, _sync = original8(tmp_path, 2)
    assert orig[0][4:8] == stitch.TRUEHD_MAJOR and orig[0][20] >> 4 == 3 and all(parity_ok(x) for x in orig[1:16])
    rc, a, msgs = decode8(tmp_path, orig)
    assert (rc, msgs) == (0, []) and len(a) // 8 == 2 * 48000 and len(a) % 8 == 0
    lv = levels(a, 4000, 90000)
    assert len({round(x) for x in lv}) >= 7  # a level of its own per channel: none swapped into another's place


@pytest.mark.parametrize("kind", ["7.1", "eac3"])
def test_a_7_1_stretch_from_a_7_1_or_5_1_donor_joins_clean_with_every_channel_in_its_place(tmp_path, kind):
    orig, sync = original8(tmp_path)
    a = next(i for i in range(5 * 16 + 5, len(orig)) if not major(orig[i]))
    b = next_major(orig, a + 40 * 16 + 7)
    if kind == "7.1":
        don = tones(tmp_path, "d8.mka", "7.1", AMP, 6, ["flac"])
    else:
        don = tones(tmp_path, "d6.mka", "5.1", AMP[:4] + AMP[6:], 6, ["eac3", "-b:a", "640k"])
    af = stitch.donor_filter(8, 8 if kind == "7.1" else 6, 0)
    e5, e4 = encode8(tmp_path, don, a * D, b - a, 24, af)
    run = [stitch.thd8_merge(x, y, sync) for x, y in zip(e5, e4)]
    assert major(run[0]) and all(len(x) <= 0xFFF * 2 for x in run)
    j = join(orig, a, b, run)
    lc = stitch.thd_running_check(str(tmp_path / "chk.thd"), orig[max(i for i in range(a) if major(orig[i])):a], [run[0]])
    j[a] = stitch.thd_restart(j[a], None, lc)
    j[b] = stitch.thd_restart(j[b], None, stitch.thd_running_check(str(tmp_path / "chk.thd"), [], run + [orig[b]]))
    rc, p, msgs = decode8(tmp_path, j)
    assert (rc, msgs) == (0, []) and len(p) == len(decode8(tmp_path, orig)[1])
    o = decode8(tmp_path, orig)[1]
    assert p[:a * 40 * 8] == o[:a * 40 * 8] and p[b * 40 * 8:] == o[b * 40 * 8:]  # outside the gap: the original's own samples
    lo, hi = a * 40 + 4000, (b - 2) * 40
    got, want = levels(p, lo, hi), levels(o, lo, hi)
    for c in range(8):
        if kind == "eac3" and c in (4, 5):
            assert got[c] < 20  # the donor has no back pair: silent
        elif kind == "7.1" or c != 3:  # E-AC-3 takes the low-frequency tone off the LFE channel
            assert abs(got[c] - want[c]) < 1.0, (c, got, want)


@pytest.mark.parametrize("bits", [24, 16])
def test_the_merged_units_play_what_the_two_encodes_play(tmp_path, bits):
    src = tones(tmp_path, "m8.mka", "7.1", AMP, 2, ["pcm_s32le"])
    e5, e4 = encode8(tmp_path, src, 0, 1200, bits)
    sync = bytearray(e5[0])
    sync[11] = 0x4F
    rc, p, msgs = decode8(tmp_path, [stitch.thd8_merge(x, y, bytes(sync)) for x, y in zip(e5, e4)])
    assert (rc, msgs) == (0, [])
    _rc, p5, _m = decode8(tmp_path, e5)
    _rc, p4, _m = decode8(tmp_path, e4)
    ch5, ch4 = len(p5) // 6, len(p4) // 4
    assert len(p) // 8 == ch5 == ch4
    # the decoder's order: the 5.1's first four, the 4.0's channels 2-3 (the back pair) next, the 5.1's last two (the sides) after
    for i in range(0, ch5, 997):
        assert list(p[i * 8:i * 8 + 4]) == list(p5[i * 6:i * 6 + 4]) and list(p[i * 8 + 4:i * 8 + 6]) == list(p4[i * 4 + 2:i * 4 + 4])
        assert list(p[i * 8 + 6:i * 8 + 8]) == list(p5[i * 6 + 4:i * 6 + 6])


def test_an_atmos_style_sync_is_made_a_plain_7_1_one_with_a_good_crc():
    h = bytearray(range(1, 27))
    h[10:12] = b"\x10\x00"
    h[16:18] = b"\x40\x7c"
    h[25] |= 1
    out = stitch.thd8_major(b"\0" * 4 + bytes(h))
    assert int.from_bytes(out[14:16], "big") & 0x7FFF == stitch.THD8_PEAK  # the same in every block, whatever the encode wrote
    assert len(out) == 28 and out[16:18] == b"\x30\x7c" and out[10:12] == b"\0\0" and not out[25] & 1
    assert stitch.thd8_crc16(out[:24]) == int.from_bytes(out[24:26], "big") ^ int.from_bytes(out[26:], "big")


def test_a_merge_that_cannot_be_made_is_refused(tmp_path):
    src = tones(tmp_path, "r8.mka", "7.1", AMP, 1, ["pcm_s32le"])
    e5, e4 = encode8(tmp_path, src, 0, 48, 24)
    sync = e5[0]
    with pytest.raises(stitch.ToolError):  # a major sync against a unit that is none
        stitch.thd8_merge(e5[0], e4[1], sync)
    with pytest.raises(stitch.ToolError):  # a 5.1 encode in one substream (a 4.0 stands in)
        stitch.thd8_merge(e4[0], e4[0], sync)
    with pytest.raises(stitch.ToolError):  # a group whose second substream changes its channel fields
        bad = bytearray(e4[1])
        bad[8 + (int.from_bytes(bad[4:6], "big") & 0xFFF) * 2] = 0xFF  # the second substream's first block: params present, a restart header
        stitch.thd8_merge(e5[1], bytes(bad), sync)


def pk_of(us, track):
    return [(track, 0, 0, x, 0) for x in us]


@pytest.fixture(scope="module")
def synthetic():
    """(the 5.1 encode's units, the 4.0 encode's, the 7.1 source's s16 samples): 18 units made once by ffmpeg 7.1 from generated tones,
    so the merge runs on an ffmpeg that writes 5.1 as one substream too"""
    f = json.load(open(os.path.join(os.path.dirname(__file__), "data", "thd8_units.json")))
    a = array.array("h")
    a.frombytes(base64.b64decode(f["pcm"]))
    return [base64.b64decode(x) for x in f["five"]], [base64.b64decode(x) for x in f["four"]], a


def assert_channels(p, ref):
    """each decoded channel is the source's own, sample for sample (24 bits lossless): a swapped pair differs"""
    assert len(p) == len(ref)
    for c in range(8):
        assert list(p[c::8]) == list(ref[c::8]), "channel %d" % c


def test_the_merge_of_stored_encoder_units_decodes_to_each_channel_of_the_source(synthetic):
    e5, e4, ref = synthetic
    us = stitch.thd_units(pk_of(e5, 1) + pk_of(e4, 2), 18, 8, e5[0][:4] + e5[0][4:11] + b"\x4f" + e5[0][12:])
    assert major(us[0]) and major(us[16]) and us[0][20] >> 4 == 3
    declared = int.from_bytes(us[0][18:20], "big") & 0x7FFF
    assert declared == stitch.THD8_PEAK and max(map(len, us)) <= declared * 48000 // 153600
    rc, p, msgs = decode8(pathlib.Path(tempfile.mkdtemp()), us)
    assert (rc, msgs) == (0, [])
    assert_channels(p, ref)


def test_the_merge_of_a_fresh_encode_decodes_to_each_channel_of_the_source(tmp_path):
    src = tones(tmp_path, "s8.mka", "7.1", AMP, 2, ["pcm_s32le"])
    e5, e4 = encode8(tmp_path, src, 0, 1200, 24)
    sync = bytearray(e5[0])
    sync[11] = 0x4F
    rc, p, msgs = decode8(tmp_path, [stitch.thd8_merge(x, y, bytes(sync)) for x, y in zip(e5, e4)])
    assert (rc, msgs) == (0, [])
    ref = array.array("h")
    ref.frombytes(ff("-i", str(src), "-f", "s16le", "-")[:len(p) * 2])
    assert_channels(p, ref)


def test_units_that_cannot_be_split_or_merged_or_exceed_the_peak_are_refused(synthetic, monkeypatch):
    e5, e4, _ref = synthetic
    with pytest.raises(stitch.ToolError):  # 7.1 from one encode
        stitch.thd_units(pk_of(e5, 1), 18, 8, e5[0])
    assert stitch.thd_units(pk_of(e5, 1), 3, 6, None) == e5[:3]  # 5.1 and stereo: the encode's own units
    monkeypatch.setattr(stitch, "THD8_PEAK", 1000)
    with pytest.raises(stitch.ToolError):  # a merged unit over the declared peak
        stitch.thd_units(pk_of(e5, 1) + pk_of(e4, 2), 18, 8, e5[0])


def test_the_graph_and_the_filter_follow_the_layout_of_the_track():
    bits = lambda b: {1: {"bits": b}}  # noqa: E731
    m, af = stitch.aux_map(T8, 2, "volume=2", bits(16))  # what thd_track's aux_cmd asks for: the layout, the rate and the bits come from the track and its run
    assert af is None and m[m.index("-filter_complex") + 1] == stitch.thd8_graph(2, "volume=2", 48000, 16) and m.count("-map") == 2
    assert m[m.index("-filter_complex") + 1] != stitch.thd8_graph(2, "volume=2", 48000, 24)
    assert "aformat=sample_rates=96000:" in stitch.aux_map({**T8, "rate": 96000}, 2, None, bits(24))[0][3]
    t6 = {"number": 1, "codec": "A_TRUEHD", "ch": 6, "rate": 48000}
    m, af = stitch.aux_map(t6, 3, "volume=2", bits(16))
    assert "-filter_complex" not in m and m[m.index("-map") + 1] == "0:a:3"
    assert af == "volume=2," + stitch.thd_quant(16, 6, 48000)
    assert stitch.aux_map(t6, 3, None, bits(24))[1] == "aformat=sample_rates=48000:channel_layouts=5.1:sample_fmts=s32p"
    t2 = {**t6, "ch": 2}
    assert stitch.aux_map(t2, 3, None, bits(24))[1] == "aformat=sample_rates=48000:channel_layouts=stereo:sample_fmts=s32p"
    for t in (t2, t6, T8):  # the rate and layout are the dither's aformat: the command converts nothing after it
        assert "-ac" not in stitch.aux_map(t, 3, None, bits(24))[0] and "-ar" not in stitch.aux_map(t, 3, None, bits(24))[0]
    assert "-ac" in stitch.aux_map({**t6, "codec": "A_AC3"}, 3, None, {})[0]  # another codec's command is as it was
    assert stitch.aux_map({**t6, "codec": "A_AC3"}, 3, "volume=2", {})[1] == "volume=2"  # no run, no bits: another codec


def sync_unit(ch_word):
    return b"\0" * 4 + stitch.TRUEHD_MAJOR + b"\0\0" + ch_word.to_bytes(2, "big") + bytes(20)


def test_an_8_channel_original_needs_a_plain_7_1_sync_to_make_ours_from():
    plain = sync_unit(stitch.THD_71)
    pre = [(0, 0, bytes(12), None), (0, 0, plain, None), (0, 0, bytes(12), None)]
    assert stitch.thd_sync(8, pre) == (1, plain)
    assert stitch.thd_sync(6, pre[:1]) == (None, None)
    for bad in (pre[:1], [(0, 0, sync_unit(0x0F), None)], [(0, 0, sync_unit(0x104F | 0x1000), None)]):
        with pytest.raises(stitch.ToolError):
            stitch.thd_sync(8, bad)


def test_the_gate_refuses_the_layouts_and_rates_the_rebuild_refuses():
    ok = {"codec": "A_TRUEHD", "ch": 8, "rate": 48000}
    assert stitch.audio_blocker(ok) is None and stitch.audio_blocker({**ok, "ch": 6}) is None and stitch.audio_blocker({**ok, "ch": 2}) is None
    for bad in ({**ok, "ch": 1}, {**ok, "ch": 3}, {**ok, "ch": 4}, {**ok, "ch": 5}, {**ok, "ch": 7}, {**ok, "ch": 10}, {**ok, "rate": 44100}):
        assert stitch.audio_blocker(bad)


@pytest.mark.parametrize("ch", [6, 8])
def test_the_probe_of_the_first_joins_check_byte_starts_on_a_major_sync(tmp_path, ch):
    """thd_track probes with THD_FIRST_UNITS units: an encode of fewer has no major sync before its end"""
    t = {"number": 1, "codec": "A_TRUEHD", "ch": ch, "rate": 48000}
    src = tones(tmp_path, "p8.mka", "7.1", AMP, 2, ["pcm_s32le"]) if ch == 8 else donor(tmp_path, "ac3", 2)

    def units(cnt):
        out = str(tmp_path / "probe.mka")
        m, af = stitch.aux_map(t, 0, None, {1: {"bits": 24}})
        ff("-t", "%.6f" % ((cnt + 2) * D), "-i", str(src), "-strict", "-2", *m, *(["-af", af] if af else []), "-f", "matroska", out)
        mk, pk = stitch.read_stream(out)
        mk.f.close()
        sync = bytearray(pk[0][3].ljust(12, b"\0"))
        sync[11] = 0x4F
        return stitch.thd_units(pk, cnt, ch, bytes(sync))
    try:
        first = units(stitch.THD_FIRST_UNITS)
    except stitch.ToolError as e:
        if "one substream" in str(e):
            pytest.skip("this ffmpeg writes 5.1 TrueHD as one substream")
        raise
    assert major(first[0])
    with pytest.raises(stitch.ToolError):
        units(1)


def plain71(e5):
    """the stored 5.1 encode's first unit as the original's sync unit announcing plain 7.1"""
    return e5[0][:11] + b"\x4f" + e5[0][12:]


def run8(e5, e4, tmp_path):
    """(thd_track's state for a 7.1 track, the 18 stored units merged as thd_make gives them: encoder units with no check byte of ours, timing from 1000)"""
    t = {**T8, "bits": 24}
    g = dict(sync=plain71(e5), tm=lambda j: (1000 + 40 * j) & 0xFFFF, om=lambda j: (500 + 40 * j) & 0xFFFF, lc=[0x11, 0x22, 0x33], bits=24)
    return t, g, pk_of(e5, 1) + pk_of(e4, 2)


def test_the_units_of_a_7_1_encode_are_merged_with_the_originals_sync_and_start_where_the_original_left_off(synthetic, tmp_path):
    e5, e4, _ref = synthetic
    t, g, pk = run8(e5, e4, tmp_path)
    us = stitch.thd_finish(t, g, pk, 0, 18)
    assert len(us) == 18 and all(x[20] >> 4 == 3 for x in us if major(x)) and major(us[0]) and major(us[16])
    assert us[0][4:30] != e5[0][4:30] and us[0][10:12] == plain71(e5)[10:12]  # the 7.1 sync made from the original's, not the encode's
    assert [stitch.truehd_timing(x) for x in us] == [g["tm"](1 + i) & 0xFFFF for i in range(18)]
    assert [stitch.thd_out_timing(us[i]) for i in (0, 16)] == [g["om"](1), g["om"](17)]
    assert stitch.thd_check(us[0]) == [0x11, 0x22, 0x33] and stitch.thd_check(us[16]) == stitch.thd_check(
        stitch.thd_units(pk, 18, 8, plain71(e5))[16])  # the first unit of the run only takes the running bytes
    assert stitch.thd_finish(t, g, pk, 16, 2)[0] != us[0] and stitch.thd_check(stitch.thd_finish(t, g, pk, 16, 2)[0]) != [0x11, 0x22, 0x33]
    with pytest.raises(stitch.ToolError):
        stitch.thd_finish({**t, "ch": 8}, {**g, "sync": None}, pk_of(e5, 1), 0, 18)  # 7.1 from one encode


def test_thd_open_takes_the_sync_and_probes_the_first_joins_bytes_of_each_presentation_from_a_whole_group_7_1(synthetic, tmp_path):
    e5, e4, _ref = synthetic
    t, g, pk = run8(e5, e4, tmp_path)
    made = []

    def make(j0, cnt, bits):
        made.append((j0, cnt, bits))
        return stitch.thd_finish(t, g, pk, j0, cnt)
    orig = stitch.thd_units(pk, 18, 8, plain71(e5))
    pre = [(i / 1200, 0, x, None) for i, x in enumerate(orig[:17])]
    g.update(sync=None, lc=None)
    notes = []
    stitch.thd_open(t, pre, g, str(tmp_path), make, notes)
    assert notes == [] and g["sync"] == orig[16] and made == [(0, stitch.THD_FIRST_UNITS, stitch.THD_BITS[0])]
    assert len(g["lc"]) == 3 and all(isinstance(x, int) for x in g["lc"])
    with pytest.raises(stitch.ToolError):  # no major sync of the original here to make the 7.1 one from
        stitch.thd_open(t, pre[1:16], g, str(tmp_path), make, notes)


def test_thd_open_probes_a_5_1_first_join_from_a_whole_group_not_one_unit(tmp_path):
    t = {"number": 1, "codec": "A_TRUEHD", "ch": 6, "rate": 48000, "bits": 24}
    src, orig = donor(tmp_path, "ac3", 3), original(tmp_path, "o51", "5.1", 3)
    g = dict(tm=lambda j: (40 * j) & 0xFFFF, om=None, lc=None, bits=24)

    def make(j0, cnt, bits):  # thd_make: a real encode of the donor of cnt units, the packets the units are cut from
        out = str(tmp_path / "probe.mka")
        m, af = stitch.aux_map(t, 0, None, {1: {"bits": bits}})
        ff("-t", "%.6f" % ((cnt + 2) * D), "-i", str(src), "-strict", "-2", *m, *(["-af", af] if af else []), "-f", "matroska", out)
        mk, pk = stitch.read_stream(out)
        mk.f.close()
        return stitch.thd_finish(t, g, pk, j0, cnt)
    notes = []
    stitch.thd_open(t, [(i / 1200, 0, x, None) for i, x in enumerate(orig[:20])], g, str(tmp_path), make, notes)
    assert notes == [] and isinstance(g["lc"], list) and len(g["lc"]) == orig[0][20] >> 4 and g["sync"] == orig[16]


DOWN = {"full": [], "5.1": ["-downmix", "5.1(side)"], "stereo": ["-downmix", "stereo"]}


def decode_all(tmp, us, down):
    """(returncode, messages) of a decode of the units as one presentation, every message an error"""
    f = tmp / "dm.thd"
    f.write_bytes(b"".join(us))
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "warning", "-xerror", "-err_detect", "explode", *down, "-f", "truehd", "-i", str(f), "-f", "null", "-"],
                       capture_output=True)
    return r.returncode, [x for x in r.stderr.decode(errors="replace").splitlines() if x.strip()]


@pytest.mark.parametrize("kind", ["5.1", "7.1"])
def test_every_presentation_of_a_joined_track_plays_with_no_lossless_check_warning(synthetic, tmp_path, kind):
    """the check byte of every substream with a restart header is set, not the last one's only: the 5.1 and stereo presentations compare their own"""
    e5, e4, _ref = synthetic
    us = e5 if kind == "5.1" else stitch.thd_units(pk_of(e5, 1) + pk_of(e4, 2), 18, 8, plain71(e5))
    n = us[0][20] >> 4
    assert n == (2 if kind == "5.1" else 3)
    wrong = stitch.thd_restart(us[16], None, 0)  # the donor's units hold no byte of the original's
    held = stitch.thd_running_check(str(tmp_path / "c.thd"), [], us[:16] + [wrong])
    assert len(held) == n and held == stitch.thd_check(us[16]) and len(set(held)) > 1
    for name, down in DOWN.items():
        assert decode_all(tmp_path, us, down) == (0, []), name
        assert decode_all(tmp_path, us[:16] + [wrong] + us[17:], down)[1], name  # every presentation says so before
        assert decode_all(tmp_path, us[:16] + [stitch.thd_restart(wrong, None, held)] + us[17:], down) == (0, []), name
    last = [None] * (n - 1) + held[-1:]  # what only the last substream's byte gave
    assert stitch.thd_restart(wrong, None, last) != stitch.thd_restart(wrong, None, held)
    got = {name: decode_all(tmp_path, us[:16] + [stitch.thd_restart(wrong, None, last)] + us[17:], down) for name, down in DOWN.items()}
    assert got["full"] == (0, []) and got["stereo"][1] and (kind == "5.1" or got["5.1"][1])


def test_a_presentation_the_decoder_does_not_compare_keeps_its_byte_and_the_others_get_theirs(synthetic, tmp_path, monkeypatch):
    real = stitch.audio_run
    monkeypatch.setattr(stitch, "audio_run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, b"", b"") if "stereo" in cmd else real(cmd, **k))
    us = synthetic[0]
    held = stitch.thd_running_check(str(tmp_path / "c.thd"), [], us[:17])
    assert held == [None, stitch.thd_check(us[16])[1]]
