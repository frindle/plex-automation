"""Replay of the CPU video encodes the offload tests ask of ffmpeg, x265, x264 and vopenc.

The suite must not encode video on the CPU where it runs (our own machines). conftest puts launchers named
ffmpeg, x265, x264 and vopenc first on PATH for the whole session; each runs this file. A call that is not a
CPU video encode (a decode, -c copy, -f null, framemd5, y4m, an image, ffprobe-like queries) goes to the real
ffmpeg untouched. A call that is one gets its recorded result from tests/clips: the same bytes as the output
files, stdout and stderr, and the same exit code. A call with no recording exits 97 and never encodes.

Key of a call: sha256 over the tool, its argv with every input file named by its content hash and every output
file by its position (temp dirs differ between runs), and the bytes on stdin. Record with TIERING_CLIP_RECORD=1
(needs the real encoders; see clips/README.md). TIERING_CLIP_LOG=<file> appends a JSON line per call.
"""
import atexit
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CLIPS = os.environ.get("TIERING_CLIP_DIR") or os.path.join(HERE, "clips")
TOOLS = ("ffmpeg", "x265", "x264", "vopenc")
MISS_RC = 97
SYSTEM = ("/dev/", "/proc/", "/sys/")  # every other input path is keyed by its content, wherever the runner lives

# ffmpeg options that take no value (anything else takes the next argument)
NOARG = {"-y", "-n", "-nostdin", "-stdin", "-nostats", "-stats", "-hide_banner", "-an", "-vn", "-sn", "-dn", "-shortest",
         "-xerror", "-benchmark", "-copyts", "-start_at_zero", "-bitexact", "-ignore_unknown", "-accurate_seek",
         "-noaccurate_seek", "-autorotate", "-noautorotate", "-re", "-dump", "-hex", "-copyinkf", "-fdebug"}
NOT_ENCODER = {"copy", "rawvideo", "wrapped_avframe", "png", "mjpeg", "bmp", "ppm", "pgm", "pam", "tiff", "gif", "apng", "none"}
HW = re.compile(r"nvenc|qsv|vaapi|videotoolbox|amf|v4l2m2m|omx|mediacodec|_mf$|cuvid|vulkan|_cuda|nvdec")
# a video output with no codec named gets ffmpeg's default CPU encoder, unless it is one of these
NO_VIDEO_FMT = {"null", "md5", "framemd5", "hash", "framehash", "crc", "framecrc", "image2", "rawvideo", "yuv4mpegpipe", "wav",
                "flac", "mp3", "mp2", "ac3", "eac3", "truehd", "s16le", "s32le", "f32le", "data", "srt", "ass", "webvtt", "ffmetadata", "mka"}
NO_VIDEO_EXT = {"png", "jpg", "jpeg", "bmp", "ppm", "pgm", "tif", "tiff", "y4m", "yuv", "raw", "pcm", "wav", "flac", "mp3", "mp2", "ac3",
                "eac3", "thd", "dts", "aac", "m4a", "mka", "opus", "ogg", "srt", "ass", "vtt", "txt", "json", "md5", "null", "log"}
CONTAINER_EXT = {"mkv", "mp4", "avi", "mov", "ts", "m2ts", "webm", "m4v", "mpg", "mpeg", "ivf", "hevc", "h264", "h265", "obu"}

# Backstop that does not trust parse_ffmpeg: any codec option anywhere in argv naming one of these is refused before the real ffmpeg runs
CPU_VIDEO_ENCODERS = {"libx264", "libx264rgb", "libx265", "libsvtav1", "libaom-av1", "librav1e", "libvpx", "libvpx-vp9", "libxvid",
                      "mpeg4", "mpeg2video", "mpeg1video", "libopenh264", "prores", "prores_ks", "prores_aw", "dnxhd", "ffv1",
                      "huffyuv", "mjpeg", "libtheora", "h263", "h263p", "msmpeg4", "msmpeg4v2", "wmv1", "wmv2", "flv"}
