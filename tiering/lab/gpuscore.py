"""GPU video quality scorer for labs: per-frame luma SSIM and MSE of two files, computed by an OpenCL kernel in ffmpeg
(program_opencl) on frames decoded through VA-API. Only a ~3 kB table per frame comes back to the CPU. Stdlib only.

SSIM here is luma SSIM on non-overlapping 8x8 blocks (mean over the frame); PSNR comes from the frame-mean MSE.
Frames are paired by presentation time (ffmpeg's framesync, no setpts rewriting) and every pair carries the pts of
both sides, so a frame the decoder adds or drops on one side shows as a pts mismatch instead of a silent drift.
"""
import glob
import math
import os
import resource
import subprocess
from array import array

KERNEL = r"""
__constant sampler_t S = CLK_NORMALIZED_COORDS_FALSE | CLK_ADDRESS_CLAMP_TO_EDGE | CLK_FILTER_NEAREST;
/* one work-item per 64x64 luma region: mean SSIM of its 8x8 blocks (left half of dst) and their MSE, log-coded (right half) */
__kernel void m(__write_only image2d_t dst, unsigned int index, __read_only image2d_t a, __read_only image2d_t b)
{
    int ox = get_global_id(0), oy = get_global_id(1);
    if (get_image_channel_order(dst) != CLK_R) { write_imagef(dst, (int2)(ox, oy), (float4)(0.0f)); return; }
    int rx = get_image_width(dst) / 2;
    if (ox >= rx) return;
    int W = get_image_width(a), H = get_image_height(a);
    const float L = 65472.0f / 65535.0f;
    const float C1 = (0.01f * L) * (0.01f * L), C2 = (0.03f * L) * (0.03f * L);
    float ss = 0.0f, se = 0.0f; int n = 0;
    for (int by = 0; by < 8; by++) for (int bx = 0; bx < 8; bx++) {
        int x0 = (ox * 8 + bx) * 8, y0 = (oy * 8 + by) * 8;
        if (x0 + 8 > W || y0 + 8 > H) continue;
        float sa = 0.0f, sb = 0.0f, saa = 0.0f, sbb = 0.0f, sab = 0.0f, e = 0.0f;
        for (int y = 0; y < 8; y++) for (int x = 0; x < 8; x++) {
            float va = read_imagef(a, S, (int2)(x0 + x, y0 + y)).x, vb = read_imagef(b, S, (int2)(x0 + x, y0 + y)).x;
            sa += va; sb += vb; saa += va * va; sbb += vb * vb; sab += va * vb; e += (va - vb) * (va - vb);
        }
        float ma = sa / 64.0f, mb = sb / 64.0f;
        float da = saa / 64.0f - ma * ma, db = sbb / 64.0f - mb * mb, cv = sab / 64.0f - ma * mb;
        ss += ((2.0f * ma * mb + C1) * (2.0f * cv + C2)) / ((ma * ma + mb * mb + C1) * (da + db + C2));
        se += e; n++;
    }
    float s = n ? clamp(ss / n, 0.0f, 1.0f) : 0.0f, mse = n ? se / (64.0f * n) : 0.0f;
    float enc = mse > 0.0f ? clamp((log10(mse) + 12.0f) / 12.0f, 1.0f / 65535.0f, 1.0f) : 0.0f;
    write_imagef(dst, (int2)(ox, oy), (float4)(s, 0.0f, 0.0f, 1.0f));
    write_imagef(dst, (int2)(ox + rx, oy), (float4)(enc, 0.0f, 0.0f, 1.0f));
}
"""
L = 65472 / 65535.0  # luma full scale the kernel uses
HW = ["-hwaccel", "vaapi", "-hwaccel_device", "va", "-hwaccel_output_format", "vaapi"]


