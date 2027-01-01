"""GPU video quality scorer for labs: per-frame luma SSIM and MSE of two files, computed by an OpenCL kernel in ffmpeg
(program_opencl) on frames decoded through VA-API. Only a ~3 kB table per frame comes back to the CPU. Stdlib only.

SSIM here is luma SSIM on non-overlapping 8x8 blocks (mean over the frame); PSNR comes from the frame-mean MSE.
Frames are paired by presentation time (ffmpeg's framesync, no setpts rewriting) and every pair carries the pts of
both sides, so a frame the decoder adds or drops on one side shows as a pts mismatch instead of a silent drift.
"""
import glob
import re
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
    for d in sorted(glob.glob("/sys/class/drm/renderD*")):  # the chip built into the processor, by its PCI address; never a card
        if os.path.basename(os.path.realpath(d + "/device")) == "0000:00:02.0":
            return "/dev/dri/" + os.path.basename(d)
    raise SystemExit("no render node of the built-in chip (PCI 0000:00:02.0)")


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
    moves them through RAM (slow on the CPU, only for comparison), "ram" has the decoder deliver them in RAM: without a frame
    pool that changes with the parameter sets ffmpeg does not rebuild the graph. Both sides pass scale_vaapi, which gives the kernel
    frames from one fixed surface pool even when the stream's parameter sets change (pool=False drops it). derive=False maps to the filter device instead of deriving one. rebase=True
    restarts each side's pts at 0 (setpts=PTS-STARTPTS, what lab 2727 did); the default keeps container times."""
    ss_b = ss if ss_b is None else ss_b
    g = geo or Geo(*probe(a)[:2])
    pix = "p010" if "10" in probe(a)[3] else "nv12"
    mp = ("hwmap=derive_device=opencl:mode=read" if derive else "hwmap=mode=read") if mode == "map" else "hwdownload,format=%s,hwupload" % ("p010le" if pix == "p010" else pix)
    mp = ("scale_vaapi=format=%s," % pix if pool else "") + mp
    hw = HW
    if mode == "ram":
        hw, mp = HW[:4], "format=%s,hwupload" % ("p010le" if pix == "p010" else pix)
    rb = "setpts=PTS-STARTPTS," if rebase else ""
    graph = ("[0:v:0]showinfo@a,%s%s[a];[1:v:0]showinfo@b,%s%s[b];[a][b]program_opencl=source=/tmp/m.cl:kernel=m:inputs=2:size=%dx%d:shortest=1,hwdownload,format=p010le,showinfo@o[o]" % (rb, mp, rb, mp, g.fw, g.fh))
    open("/tmp/m.cl", "w").write(KERNEL)
    cmd = ["ffmpeg", "-nostdin", "-nostats", "-v", "info", "-init_hw_device", "vaapi=va:" + render_node(), "-init_hw_device", "opencl=ocl@va", "-filter_hw_device", "ocl",
           *hw, "-reinit_filter", "0", *extra, "-ss", str(ss), "-i", a, *hw, "-reinit_filter", "0", *extra, "-ss", str(ss_b), "-i", b,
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


def sps_changes(f, ss, t):
    """[(cut, seek)] for each packet in (ss, ss+t) whose SPS differs from the last one seen: seek is that packet's pts (the
    new IDR, where a seek lands on its own SPS) and cut is the earliest pts of it and the 8 packets after it (leading
    pictures are decoded after the IDR but shown before it, with the new SPS). Frames from cut on belong to the new SPS. Container parsing only (ffmpeg -c copy with
    trace_headers, packet times from framecrc on the same pass): no decode. Trace "Packet:" lines and framecrc lines are the
    same packets in the same order; counts that differ raise, so a wrong match cannot pass quietly."""
    lo, span = max(0, ss - 5), t + 10
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "debug", "-copyts", "-ss", str(lo), "-t", str(span), "-i", f, "-map", "0:v:0", "-c", "copy", "-bsf:v", "trace_headers", "-f", "framecrc", "-"], capture_output=True, text=True)
    tb = 1.0
    times = []
    for ln in r.stdout.splitlines():
        if ln.startswith("#tb"):
            n, d = ln.split(":")[1].split("/")
            tb = float(n) / float(d)
        elif ln[:1].isdigit():
            times.append(round(int(ln.split(",")[2]) * tb, 3))
    sps, cur, last = [], None, None
    for ln in r.stderr.splitlines():
        if "trace_headers" not in ln:
            continue
        body = re.sub(r"^\[[^\]]*\]\s*", "", ln)
        if body.startswith("Packet:"):
            sps.append(None)
            cur = None
        elif body == "Sequence Parameter Set":
            cur = []
            if sps:
                sps[-1] = cur
            else:
                last = cur  # the file header's: a stretch may be the first with sets of its own
        elif cur is not None and re.match(r"\d+\s", body):
            cur.append(re.sub(r"^\d+\s+", "", body))
        else:
            cur = None
    if len(sps) != len(times):
        raise RuntimeError("trace packets %d != framecrc packets %d" % (len(sps), len(times)))
    out = []
    for i, (tm, x) in enumerate(zip(times, sps)):
        if x is not None:
            c = tm
            if last is not None and x != last and ss < c < ss + t:
                out.append((c, tm))
            last = x
    return sorted(set(out))