# these names are decoders too: before an -i they are an input option and fine
DECODES_TOO = {"mpeg4", "mpeg2video", "mpeg1video", "prores", "dnxhd", "ffv1", "huffyuv", "mjpeg", "h263", "msmpeg4", "msmpeg4v2",
               "wmv1", "wmv2", "flv", "libaom-av1", "libvpx", "libvpx-vp9", "libopenh264"}
CODEC_OPT = re.compile(r"-(?:c|codec|vcodec)(?::[A-Za-z0-9_:]+)?")
MEDIA_NAME = re.compile(r"\.[A-Za-z0-9]{2,5}$")
BACKSTOP_RC = 98
VIDEO_OUT = re.compile(r"\.(mkv|mp4|avi|mov|ts|webm|hevc|h264|ivf|m4v)$")
KEEPS_VIDEO = re.compile(r"copy|[a-z0-9_]*(nvenc|qsv|vaapi)")


def cpu_encoder_named(argv):
    """the first CPU video encoder any codec option of argv names, else None (rawvideo and copy are fine)"""
    last_i = max([n for n, t in enumerate(argv) if t == "-i"] or [-1])
    for n, t in enumerate(argv[:-1]):
        v = argv[n + 1].lower()
        if not CODEC_OPT.fullmatch(t) or v not in CPU_VIDEO_ENCODERS:
            continue
        if v in DECODES_TOO and n < last_i:
            # a decoder choice if the next -i comes before anything that looks like an output file
            nxt = next(m for m in range(n, len(argv)) if argv[m] == "-i")
            if not any(MEDIA_NAME.search(x) or x in ("-", "pipe:1") for x in argv[n + 2:nxt]):
                continue
        return v
    return None


def default_encode(argv):
    """the replay guard's second check: a video file last with no copy or GPU video codec and no -vn makes ffmpeg pick a CPU encoder"""
    last_i = max([n for n, t in enumerate(argv) if t == "-i"] or [0])
    rest = argv[last_i + 1:]
    if not VIDEO_OUT.search(argv[-1].lower()) or "-vn" in rest:
        return False
    return not any(t in ("-c", "-c:v", "-codec", "-codec:v", "-vcodec") and KEEPS_VIDEO.fullmatch(v.lower()) for t, v in zip(rest, rest[1:]))


def parse_ffmpeg(argv):
    """(inputs, outputs): outputs are (path, options before it since the last input or output, index in argv)"""
    inputs, outputs, cur, i = [], [], [], 1
    while i < len(argv):
        t = argv[i]
        nxt = argv[i + 1] if i + 1 < len(argv) else None
        if t.startswith("-") and len(t) > 1 and not re.fullmatch(r"-\d+(\.\d+)?", t):
            if t == "-i":
                inputs.append(nxt or "")
                cur, i = [], i + 2
            elif t in NOARG:
                cur.append((t, None))
                i += 1
            else:
                cur.append((t, nxt))
                i += 2
        else:
            outputs.append((t, cur, i))
            cur, i = [], i + 1
    return inputs, outputs


def cpu_encoder(name):
    return bool(name) and name not in NOT_ENCODER and not HW.search(name)


def is_cpu_video_encode(path, opts):
    """does this output make ffmpeg encode video on the CPU: an encoder named for it, or a video output with none named"""
    spec = gspec = fmt = None
    for k, v in opts:
        if k == "-vn":
            return False
        if k == "-f":
            fmt = v
        elif k in ("-c", "-codec"):
            gspec = v
        elif k == "-vcodec" or re.fullmatch(r"-(?:c|codec):[vV](?::\d+)?", k):
            spec = v
    spec = spec or gspec
    if spec:
        return cpu_encoder(spec)
    ext = os.path.splitext(path)[1].lstrip(".").lower()
    return fmt not in NO_VIDEO_FMT and ext not in NO_VIDEO_EXT


def encodes(argv):
    return any(is_cpu_video_encode(o, opts) for o, opts, _ in parse_ffmpeg(argv)[1])


def _is_stdio(p):
    return p == "-" or p.startswith("pipe:") or p == "/dev/null" or p == "/dev/stdin"