class Geo:
    """Layout of the kernel's output picture for a WxH source: RX x RY regions of 64x64 luma, SSIM left, MSE right."""

    def __init__(self, w, h):
        self.w, self.h = w, h
        self.rx, self.ry = -(-w // 64), -(-h // 64)
        self.fw, self.fh = 2 * self.rx, self.ry + (self.ry & 1)
        self.ys = self.fw * self.fh * 2  # luma bytes of a p010le output frame
        self.fs = self.ys + (self.fw // 2) * (self.fh // 2) * 4
        self.nb = [[max(0, min(8, w // 8 - x * 8)) * max(0, min(8, h // 8 - y * 8)) for x in range(self.rx)] for y in range(self.ry)]
        self.nt = float(sum(map(sum, self.nb)))


def reduce_frame(buf, g):
    """(mean SSIM, MSE) of one kernel output frame: block-count weighted means over its regions"""
    v = array("H")
    v.frombytes(buf[:g.ys])
    s = e = 0.0
    for ry in range(g.ry):
        o = ry * g.fw
        for rx in range(g.rx):
            n = g.nb[ry][rx]
            if n:
                s += n * v[o + rx]
                q = v[o + g.rx + rx]
                if q:
                    e += n * 10 ** (q / 65535.0 * 12 - 12)
    return s / 65535.0 / g.nt, e / g.nt


def block_ssim_ref(a, b, c1=(0.01 * L) ** 2, c2=(0.03 * L) ** 2):
    """reference SSIM and MSE of two 8x8 blocks (lists of 64 floats in 0..1): what the kernel computes per block"""
    ma, mb = sum(a) / 64, sum(b) / 64
    da = sum(x * x for x in a) / 64 - ma * ma
    db = sum(x * x for x in b) / 64 - mb * mb
    cv = sum(x * y for x, y in zip(a, b)) / 64 - ma * mb
    return ((2 * ma * mb + c1) * (2 * cv + c2)) / ((ma * ma + mb * mb + c1) * (da + db + c2)), sum((x - y) ** 2 for x, y in zip(a, b)) / 64


def psnr(mse):
    return 99.0 if mse <= 0 else 10 * math.log10(L * L / mse)


def summ(fr):
    """(mean SSIM, PSNR of the mean MSE) over frames [(pts, ssim, mse), ...]"""
    return sum(f[1] for f in fr) / len(fr), psnr(sum(f[2] for f in fr) / len(fr))


def per_second(fr, t0):
    """frames grouped by whole seconds from t0: {second: (mean SSIM, PSNR)}"""
    out = {}
    for f in fr:
        out.setdefault(int(f[0] - t0 + 1e-6), []).append(f)
    return {k: summ(v) for k, v in out.items()}


def cpu():
    """CPU seconds used so far by this process and its children (ffmpeg, ffprobe)"""
    return sum(getattr(resource.getrusage(w), k) for w in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN) for k in ("ru_utime", "ru_stime"))


def render_node():
    return next(("/dev/dri/" + v.split("/")[-3] for v in sorted(glob.glob("/sys/class/drm/renderD*/device/vendor")) if open(v).read().strip() == "0x8086"), "/dev/dri/renderD128")


def probe(f):
    import json
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height,avg_frame_rate,pix_fmt", "-of", "json", f], capture_output=True, text=True)
    s = json.loads(r.stdout)["streams"][0]
    n, d = s["avg_frame_rate"].split("/")
    return s["width"], s["height"], float(n) / float(d), s["pix_fmt"]


def packet_times(f, ss, t):
    """video packet times in [ss, ss+t) from the container headers (no decode)"""
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "%s%%+%s" % (max(0, ss - 10), t + 20), "-show_entries", "packet=pts_time", "-of", "csv=p=0", f], capture_output=True, text=True)
    return sorted(round(float(x.split(",")[0]), 3) for x in r.stdout.split() if x.split(",")[0] not in ("", "N/A") and ss - 1e-6 <= float(x.split(",")[0]) < ss + t - 1e-6)


def decoded_times(f, ss, t, extra=(), tmp="/tmp/dec.err"):
    """pts of every frame the GPU decoder delivers for [ss, ss+t) (showinfo, nothing downloaded) and the CPU seconds"""
    c0 = cpu()
    with open(tmp, "w") as err:
        subprocess.run(["ffmpeg", "-nostdin", "-nostats", "-v", "info", "-init_hw_device", "vaapi=va:" + render_node(), *HW, *extra, "-ss", str(ss), "-i", f, "-map", "0:v:0", "-vf", "showinfo", "-t", str(t), "-fps_mode", "passthrough", "-f", "null", "-"], stderr=err)
    out = []
    for ln in open(tmp):
        if "Parsed_showinfo" in ln and " pts_time:" in ln:
            out.append(round(float(ln.split(" pts_time:")[1].split()[0]) + ss, 3))
    return out, cpu() - c0


def score(a, b, ss, t, ss_b=None, geo=None, mode="map", pool=True, rebase=False, derive=True, extra=(), tmp="/tmp/score.err"):
    """score file a against file b over [ss, ss+t) (b starts at ss_b, default ss). Returns (frames, cpu_s, rc, err_tail, info)
    where frames is [(pts, ssim, mse)] with pts the output time of the pair (= side a's frame time) and info holds the
    frame times each side delivered and how many times ffmpeg rebuilt its filter graph. mode "map" maps VA-API frames to OpenCL on the GPU (zero copy), "copy"
    moves them through RAM (slow on the CPU, only for comparison). Both sides pass scale_vaapi, which gives the kernel
    frames from one fixed surface pool even when the stream's parameter sets change (pool=False drops it). derive=False maps to the filter device instead of deriving one. rebase=True
    restarts each side's pts at 0 (setpts=PTS-STARTPTS, what lab 2727 did); the default keeps container times."""
    ss_b = ss if ss_b is None else ss_b
    g = geo or Geo(*probe(a)[:2])
    pix = "p010" if "10" in probe(a)[3] else "nv12"
    mp = ("hwmap=derive_device=opencl:mode=read" if derive else "hwmap=mode=read") if mode == "map" else "hwdownload,format=%s,hwupload" % ("p010le" if pix == "p010" else pix)
    mp = ("scale_vaapi=format=%s," % pix if pool else "") + mp
    rb = "setpts=PTS-STARTPTS," if rebase else ""
    graph = ("[0:v:0]showinfo@a,%s%s[a];[1:v:0]showinfo@b,%s%s[b];[a][b]program_opencl=source=/tmp/m.cl:kernel=m:inputs=2:size=%dx%d:shortest=1,hwdownload,format=p010le,showinfo@o[o]" % (rb, mp, rb, mp, g.fw, g.fh))
    open("/tmp/m.cl", "w").write(KERNEL)
    cmd = ["ffmpeg", "-nostdin", "-nostats", "-v", "info", "-init_hw_device", "vaapi=va:" + render_node(), "-init_hw_device", "opencl=ocl@va", "-filter_hw_device", "ocl",
           *HW, "-reinit_filter", "0", *extra, "-ss", str(ss), "-i", a, *HW, "-reinit_filter", "0", *extra, "-ss", str(ss_b), "-i", b,
           "-filter_complex", graph, "-map", "[o]", "-t", str(t), "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "p010le", "pipe:1"]
    c0 = cpu()
    err = open(tmp, "w+")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err)
    fr = []
    while True:
        buf = p.stdout.read(g.fs)
        if len(buf) < g.fs:
            break
        fr.append(reduce_frame(buf, g))
    rc = p.wait()
    err.seek(0)
    lines = err.read().splitlines()
    pts = {i: [round(float(ln.split(" pts_time:")[1].split()[0]) + (ss_b if i == "b" else ss), 3) for ln in lines if "[showinfo@%s @" % i in ln and " pts_time:" in ln] for i in "abo"}
    # the table frames and the output showinfo lines are the same frames in the same order, so the output pts label each one
    out = [(pts["o"][i], fr[i][0], fr[i][1]) for i in range(min(len(fr), len(pts["o"])))]
    info = {"a": set(pts["a"]), "b": set(pts["b"]), "reconfigs": sum("Reconfiguring filter graph" in ln for ln in lines)}
    tail = [ln for ln in lines if "showinfo@" not in ln][-3:]
    return out, cpu() - c0, rc, tail, info