def score_split(a, b, ss, t, ss_b=None, geo=None, **kw):
    """score() once per stretch between parameter-set changes, so no filter graph rebuild happens inside a run (a rebuild
    drops the frames waiting in the sync). Splits are keyframes where either file's SPS changes; with a shifted b (ss_b)
    no split is made. Returns (frames, cpu_s, rc, err_tail, info, conf); conf counts pts scored twice with different values."""
    cuts = [] if ss_b not in (None, ss) else sorted(set(sps_changes(a, ss, t)) | set(sps_changes(b, ss, t)))
    # Segment i seeks to the IDR of its parameter-set change (-noaccurate_seek: no frame trimmed, so the leading pictures shown
    # just before the IDR are decoded by the segment that owns their SPS). A segment keeps the frames from the first one it
    # produced up to the first one the next segment produced.
    seeks = [ss] + [p for _, p in cuts]
    ends = [p for _, p in cuts] + [ss + t]
    cpu_s, rc, tail = 0.0, 0, []
    info = {"a": set(), "b": set(), "reconfigs": 0, "segments": len(seeks), "seg": [], "retries": []}
    seen, conf = {}, 0
    # a segment that crashes (rc -11 in the VA-API/OpenCL path, always at the same frame) is rerun with another graph variant;
    # every scored pair is exact (frames pair by equal pts), so the union of all runs is safe and conf counts any disagreement
    variants = ({}, {"pool": False}, {"derive": False}, {"extra": ("-extra_hw_frames", "24")})
    for k, (sk, end) in enumerate(zip(seeks, ends)):
        for vi, v in enumerate(variants):
            ex = (("-noaccurate_seek",) if k else ()) + tuple(v.get("extra", ()))
            kw2 = {x: y for x, y in {**kw, **v}.items() if x != "extra"}
            fr, c, r, e, i = score(a, b, sk, round(end - sk + (0.1 if cuts else 0), 3), ss_b=None if ss_b is None else ss_b + (sk - ss), geo=geo, extra=ex, **kw2)
            cpu_s += c
            if r == 0:
                break
        if vi:
            info["retries"].append((sk, vi, r))
        rc, tail = rc or r, tail or e
        info["a"] |= i["a"]; info["b"] |= i["b"]; info["reconfigs"] += i["reconfigs"]
        info["seg"].append((sk, end, len(fr), r))
        for f in fr:
            if not ss - 1e-6 <= f[0] < ss + t - 1e-6:
                continue
            if f[0] in seen and seen[f[0]] != f:
                conf += 1
            seen.setdefault(f[0], f)
    # rescue: a frame the segment runs did not deliver (the one held when ffmpeg rebuilt the graph) is scored alone, through
    # RAM: a seek can land before the parameter-set change, and a graph rebuilt there loses the same frame again (lab 4896)
    if ss_b in (None, ss):
        info["rescued"] = []
        for x in [x for x in packet_times(a, ss, t) if x not in seen]:
            for _ in range(2):
                fr, c, r, e, i = score(a, b, round(x - 0.001, 3), 0.045, geo=geo, **{**{k: v for k, v in kw.items() if k != "extra"}, "mode": "ram"})
                cpu_s += c
                got = [f for f in fr if abs(f[0] - x) < 1e-6]
                if got:
                    seen.setdefault(x, got[0])
                    info["rescued"].append(x)
                    break
    return [seen[k] for k in sorted(seen)], cpu_s, rc, tail, info, conf