def sha_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def call_shape(argv):
    """(output paths, reads stdin) of a call to one of the tools"""
    tool = argv[0]
    if tool == "ffmpeg":
        inputs, outputs = parse_ffmpeg(argv)
        return [o for o, _, _ in outputs if not _is_stdio(o)], any(i in ("-", "pipe:", "pipe:0", "/dev/stdin") for i in inputs)
    if tool == "vopenc":
        return [argv[2], argv[2] + ".extra"] if len(argv) > 2 else [], True
    outs = [argv[i + 1] for i, a in enumerate(argv[:-1]) if a in ("-o", "--output") and not _is_stdio(argv[i + 1])]
    return outs, "-" in argv[1:]


POOLS = re.compile(r"(?<![\w-])pools=\d+")


def normalize(argv, outs):
    """(argv with files named by content hash or output position, {placeholder: path})"""
    names, by_ph = {}, {}
    for p in outs:
        ph = "{OUT%d}%s" % (len(names), os.path.splitext(p)[1])
        names[p], by_ph[ph] = ph, p

    def one(t):
        if t in names:
            return names[t]
        if t and not t.startswith(SYSTEM) and os.path.isfile(t):
            return "{IN:%s}%s" % (sha_file(t), os.path.splitext(t)[1])
        return None

    res = argv[:1]
    for i, t in enumerate(argv[1:], 1):
        if argv[i - 1] == "--pools":  # x265's pool follows the CPU count (stitch.x265_threads): not part of the key
            res.append("N")
            continue
        r = one(t)
        if r is None and "=" in t:
            k, v = t.split("=", 1)
            r = one(v) and k + "=" + one(v)
        res.append(POOLS.sub("pools=N", r or t))
    return res, by_ph


def _blob(sha):
    return os.path.join(CLIPS, "blob", sha)


def _put(data):
    sha = hashlib.sha256(data).hexdigest()
    p = _blob(sha)
    if not os.path.exists(p):
        _atomic(p, data)
    return sha


