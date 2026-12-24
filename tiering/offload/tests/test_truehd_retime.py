"""A TrueHD stretch encoded from another release joins the original's units: re-timed to continue its input timing,
the whole track decodes with no errors and the right length (5.1 and stereo, both joins)."""
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))
import pytest  # noqa: E402

from tiering.offload import stitch  # noqa: E402

W = 40  # samples per access unit at 48 kHz


def units(b):
    out, i = [], 0
    while i + 4 <= len(b):
        n = (int.from_bytes(b[i:i + 2], "big") & 0xFFF) * 2
        if n < 4:
            break
        out.append(b[i:i + n])
        i += n
    return out


def encode(tmp, name, layout, seconds, seed, rate_hz=48000):
    # ffmpeg's TrueHD encoder writes no 8-channel layout, so there is no real 7.1 here
    ch = {"5.1": "FL=c0|FR=c0|FC=c0|LFE=c0|BL=c0|BR=c0", "stereo": "FL=c0|FR=c0"}[layout]
    raw = tmp / (name + ".thd")
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "anoisesrc=r=%d:d=%s:a=0.2:c=pink:seed=%d" % (rate_hz, seconds, seed), "-af",
                        "pan=%s|%s,aformat=sample_fmts=s32" % (layout, ch), "-c:a", "truehd", "-strict", "-2", "-f", "truehd", str(raw)],
                       capture_output=True, text=True)
    if r.returncode:
        pytest.skip("no truehd encoder: %s" % r.stderr[:300])
    return units(raw.read_bytes())


def nib(b):
    x = 0
    for c in b:
        x ^= c >> 4 ^ c & 15
    return x


def major(u):
    return u[4:8] == bytes.fromhex("f8726fba")


def decode_errors(tmp, us):
    f = tmp / "joined.thd"
    f.write_bytes(b"".join(us))
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(f), "-f", "null", "-"], capture_output=True, text=True)
    return [x for x in r.stderr.splitlines() if x.strip()]


def test_retime_sets_the_timing_and_keeps_the_parity_that_the_header_has(tmp_path):
    us = encode(tmp_path, "o", "5.1", 2, 1)
    u = next(x for x in us[2:] if not major(x))
    for t in (0, 40, 65535, 12345):
        v = stitch.truehd_retime(u, t)
        assert stitch.truehd_timing(v) == t and len(v) == len(u) and v[4:] == u[4:]
        assert nib(v[:6]) == nib(u[:6])  # the parity nibble moves with the timing: the XOR the encoder made stays
    assert stitch.truehd_retime(u, stitch.truehd_timing(u)) == u


@pytest.mark.parametrize("o_layout,d_layout", [("5.1", "5.1"), ("stereo", "stereo")])  # another layout is encoded to the original's first (test_truehd_encode)
def test_a_stretch_from_another_encode_joins_both_seams_and_decodes_clean(tmp_path, o_layout, d_layout):
    orig = encode(tmp_path, "o", o_layout, 6, 1)
    don = encode(tmp_path, "d", d_layout, 6, 2)
    sync = [i for i, u in enumerate(orig) if major(u)]
    a = sync[len(sync) // 3]            # the stretch starts on the original's sync
    b = sync[len(sync) // 3 + 4]        # and the original resumes on its next sync
    start = next(i for i, u in enumerate(don) if major(u))
    n = b - a
    stretch = [stitch.truehd_retime(don[start + i], stitch.truehd_timing(orig[a - 1]) + W * (i + 1)) for i in range(n)]
    joined = orig[:a] + stretch + orig[b:]
    assert len(joined) == len(orig)
    # the host decoder tolerates a timing jump, the production one does not: pin the invariant itself, at both joins
    tm = [stitch.truehd_timing(u) for u in joined]
    assert all((y - x) % 65536 == W for x, y in zip(tm, tm[1:]))
    assert decode_errors(tmp_path, joined) == []
    pcm = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(tmp_path / "joined.thd"), "-ac", "1", "-f", "s16le", "-"],
                         capture_output=True).stdout
    assert abs(len(pcm) // 2 - len(orig) * W) <= 2 * W  # no gap, no overlap: the original's length to within a unit or two
