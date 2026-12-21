"""gpuscore.py (lab GPU scorer) math on synthetic frames: pure Python, no ffmpeg, no GPU."""
import importlib.util
import math
import os
from array import array

_spec = importlib.util.spec_from_file_location("gpuscore", os.path.join(os.path.dirname(__file__), "..", "..", "lab", "gpuscore.py"))
gs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gs)


def frame(g, ssim, mse):
    """a kernel output frame with every region at one SSIM and one MSE (log-coded like the kernel)"""
    enc = 0 if mse <= 0 else round(min(1.0, max(1 / 65535, (math.log10(mse) + 12) / 12)) * 65535)
    y = array("H", [0] * (g.fw * g.fh))
    for ry in range(g.ry):
        for rx in range(g.rx):
            y[ry * g.fw + rx] = round(ssim * 65535)
            y[ry * g.fw + g.rx + rx] = enc
    return y.tobytes() + bytes(g.fs - g.ys)


def test_reduce_identical_and_known_mse():
    g = gs.Geo(1920, 1080)
    s, e = gs.reduce_frame(frame(g, 1.0, 0), g)
    assert s > 0.99999 and e == 0
    s, e = gs.reduce_frame(frame(g, 0.5, 1e-4), g)
    assert abs(s - 0.5) < 1e-4 and abs(e - 1e-4) / 1e-4 < 1e-3
    assert abs(gs.psnr(1e-4) - 10 * math.log10(gs.L ** 2 / 1e-4)) < 1e-9 and gs.psnr(0) == 99.0


def test_partial_regions_weighted_by_block_count():
    g = gs.Geo(1920, 1080)  # 1080 = 16.875 x 64: the bottom row of regions has 1 block row of 8, not 8
    assert g.nb[0][0] == 64 and g.nb[-1][0] == 8 and g.nt == 240 * 135


def test_block_reference():
    a = [0.2 + 0.01 * (i % 8) for i in range(64)]
    assert gs.block_ssim_ref(a, a) == (1.0, 0.0) or abs(gs.block_ssim_ref(a, a)[0] - 1) < 1e-6
    s, e = gs.block_ssim_ref(a, [x + 0.1 for x in a])  # a flat brightness shift: structure intact, MSE 0.01
    assert abs(e - 0.01) < 1e-9 and 0.9 < s < 1.0
    s2, _ = gs.block_ssim_ref(a, list(reversed(a)))
    assert s2 < 0.5


def test_summary_and_per_second():
    fr = [(i / 24, i / 24, 1.0 if i < 24 else 0.5, 0.0 if i < 24 else 1e-4) for i in range(48)]
    ps = gs.per_second(fr, 0)
    assert ps[0][0] == 1.0 and ps[1][0] == 0.5 and ps[0][1] == 99.0
    assert abs(gs.summ(fr)[0] - 0.75) < 1e-9