def account(fr, pk, ss, t, info=None):
    """Reconcile scored frames against the video packet times of [ss, ss+t): scored + lost == packets. Frames are
    aligned by pts, never by index: ffmpeg's framesync pairs frames of equal time. A frame is lost when ffmpeg rebuilds
    its filter graph (the decoder's frame pool changes at a parameter-set change, and the frame waiting in the sync is
    dropped). Returns (frames inside the window, lost pts, extra pts)."""
    inside = [f for f in fr if ss - 1e-6 <= f[0] < ss + t - 1e-6]
    got = {f[0] for f in inside}
    return inside, [x for x in pk if x not in got], sorted(got - set(pk))


def encode_gpu(src, ss, t, kbps, out, tmp="/tmp/enc.err"):
    """GPU encode of t seconds of src at kbps (hevc_qsv, else hevc_vaapi); returns the encoder used or None"""
    node = render_node()
    for enc, dev, vf in (("hevc_qsv", ["-init_hw_device", "vaapi=va:" + node, "-init_hw_device", "qsv=qs@va", "-filter_hw_device", "qs"], "hwmap=derive_device=qsv,format=qsv"),
                         ("hevc_vaapi", ["-init_hw_device", "vaapi=va:" + node], "null")):
        cmd = ["ffmpeg", "-nostdin", "-nostats", "-v", "error", "-y", *dev, *HW, "-ss", str(ss), "-i", src, "-t", str(t), "-an", "-sn", "-map", "0:v:0",
               "-vf", vf, "-c:v", enc, "-b:v", "%dk" % kbps, "-maxrate", "%dk" % kbps, "-bufsize", "%dk" % (2 * kbps), out]
        with open(tmp, "w") as err:
            if subprocess.run(cmd, stderr=err).returncode == 0 and os.path.getsize(out) > 1000:
                return enc
    return None