def _atomic(path, data, first_wins=False):
    """first_wins: a key two workers record at once (an encoder's bytes can differ per run) keeps the first meta, so
    every later key derived from its outputs is the one the replay computes"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "wb") as f:
        f.write(data)
    if first_wins:
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass
        os.unlink(tmp)
    else:
        os.replace(tmp, path)


def log(**kw):
    p = os.environ.get("TIERING_CLIP_LOG")
    if p:
        fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, (json.dumps(kw) + "\n").encode())
        finally:
            os.close(fd)


def real_tool(tool):
    shim = os.path.realpath(os.environ.get("TIERING_CLIP_SHIM_DIR", "/nonexistent"))
    path = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if os.path.realpath(p) != shim)
    return shutil.which(tool, path=path)


def passthrough(argv):
    if argv[0] != "ffmpeg":  # x265, x264 and vopenc encode by definition: a miss is never a pass-through
        sys.stderr.write("clipshim: %s is an encoder and has no recording\n" % argv[0])
        sys.exit(MISS_RC)
    bad = cpu_encoder_named(argv)
    if bad:
        sys.stderr.write("clipshim: backstop refuses to run the real ffmpeg: a codec option names the CPU video encoder %s: %s\n"
                         % (bad, " ".join(argv)))
        sys.exit(BACKSTOP_RC)
    if default_encode(argv):
        sys.stderr.write("clipshim: backstop refuses to run the real ffmpeg: a video output with no copy or GPU codec: %s\n" % " ".join(argv))
        sys.exit(BACKSTOP_RC)
    real = real_tool(argv[0])
    if not real:
        sys.stderr.write("clipshim: no real %s on PATH\n" % argv[0])
        sys.exit(127)
    args = list(argv)
    if argv[0] == "ffmpeg":  # a muxed file with no random segment uid or date, so a later encode's key is the same every run
        for o, opts, i in sorted(parse_ffmpeg(argv)[1], key=lambda x: -x[2]):
            ext = os.path.splitext(o)[1].lstrip(".").lower()
            fmt = dict(opts).get("-f")
            if ext in CONTAINER_EXT and not _is_stdio(o) and fmt not in NO_VIDEO_FMT and "-fflags" not in dict(opts):
                args[i:i] = ["-fflags", "+bitexact"]
    log(ev="exec", argv=argv)
    sys.stdout.flush()
    os.execv(real, [real] + args[1:])


def main(tool, args):
    argv = [tool] + list(args)
    if tool == "ffmpeg" and not encodes(argv):
        passthrough(argv)
    outs, reads = call_shape(argv)
    stdin = sys.stdin.buffer.read() if reads and not sys.stdin.isatty() else None
    norm, by_ph = normalize(argv, outs)
    key = hashlib.sha256(json.dumps([norm, hashlib.sha256(stdin).hexdigest() if stdin is not None else None]).encode()).hexdigest()[:40]
    meta_path = os.path.join(CLIPS, "meta", key + ".json")
    paths = {v: k for k, v in by_ph.items()}
    if not os.path.exists(meta_path):
        if not os.environ.get("TIERING_CLIP_RECORD"):
            log(ev="miss", key=key, argv=norm)
            sys.stderr.write("clipshim: no recorded clip for this %s encode (key %s): %s\nThe suite never encodes on the CPU. "
                             "Record it with TIERING_CLIP_RECORD=1 (tiering/offload/tests/clips/README.md).\n"
                             % (tool, key, " ".join(norm)))
            sys.exit(MISS_RC)
        record(tool, argv, key, meta_path, norm, outs, paths, stdin)
    else:
        log(ev="hit", key=key, argv=norm)
    replay(json.load(open(meta_path)), by_ph, paths)


def record(tool, argv, key, meta_path, norm, outs, paths, stdin):
    real = real_tool(tool)
    if not real:
        sys.stderr.write("clipshim: recording needs the real %s on PATH\n" % tool)
        sys.exit(127)
    log(ev="record", key=key, argv=norm)
    r = subprocess.run([real] + argv[1:], input=stdin, stdin=subprocess.DEVNULL if stdin is None else None, capture_output=True)
    err = r.stderr
    for p in sorted(paths, key=len, reverse=True):
        err = err.replace(p.encode(), paths[p].encode())
    meta = {"argv": norm, "rc": r.returncode, "stdout": _put(r.stdout) if r.stdout else None, "stderr": _put(err) if err else None,
            "outs": [[paths[p], _put(open(p, "rb").read())] for p in outs if os.path.isfile(p)]}
    _atomic(meta_path, json.dumps(meta, indent=1).encode(), first_wins=True)


def replay(meta, by_ph, paths):
    for ph, sha in meta["outs"]:
        p = by_ph[ph]
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        shutil.copyfile(_blob(sha), p)
    if meta["stdout"]:
        sys.stdout.buffer.write(open(_blob(meta["stdout"]), "rb").read())
        sys.stdout.buffer.flush()
    if meta["stderr"]:
        err = open(_blob(meta["stderr"]), "rb").read()
        for p in sorted(by_ph, key=len, reverse=True):
            err = err.replace(p.encode(), by_ph[p].encode())
        sys.stderr.buffer.write(err)
        sys.stderr.buffer.flush()
    sys.exit(meta["rc"])


def install():
    """Launchers for the tools first on PATH, for this process and its children; removed at exit."""
    d = os.environ.get("TIERING_CLIP_SHIM_DIR")
    # ours (a worker inherits it) or the control job's own choice; any other preset must not turn the shim off
    if d and os.path.isdir(d) and (d == os.environ.get("TIERING_CLIP_INSTALLED") or os.environ.get("TIERING_CLIP_CONTROL") == "1"):
        return
    has_ffmpeg = shutil.which("ffmpeg")  # no ffmpeg here: the tests that need one skip, as they do without the shim
    d = tempfile.mkdtemp(prefix="clipshim-")
    for tool in TOOLS:
        if tool == "ffmpeg" and not has_ffmpeg:
            continue
        p = os.path.join(d, tool)
        with open(p, "w") as f:
            f.write('#!/bin/sh\nexec "%s" "%s" %s "$@"\n' % (sys.executable, os.path.join(HERE, "clipshim.py"), tool))
        os.chmod(p, 0o755)
    os.environ["TIERING_CLIP_SHIM_DIR"] = os.environ["TIERING_CLIP_INSTALLED"] = d
    os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
    atexit.register(shutil.rmtree, d, True)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2:])
