"""A stretch of a TrueHD track made from any donor: encoded in the original's layout, cut to whole units on the original's grid,
re-timed to continue it, ending on the original's next major sync, at the first significant bits that fit the room.
The plan's closures need a whole mkv and the GPU; these tests run the same steps on the same module functions."""
import array
import math
import os
import subprocess
import sys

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
    af = ",".join(x for x in (stitch.donor_filter(ch, dch, 0), stitch.thd_quant(bits, ch)) if x)
    ff("-ss", "%.6f" % ss, "-t", "%.6f" % ((n + 2) * D), "-i", str(src), "-map", "0:a:0", "-vn", "-c:a", "truehd", "-strict", "-2",
       "-ar", "48000", "-ac", str(ch), "-af", af, out)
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
    for t in ({"ch": 8, "rate": 48000}, {"ch": 6, "rate": 44100}):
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