def selfcheck(orig, reb, say=print, geo=None, fps=None):
    """The checks every scorer run must pass before a number counts. orig and reb are files with the same timeline.
    Returns (all passed, {name: bool})."""
    w, h, f, _ = probe(orig)
    g, fps = geo or Geo(w, h), fps or f
    res = {}
    eq = lambda fr: all(x[1] > 0.99999 and x[2] == 0 for x in fr)
    def run(a, b, ss, t, ss_b=None):
        fr, c, rc, e, info, conf = score_split(a, b, ss, t, ss_b=ss_b, geo=g)
        info["conf"] = conf
        pk = packet_times(a, ss, t)
        fr, lost, extra = account(fr, pk, ss, t)
        return fr, lost, extra, pk, c, rc, e, info
    # a: the original against itself at two offsets, 60 s each, twice: every frame equal, no frame lost, runs identical
    ok = True
    for ss in (300, 1500):
        runs = [run(orig, orig, ss, 60) for _ in range(2)]
        r = runs[0]
        same = runs[0][0] == runs[1][0]
        good = all(x[5] == 0 and x[0] and eq(x[0]) and not x[1] and not x[2] for x in runs) and same
        ok &= good
        say("CHECK a original vs itself at %d s, 60 s x2: rc %s, frames %s of %d packets, lost %d, unequal %d, runs identical %s, cpu %.1fs  %s" % (
            ss, [x[5] for x in runs], [len(x[0]) for x in runs], len(r[3]), len(r[1]), sum(1 for x in r[0] if not (x[1] > 0.99999 and x[2] == 0)), same, r[4], "PASS" if good else "FAIL"))
    res["a"] = ok
    # b: the rebuilt file against itself across its rate-run boundaries (parameter-set changes), twice
    runs = [run(reb, reb, 1180, 60) for _ in range(2)]
    r = runs[0]
    same = runs[0][0] == runs[1][0] and not any(x[7]["conf"] for x in runs)
    rb = r[7]["reconfigs"]
    good = all(x[5] == 0 and x[0] and eq(x[0]) and not x[2] and not x[1] for x in runs) and same
    res["b"] = good
    say("CHECK b rebuilt vs itself at 1180 s, 60 s x2: rc %s, frames %s of %d packets, lost %d (filter graph rebuilds inside runs %d), unequal %d, runs identical %s, cpu %.1fs (one pass per segment, %d segments)  %s" % (
        [x[5] for x in runs], [len(x[0]) for x in runs], len(r[3]), len(r[1]), rb, sum(1 for x in r[0] if not (x[1] > 0.99999 and x[2] == 0)), same, r[4], r[7]["segments"], "PASS" if good else "FAIL"))
    say("   lost times:", " ".join("%.3f" % x for x in r[1][:40]), "| segments rerun with another graph variant (seek, variant, rc):", r[7]["retries"], "| frames rescued alone:", r[7].get("rescued"))
    # c: a 1-frame and a 1 s offset score clearly lower
    base = summ(run(orig, orig, 1100, 4)[0])[0]
    one = run(orig, orig, 1100, 4, ss_b=1100 + 1 / fps)
    sec = run(orig, orig, 1100, 4, ss_b=1101)
    s1, s2 = (summ(x[0])[0] if x[0] else 1.0 for x in (one, sec))
    res["c"] = one[5] == 0 and sec[5] == 0 and s1 < base - 0.01 and s2 < base - 0.01
    say("CHECK c offsets: same %.5f, 1 frame later %.4f, 1 s later %.4f (must be below same by 0.01)  %s" % (base, s1, s2, "PASS" if res["c"] else "FAIL"))
    # d: packet counts and alignment, original and rebuilt, same window
    po, pr = packet_times(orig, 1180, 60), packet_times(reb, 1180, 60)
    fo = run(orig, orig, 1180, 60)
    res["d"] = po == pr and len(fo[0]) == len(po) and not fo[1] and r[7]["a"] >= {x[0] for x in r[0]} and r[7]["b"] >= {x[0] for x in r[0]}
    say("CHECK d packets original %d, rebuilt %d (times equal %s); original scored %d frames; every scored pair's time is a frame time of both sides: %s; "
        "aligned by pts (frames paired when their times are equal), not by index  %s" % (len(po), len(pr), po == pr, len(fo[0]), r[7]["a"] >= {x[0] for x in r[0]} and r[7]["b"] >= {x[0] for x in r[0]}, "PASS" if res["d"] else "FAIL"))
    # e: a very low bitrate 10 s GPU encode scores below a high one
    out = []
    for kb in (150, 15000):
        enc = encode_gpu(orig, 1100, 10, kb, "/tmp/e%d.mkv" % kb)
        fr = run(orig, "/tmp/e%d.mkv" % kb, 1100, 10, ss_b=0) if enc else None
        out.append((kb, enc, fr))
    ok = all(o[2] and o[2][5] == 0 and o[2][0] for o in out)
    lo, hi = (summ(o[2][0])[0] if ok else 0 for o in out)
    res["e"] = ok and lo < hi - 0.02
    say("CHECK e 10 s GPU encodes (%s): 150 kb/s SSIM %.4f, 15000 kb/s SSIM %.4f (low must be below high by 0.02)  %s" % (
        "/".join(sorted({o[1] or "none" for o in out})), lo, hi, "PASS" if res["e"] else "FAIL"))
    return all(res.values()), res


def window_report(a, b, ss, t, geo=None, **kw):
    """score a against b over [ss, ss+t): dict with mean SSIM, PSNR, per-second SSIM, worst second, frames, lost, cpu"""
    g = geo or Geo(*probe(a)[:2])
    fr, c, rc, e, info, conf = score_split(a, b, ss, t, geo=g, **kw)
    fr, lost, extra = account(fr, packet_times(a, ss, t), ss, t)
    if rc or not fr:
        return {"rc": rc, "err": e, "frames": len(fr), "cpu": c, "conf": conf}
    ps = per_second(fr, ss)
    w = min(ps, key=lambda k: ps[k][0])
    m = summ(fr)
    return {"rc": rc, "frames": len(fr), "lost": lost, "extra": extra, "ssim": m[0], "psnr": m[1], "sec": {k: v[0] for k, v in ps.items()},
            "worst": (ss + w, ps[w][0]), "cpu": c, "reconfigs": info["reconfigs"],
            # pts whose value differs between merged passes: one pass paired the wrong frames there, so the number is suspect
            "conf": conf}
