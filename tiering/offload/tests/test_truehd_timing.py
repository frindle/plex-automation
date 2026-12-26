"""TrueHD timing a real track has and the encoder's own does not: input timing that steps unevenly, output timing in each restart
header. Made-up tracks only (ffmpeg's encoder writes steady ones; the unevenness is put in here)."""
import os
import subprocess
import sys

import pytest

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
    stored = [int.from_bytes(orig[b][x[0]:x[0] + 32], "big") >> 157 & 0xFF for x in subs]  # one per presentation
    assert stitch.thd_running_check(str(tmp_path / "c.thd"), orig[a:b], [orig[b]]) == stored == stitch.thd_check(orig[b])


def copy_join(tmp, tag):
    """a made-up uneven original with a lost stretch, a frame copy of another track's units into it: (orig, units before the run,
    the run, the original's next major sync's index)"""
    orig = uneven(original(tmp, "o" + tag, "5.1", 4))
    don = uneven(original(tmp, "p" + tag, "5.1", 4, seed=2))
    a = 3 * 16 + 4
    b = next_major(orig, a + 6)
    ms = lambda i: round(i / 1.2) / 1000  # noqa: E731
    pre = [(ms(i), 1, orig[i], None) for i in range(a)]
    fr, _e, per = stitch.frame_copy(pre, [(ms(i) + 1.0, 1, x, None) for i, x in enumerate(don)], 1.0, 0, 0, "A_TRUEHD",
                                    lambda s: round(s * 1000), lambda t: t / 1000, [(ms(b), 1, orig[b], None)])
    cut = a - sum(1 for g, _d, _du in fr if g <= pre[-1][0] + per / 2)
    return orig, cut, [x[1] for x in fr], b


def lossless_warnings(tmp, us):
    """a decoder's warnings about its running check byte at a join (the tests elsewhere decode at -v error and miss them)"""
    f = tmp / "w.thd"
    f.write_bytes(b"".join(us))
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "warning", "-i", str(f), "-map", "0:a:0", "-f", "null", "-"], capture_output=True)
    return [x for x in r.stderr.decode().splitlines() if "Lossless" in x]


def test_a_frame_copy_continues_the_originals_output_timing_and_unit_count(tmp_path):
    orig, cut, run, b = copy_join(tmp_path, "t")
    joined = orig[:cut] + run + orig[b:]
    assert len(joined) == len(orig)
    outs = [(i, stitch.thd_out_timing(x)) for i, x in enumerate(joined) if major(x)]
    assert all((o2 - o1) % 65536 == 40 * (i2 - i1) for (i1, o1), (i2, o2) in zip(outs, outs[1:]))
    assert all(10 <= (stitch.truehd_timing(y) - stitch.truehd_timing(x)) % 65536 <= 3600 for x, y in zip(joined[cut - 2:], joined[cut - 1:b + 2]))


def test_check_bytes_at_the_seams_of_a_frame_copy_leave_the_decoder_nothing_to_warn_of(tmp_path):
    orig, cut, run, b = copy_join(tmp_path, "w")
    assert orig[b][4:8] == stitch.TRUEHD_MAJOR and lossless_warnings(tmp_path, orig) == []
    assert len(lossless_warnings(tmp_path, orig[:cut] + run + orig[b:])) == 2  # the donor's bytes: one warning at each seam
    mj = max(i for i in range(cut) if major(orig[i]))
    run2, after = stitch.thd_seam_checks(str(tmp_path / "c.thd"), orig[mj:cut], run, orig[b])
    assert [len(x) for x in run2] == [len(x) for x in run] and len(after) == len(orig[b])
    assert lossless_warnings(tmp_path, orig[:cut] + run2 + [after] + orig[b + 1:]) == []


def test_a_cut_short_major_sync_unit_is_a_refusal_not_a_crash():
    for n in (5, 12, 20):
        with pytest.raises(stitch.ToolError):
            stitch.thd_restart(b"\0\0\0\0" + stitch.TRUEHD_MAJOR + b"\0" * (n - 8), 5)


def test_a_decoder_that_never_compares_the_check_byte_is_a_refusal_not_a_zero(tmp_path, monkeypatch):
    orig = original(tmp_path, "z", "5.1", 2)
    monkeypatch.setattr(stitch, "audio_run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, b"", b""))
    with pytest.raises(stitch.ToolError, match="did not compare"):
        stitch.thd_running_check(str(tmp_path / "c.thd"), [], [orig[0]])


def test_a_decoder_that_holds_zero_is_told_from_one_that_holds_nothing(tmp_path, monkeypatch):
    orig = original(tmp_path, "z", "5.1", 2)
    seen = []

    def fake(cmd, **k):
        seen.append(1)
        # first decode: no warning (the stored 0 equals the held 0); second, with 0x5a stored: it names its own 00
        err = b"" if len(seen) % 2 else b"[truehd @ 0x1] Lossless check failed - expected 5a, calculated 00\n"
        return subprocess.CompletedProcess(cmd, 0, b"", err)
    monkeypatch.setattr(stitch, "audio_run", fake)
    n = orig[0][20] >> 4  # a decode of two for each presentation: the unit's substreams
    assert stitch.thd_running_check(str(tmp_path / "c.thd"), [], [orig[0]]) == [0] * n
    assert len(seen) == 2 * n
