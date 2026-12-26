"""picture_guard: the rebuilt picture against the donor's own at a few moments of the stretch.

A fake grey_frames serves 64x36 pictures of a moving square on a gradient between black bars: the donor's at every
24th of a second, and ours (R) as an encode of it. The encode's first picture is the donor's first from its -ss on."""
import os
import sys
from types import SimpleNamespace

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", ".."))

from tiering.offload import stitch as sx  # noqa: E402

STEP = 1 / 24
W, H = sx.GUARD_SIZE


def pic(i, dy=0, noise=0, size=12, gain=1.0, flat=None, speed=1):
    if flat is not None:
        return bytes([flat]) * (W * H)
    x0, y0 = speed * i % (W - size), 12 + dy
    out = bytearray()
    for y in range(H):
        for x in range(W):
            v = 16 if y < 4 + dy or y >= H - 4 + dy else 60 + x + (3 * (x // 8 + y // 8) % 5) * 8
            if x0 <= x < x0 + size and y0 <= y < y0 + size:
                v = 220
            if noise:
                v += (x * 7 + y * 13 + i * 5) % (2 * noise + 1) - noise
            out.append(max(0, min(255, int(v * gain))))
    return bytes(out)


def rig(monkeypatch, enc, donor=pic, phase=0.4, **kw):
    """S whose target frame k is the donor's at k + phase pictures; enc(i) is our picture made from the donor's picture i"""
    seen = []

    def grey(path, start, dur, vf="", vi=0, keys=False, size=None, dec=None):
        seen.append((path, vf, size, dec))
        f = (lambda i: enc(i)) if path == "R" else donor
        return [(i * STEP, f(i)) for i in range(0, 400) if start <= i * STEP < start + dur]
    monkeypatch.setattr(sx, "grey_frames", grey)
    S = SimpleNamespace(fps=24, repl="D", v=dict({"w": 1920, "h": 1080, "fps": "24", "enc": "libx265", "pix_fmt": "yuv420p"}, **kw), rep={},
                        v_start=lambda k: (k + phase) * STEP - 0.3 * STEP)
    first = lambda k: -(-(k + phase - 0.3) // 1)  # noqa: E731  # the donor's first picture from the -ss on
    start_of = lambda k: (k - 0.5) * STEP  # noqa: E731
    return S, seen, first, start_of


def run(monkeypatch, make, ks=(20, 100, 180), phase=0.4, **kw):
    """make(i, first) is our picture at target frame i given the donor's index of frame 0 of the file"""
    S, seen, first, start_of = rig(monkeypatch, lambda n: make(n, first(0)), phase=phase, **kw)
    return sx.picture_guard(S, "R", list(ks), start_of), seen, S


@pytest.mark.parametrize("phase", [0.0, 0.1, 0.4, 0.45, 0.8])
def test_an_encode_of_the_donors_picture_passes_at_any_phase_of_its_frames(monkeypatch, phase):
    S, seen, first, start_of = rig(monkeypatch, None, phase=phase)
    # our frame n of the file is the donor's picture first(0) + n, a low-bitrate version of it
    enc = lambda n: pic(int(first(0)) + n, noise=3)  # noqa: E731
    S, seen, first, start_of = rig(monkeypatch, enc, phase=phase)
    why, rep = sx.picture_guard(S, "R", [20, 100, 180], start_of)
    assert why is None and len(rep["moments"]) == 3


@pytest.mark.parametrize("shift", [2, 3, -2, -3, 12, -24])
def test_a_wrong_moment_two_pictures_or_more_off_in_a_moving_scene_fails(monkeypatch, shift):
    (why, rep), seen, S = run(monkeypatch, lambda n, f: pic(int(f) + n + shift))
    assert why and "pictures away" in why and "%+d" % shift in why


@pytest.mark.parametrize("shift", [2, -2])
def test_a_wrong_moment_in_a_slow_scene_fails_though_it_scores_under_the_limit(monkeypatch, shift):
    slow = lambda i: pic(i, size=5)  # noqa: E731
    S, seen, first, start_of = rig(monkeypatch, lambda n: pic(int(first(0)) + n + shift, size=5), donor=slow)
    why, rep = sx.picture_guard(S, "R", [20, 100], start_of)
    assert rep["moments"][0]["cost"] < sx.GUARD_MAX and why and "%+d pictures away" % shift in why


@pytest.mark.parametrize("shift", [1, -1])
def test_a_picture_either_way_is_the_ss_rounding_and_passes(monkeypatch, shift):
    (why, rep), seen, S = run(monkeypatch, lambda n, f: pic(int(f) + n + shift))
    assert why is None


def test_a_picture_misplaced_by_a_pad_fails(monkeypatch):
    (why, rep), seen, S = run(monkeypatch, lambda n, f: pic(int(f) + n, dy=5))
    assert why and "differs from the donor's" in why


def test_a_wrongly_scaled_picture_fails(monkeypatch):
    (why, rep), seen, S = run(monkeypatch, lambda n, f: pic(int(f) + n, size=54))
    assert why and "differs from the donor's" in why


def test_a_damaged_picture_fails(monkeypatch):
    noise = lambda n, f: bytes((x * 31 + n * 17 + (x >> 3) * 7) % 256 for x in range(W * H))  # noqa: E731
    (why, rep), seen, S = run(monkeypatch, noise)
    assert why and "differs from the donor's" in why


def test_a_blank_picture_where_the_donor_has_one_fails(monkeypatch):
    (why, rep), seen, S = run(monkeypatch, lambda n, f: pic(0, flat=128))
    assert why and "differs from the donor's" in why


def test_a_still_scene_cannot_tell_a_shift_and_passes(monkeypatch):
    still = lambda i: pic(5)  # noqa: E731
    S, seen, first, start_of = rig(monkeypatch, lambda n: pic(5, noise=3), donor=still)
    assert sx.picture_guard(S, "R", [20, 100], start_of)[0] is None


def test_a_black_scene_and_a_fade_pass(monkeypatch):
    black = lambda i: pic(0, flat=16)  # noqa: E731
    S, seen, first, start_of = rig(monkeypatch, lambda n: pic(0, flat=16), donor=black)
    why, rep = sx.picture_guard(S, "R", [20, 100], start_of)
    assert why is None and rep["moments"] == []  # nothing to prove
    # a fade: ours is the donor's picture at a lower gain and a coarser grey
    fade = lambda i: pic(i, gain=0.15)  # noqa: E731
    S, seen, first, start_of = rig(monkeypatch, lambda n: pic(int(first(0)) + n, gain=0.15, noise=1), donor=fade)
    assert sx.picture_guard(S, "R", [20, 100], start_of)[0] is None
    # contrast and brightness of the grade do not count
    graded = lambda n: bytes(min(255, x // 2 + 30) for x in pic(int(first(0)) + n))  # noqa: E731
    S, seen, first, start_of = rig(monkeypatch, graded)
    assert sx.picture_guard(S, "R", [20, 100], start_of)[0] is None


def test_the_donor_is_read_through_the_encodes_own_filters(monkeypatch):
    tone = sx.tonemap_vf({"color_transfer": "smpte2084"}, "yuv420p10le")
    S, seen, first, start_of = rig(monkeypatch, lambda n: pic(int(first(0)) + n), pre_vf="crop=3840:1600:0:280," + tone,
                                   post_vf="pad=3840:2160:0:280:black", fit=(3840, 1600))
    sx.picture_guard(S, "R", [20], start_of)
    donor = next(x for x in seen if x[0] == "D")
    assert donor[1] == sx.video_filter(S.v) and "pad=3840:2160" in donor[1] and tone in donor[1] and donor[3] is None
    assert all(x[2] == (64, 36) for x in seen)


def test_a_gpu_encode_has_its_donor_through_the_gpu_chain_and_the_tone_map_there(monkeypatch):
    monkeypatch.setattr(sx, "gpu_frames", lambda v: True)
    monkeypatch.setattr(sx, "intel_node", lambda: "/dev/dri/x")
    tone = sx.tonemap_vf({"color_transfer": "smpte2084"}, "yuv420p10le")
    S, seen, first, start_of = rig(monkeypatch, lambda n: pic(int(first(0)) + n), pix_fmt="yuv420p10le",
                                   pre_vf="crop=3840:1600:0:280," + tone, fit=(3840, 1600))
    S.v["enc"] = "hevc_qsv"
    sx.picture_guard(S, "R", [20], start_of)
    _, vf, _, dec = next(x for x in seen if x[0] == "D")
    assert vf == sx.gpu_video_filter(S.v, "p010le") + ",hwdownload,format=nv12|p010le" and "vpp_qsv=format=p010:tonemap=1" in vf
    assert "-hwaccel_output_format" in dec and "-init_hw_device" in dec


def test_pictures_that_cannot_be_read_are_a_failed_proof(monkeypatch):
    S, seen, first, start_of = rig(monkeypatch, lambda n: pic(5))

    def broken(*a, **k):
        raise sx.ToolError("ffmpeg failed: no frames")
    monkeypatch.setattr(sx, "grey_frames", broken)
    assert "could not be read" in sx.picture_guard(S, "R", [20, 100], start_of)[0]
    monkeypatch.setattr(sx, "grey_frames", lambda *a, **k: [])
    assert sx.picture_guard(S, "R", [20], start_of)[0]


def test_fewer_pictures_than_the_donor_gives_fail(monkeypatch):
    S, seen, first, start_of = rig(monkeypatch, lambda n: pic(int(first(0)) + n))
    grey = sx.grey_frames
    monkeypatch.setattr(sx, "grey_frames", lambda path, *a, **k: grey(path, *a, **k)[:2 if path == "R" else None])
    assert "fewer pictures" in sx.picture_guard(S, "R", [20, 100], start_of)[0]


def test_the_keyframes_chosen_leave_room_for_the_pictures():
    assert sx.guard_ks([0, 48, 96, 144, 192], 200) == [0, 96, 192]
    assert sx.guard_ks([0, 48], 4) == []
    assert sx.guard_ks([30], 100) == [30]


def test_check_picture_refuses_with_the_verdict_and_keeps_the_report(monkeypatch):
    S, seen, first, start_of = rig(monkeypatch, lambda n: pic(int(first(0)) + n, dy=5))
    with pytest.raises(sx.PictureWrong, match="differs from the donor's"):
        sx.check_picture(S, "R", [20], start_of)
    assert S.rep["picture"][0]["moments"] and issubclass(sx.PictureWrong, sx.Refuse)
