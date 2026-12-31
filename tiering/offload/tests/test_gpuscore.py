"""gpuscore.py (lab GPU scorer) math on synthetic frames: pure Python, no ffmpeg, no GPU."""
import importlib.util
import io
import math
import os
import types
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
    g = gs.Geo(1920, 1080)  # 1080 = 16.875 x 64: the bottom region row has 7 of 8 block rows
    assert g.nb[0][0] == 64 and g.nb[-1][0] == 56 and g.nt == 240 * 135


def test_block_reference():
    a = [0.2 + 0.01 * (i % 8) for i in range(64)]
    assert gs.block_ssim_ref(a, a) == (1.0, 0.0) or abs(gs.block_ssim_ref(a, a)[0] - 1) < 1e-6
    s, e = gs.block_ssim_ref(a, [x + 0.1 for x in a])  # a flat brightness shift: structure intact, MSE 0.01
    assert abs(e - 0.01) < 1e-9 and 0.9 < s < 1.0
    s2, _ = gs.block_ssim_ref(a, list(reversed(a)))
    assert s2 < 0.5


def test_summary_and_per_second():
    fr = [(i / 24, 1.0 if i < 24 else 0.5, 0.0 if i < 24 else 1e-4) for i in range(48)]
    ps = gs.per_second(fr, 0)
    assert ps[0][0] == 1.0 and ps[1][0] == 0.5 and ps[0][1] == 99.0
    assert abs(gs.summ(fr)[0] - 0.75) < 1e-9


def _trace(header, packets):
    """what ffmpeg prints for sps_changes: the header's SPS, then one packet each 40 ms from 0 with its own SPS or None"""
    pre = "[trace_headers @ 0x1] "

    def sps(v):
        return [pre + "Sequence Parameter Set", pre + "0           sps_seq_parameter_set_id       1 = 0", pre + "9           general_level_idc       00000000 = %d" % v]
    err = [pre + "Extradata"] + (sps(header) if header else [])
    for p in packets:
        err += [pre + "Packet: 10 bytes, pts 0, dts 0, duration 40."] + (sps(p) if p else []) + [pre + "Slice Segment Header"]
    out = ["#tb 0: 1/1000"] + ["0, %d, %d, 40, 10, 0x0" % (i * 40, i * 40) for i in range(len(packets))]
    return types.SimpleNamespace(stdout="\n".join(out), stderr="\n".join(err))


def test_sps_change_against_the_file_header(monkeypatch):
    def run(*a):
        monkeypatch.setattr(gs.subprocess, "run", lambda *_a, **_k: _trace(*a))
    run(120, [None] * 50 + [153] + [None] * 20)  # the original keeps its SPS in the header only, the rebuilt part brings one
    assert gs.sps_changes("x", 1, 5) == [(2.0, 2.0)]
    run(120, [None] * 50 + [120] + [None] * 20)
    assert gs.sps_changes("x", 1, 5) == []
    run(None, [120] + [None] * 49 + [153])
    assert gs.sps_changes("x", 1, 5) == [(2.0, 2.0)]


def test_frame_lost_at_a_change_is_scored_through_ram(monkeypatch):
    times = [round(1 + i * 0.04, 3) for i in range(50)]

    def score(a, b, ss, t, mode="map", **_k):  # every graph on surfaces loses the frame at 2.12 s
        return [(x, 0.99, 1e-5) for x in times if ss <= x < ss + t and (mode == "ram" or x != 2.12)], 0.0, 0, [], {"a": set(), "b": set(), "reconfigs": 0}
    monkeypatch.setattr(gs, "score", score)
    monkeypatch.setattr(gs, "sps_changes", lambda f, ss, t: [(2.0, 2.0)] if f == "ours" else [])
    monkeypatch.setattr(gs, "packet_times", lambda f, ss, t: times)
    fr, _c, rc, _e, info, conf = gs.score_split("ours", "orig", 1, 2)
    assert [f[0] for f in fr] == times and info["rescued"] == [2.12] and rc == 0 and conf == 0


def test_ram_mode_asks_for_no_surfaces(monkeypatch, tmp_path):
    cmds = []

    def popen(cmd, stdout, stderr):
        cmds.append(cmd)
        return types.SimpleNamespace(stdout=io.BytesIO(), wait=lambda: 0)
    monkeypatch.setattr(gs.subprocess, "Popen", popen)
    monkeypatch.setattr(gs, "probe", lambda f: (1920, 1080, 25.0, "yuv420p10le"))
    for mode in ("map", "ram"):
        gs.score("a", "b", 1, 1, mode=mode, tmp=str(tmp_path / "err"))
    surfaces, ram = (" ".join(c) for c in cmds)
    assert surfaces.count("-hwaccel_output_format vaapi") == 2 and "hwmap" in surfaces
    assert ram.count("-hwaccel vaapi") == 2 and "-hwaccel_output_format" not in ram and "_vaapi" not in ram and "hwmap" not in ram and ram.count("format=p010le,hwupload") == 2
