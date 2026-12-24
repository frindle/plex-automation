"""TrueHD timing a real track has and the encoder's own does not: input timing that steps unevenly, output timing in each restart
header. Made-up tracks only (ffmpeg's encoder writes steady ones; the unevenness is put in here)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))
from tiering.offload import stitch  # noqa: E402
from tiering.offload.tests.test_truehd_encode import D, major, original  # noqa: E402


def uneven(orig):
    """the units with steps of 28 to 52 samples that still add up to 40 a unit on average, as a real track's do"""
    t, out = stitch.truehd_timing(orig[0]), []
    for i, x in enumerate(orig):
        out.append(stitch.truehd_retime(x, t))
        t = (t + 40 + (-12, 12, -4, 4)[i % 4]) & 0xFFFF
    return out


def next_major(orig, i):
    return next(j for j in range(i + 1, len(orig)) if major(orig[j]))


def test_restart_rewrite_keeps_every_byte_but_the_fields_it_sets(tmp_path):
    orig = original(tmp_path, "r", "5.1", 4)
    majors = [x for x in orig if major(x)]
    assert len(majors) >= 4
    for x in majors:
        assert stitch.thd_restart(x) == x  # the checksums are redone the way the encoder wrote them
        y = stitch.thd_restart(x, 1234, 0x5A)
        assert len(y) == len(x) and y != x and stitch.thd_out_timing(y) == 1234
        assert stitch.thd_restart(y, stitch.thd_out_timing(x)) != y


def test_a_track_with_uneven_input_steps_is_continued_across_a_gap(tmp_path):
    orig = uneven(original(tmp_path, "u", "5.1", 4))
    a = 3 * 16 + 4
    b = next_major(orig, a + 6)
    pre = [(0, 0, x, None) for x in orig[a - 9:a]]
    post = [(b * D, 0, orig[b], None)]
    n_b, tm, om = stitch.truehd_grid(pre, post, (a - 1) * D, D)
    assert n_b == b - a + 1 and tm(0) == stitch.truehd_timing(orig[a - 1])
    assert all(10 <= (tm(j + 1) - tm(j)) % 65536 <= 3600 for j in range(n_b))
    assert tm(n_b) == stitch.truehd_timing(orig[b])  # the original's next unit is on its own timing
    assert om(n_b) == stitch.thd_out_timing(orig[b])
    j_major = next(j for j in range(a - 1, -1, -1) if major(orig[j]))
    assert om(j_major - (a - 1)) == stitch.thd_out_timing(orig[j_major])


def test_a_donor_copied_into_the_gap_takes_the_originals_timing(tmp_path):
    orig = uneven(original(tmp_path, "c", "5.1", 4, seed=1))
    don = uneven(original(tmp_path, "d", "5.1", 4, seed=2))
    a = 3 * 16 + 4
    b = next_major(orig, a + 6)
    pre = [(i * D, 0, x, None) for i, x in enumerate(orig[a - 9:a])]
    post = [((i + 9 + b - a) * D, 0, orig[b], None) for i in range(1)]
    n_b, tm, om = stitch.truehd_grid(pre, post, pre[-1][0], D)
    got = [stitch.truehd_retime(x, tm(1 + i)) for i, x in enumerate(don[:b - a])]
    got = [stitch.thd_restart(x, om(1 + i)) if major(x) else x for i, x in enumerate(got)]
    assert [stitch.truehd_timing(x) for x in got] == [tm(1 + i) for i in range(b - a)]
    assert all(stitch.thd_out_timing(x) == om(1 + i) for i, x in enumerate(got) if major(x))


def test_running_check_byte_is_the_one_the_original_stores_at_its_next_major_sync(tmp_path):
    orig = original(tmp_path, "k", "5.1", 4)
    ms = [i for i, x in enumerate(orig) if major(x)]
    a, b = ms[1], ms[2]
    subs = stitch.thd_substreams(orig[b], orig[b][20] >> 4)
    stored = int.from_bytes(orig[b][subs[-1][0]:subs[-1][0] + 32], "big") >> 157 & 0xFF
    assert stitch.thd_running_check(str(tmp_path / "c.thd"), orig[a:b], [orig[b]]) == stored
