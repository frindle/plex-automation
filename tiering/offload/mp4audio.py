"""The sound of an MP4's punched stretch (mp4stitch rebuilds the picture).

The moov fixes every audio sample's offset, size and duration, so a lost sample is re-made in place:
the offload keeps a hash per punched sample (subkeep.KeepTap) and the rebuild, per sample,
  1. copies the donor's sample when its bytes hash the same (retail tracks mostly do), else
  2. encodes the donor's sound in the original's codec and layout into EXACTLY the sample's size
     (fit: AAC pads with FIL elements, Opus with code-3 padding, AC-3 at the original's bitrate is
     already that size), a few bitrates tried per sample, else
  3. puts a silent sample of that size there.
E-AC-3 (key "eac3") has no silent last resort: its frame size is fixed by the bitrate, so an encode at the original's rate
is the size (provable() shows that with a few frames of silence at offload, else the track stays local); a JOC (Atmos) or
dependent-substream track also takes the donor's own frames when its layout is the same, and the encode then makes the 5.1
core only (the report says so). A track with no donor sound refuses the rebuild instead of going silent.
Only the codecs in PROVEN are punched; any other sound stays beside the stub as before.
CPU audio work is bounded: nice, one thread, a memory cap, a timeout, one ffmpeg at a time.
"""
from __future__ import annotations

import bisect
import functools
import math
import os
import struct
import subprocess
import tempfile
import threading

import blake3

from . import audunits
from . import stitch as sx

# codecs whose rebuild the lab has proven end to end (runner job 2801: donor of another codec and an identical one, moov and
# every other byte outside the stretch unchanged, zero decode errors, Plex's transcoder across both seams); the rest keep
# their sound local. TIERING_MP4_AUDIO="" turns it off.
PROVEN = frozenset(os.environ.get("TIERING_MP4_AUDIO", "aac,ac3,opus").split(",")) & {"aac", "ac3", "eac3", "opus"}
SPF = {"aac": 1024, "ac3": 1536, "eac3": 1536, "opus": 960}  # samples a frame holds
DONOR_CODEC = {"aac": "aac", "ac3": "ac3", "eac3": "eac3", "opus": "opus"}  # ffprobe's name: same codec, so bytes may match
FF_LOCK = threading.Lock()
CAP_KB, FF_TIMEOUT_S = 2097152, 900
AAC_RATES = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350)
LADDER = (0.95, 0.8, 0.62, 0.45)  # of the original's mean bitrate: each sample takes the first that fits
FIL_MAX = 15 + 255 - 1  # payload bytes of one FIL element


def hash8(b) -> bytes:
    return blake3.blake3(b).digest(8)


def lang(b, md) -> str:
    """the track's ISO 639-2 code from its mdhd (md: (payload start, end))"""
    v = struct.unpack_from(">H", b, md[0] + (32 if b[md[0]] == 1 else 20))[0]
    return "".join(chr(0x60 + (v >> sh & 31)) for sh in (10, 5, 0))


def audio_clock(path, t, i):
    """ffmpeg's time (from the file's start) of a sound sample minus its own decode time (s): the edit list and the
    stream start in one number, read where ffprobe names the samples near sample i by their file offsets"""
    T = max(0.0, t["dts"][i] / t["timescale"] - 3)
    d = sx.ffprobe_json(path, "-select_streams", "a:%d" % t["ordinal"], "-read_intervals", "%.3f%%+#90" % T,
                        "-show_entries", "format=start_time:packet=pts_time,pos")
    st = float(d.get("format", {}).get("start_time") or 0)
    for p in d.get("packets", []):
        try:
            pos, pt = int(p["pos"]), float(p["pts_time"])
        except (KeyError, ValueError):
            continue
        k = bisect.bisect_left(t["offs"], pos)
        if k < len(t["offs"]) and t["offs"][k] == pos:
            return pt - t["dts"][k] / t["timescale"] - st
    raise sx.Refuse("ffprobe names no sound sample near the stretch")


def donor_streams(orig_tracks, rstreams):
    """{track id: (a:j index in the donor, its codec name)}: the donor's sound track of the same language, else
    the one at the same place, else its first unused one, else its first (like stitch.pick_stream: sound beats silence)"""
    ds = [x for x in rstreams if x.get("codec_type") == "audio"]
    used, out = set(), {}
    for tid, t in sorted(orig_tracks.items(), key=lambda kv: kv[1]["ordinal"]):
        j = next((j for j, x in enumerate(ds) if j not in used and (x.get("tags") or {}).get("language") == t["lang"] != "und"), None)
        if j is None and t["ordinal"] < len(ds) and t["ordinal"] not in used:
            j = t["ordinal"]
        if j is None and ds:
            j = next((k for k in range(len(ds)) if k not in used), 0)
        if j is not None:
            used.add(j)
            out[tid] = (j, ds[j].get("codec_name"))
    return out


# ---------------------------------------------------------------- what an audio track is

def _desc_len(b, p):
    n = 0
    for _ in range(4):
        c = b[p]
        p += 1
        n = n << 7 | c & 0x7F
        if not c & 0x80:
            break
    return n, p


def _esds(d):
    """(object type, AudioSpecificConfig bytes) of an esds payload"""
    p = 4  # version, flags
    if d[p] != 3:
        raise ValueError("no ES descriptor")
    _n, p = _desc_len(d, p + 1)
    fl = d[p + 2]
    p += 3  # ES_ID, flags
    if fl & 0x80:
        p += 2
    if fl & 0x40:
        p += 1 + d[p]
    if fl & 0x20:
        p += 2
    if d[p] != 4:
        raise ValueError("no decoder config")
    _n, p = _desc_len(d, p + 1)
    oti = d[p]
    p += 13
    if d[p] != 5:
        return oti, b""
    n, p = _desc_len(d, p + 1)
    return oti, bytes(d[p:p + n])


def _dec3(d):
    """(channels of the independent substream, JOC extension, dependent substreams) of a dec3 with one independent
    substream, else None"""
    if len(d) < 5 or d[1] & 7:
        return None
    ndep = d[4] >> 1 & 0xF
    ext = d[6 if ndep else 5:]
    if len(d) < (6 if ndep else 5) or len(ext) not in (0, 2):
        return None
    return (2, 1, 2, 3, 3, 4, 4, 5)[d[3] >> 1 & 7] + (d[3] & 1), bool(ext and ext[0] & 1), bool(ndep)


def entry_info(fourcc: bytes, cfgs: dict, ch: int, rate: int):
    """{key, ch, rate} for a track the rebuild can make, else None. cfgs: {box type: payload}"""
    try:
        if fourcc == b"mp4a" and b"esds" in cfgs:
            oti, asc = _esds(cfgs[b"esds"])
            # explicit SBR/PS (types 5, 29) and xHE (42) are not LC; a half-rate LC may hide implicit SBR
            if oti == 0x40 and asc and asc[0] >> 3 == 2 and rate >= 32000:
                return dict(key="aac", ch=ch, rate=rate, asc=asc)
        elif fourcc == b"ac-3" and b"dac3" in cfgs and cfgs[b"dac3"][0] >> 1 & 0x1F <= 8:
            return dict(key="ac3", ch=ch, rate=rate)
        elif fourcc == b"ec-3" and b"dec3" in cfgs and (core := _dec3(cfgs[b"dec3"])):
            return dict(key="eac3", ch=core[0], rate=rate, joc=core[1], dep=core[2])  # ch: the independent substream's own
        elif fourcc == b"Opus" and b"dOps" in cfgs and cfgs[b"dOps"][1] == ch and cfgs[b"dOps"][10] == 0:
            return dict(key="opus", ch=ch, rate=48000)
    except (IndexError, ValueError):
        pass
    return None


# ---------------------------------------------------------------- fitting a frame to an exact size

def _last_set_bit(b):
    for i in range(len(b) - 1, -1, -1):
        if b[i]:
            return i * 8 + 7 - ((b[i] & -b[i]).bit_length() - 1)
    raise ValueError("empty frame")


def _fil(cnt):
    """bits of one FIL element carrying cnt payload bytes (an EXT_FILL: type 0, nibble 0, then 0xA5 bytes)"""
    if cnt == 0:
        return 0b110_0000, 7
    body = 0
    for i in range(cnt):
        body = body << 8 | (0 if i == 0 else 0xA5)  # first byte: extension_type 0 and fill_nibble 0
    if cnt < 15:
        return (0b110 << 4 | cnt) << 8 * cnt | body, 7 + 8 * cnt
    return ((0b110 << 4 | 15) << 8 | cnt - 14) << 8 * cnt | body, 15 + 8 * cnt


def pad_aac(frame: bytes, size: int):
    """frame (one raw_data_block, ending in the END element 111) as exactly `size` bytes: FIL elements
    go in front of END. None when it is already bigger. A FIL adds 7+8n bits, so every size above the
    frame's own is reachable."""
    if len(frame) == size:
        return bytes(frame)
    if len(frame) > size:
        return None
    end = _last_set_bit(frame) - 2  # bit where END starts
    pre = int.from_bytes(frame, "big") >> (len(frame) * 8 - end)
    for lead in range(0, 6):  # FIL_MAX-byte elements first, then one or two that land on the size
        acc, nb = pre, end
        for _ in range(lead):
            v, w = _fil(FIL_MAX)
            acc, nb = acc << w | v, nb + w
        # a single FIL skips a width class when its count passes 14 (the escape byte), so a second small one closes the hole
        for c2 in (None, *range(15)):
            a2, n2 = acc, nb
            if c2 is not None:
                v, w = _fil(c2)
                a2, n2 = acc << w | v, nb + w
            for c in range(FIL_MAX + 1):
                v, w = _fil(c)
                if (n2 + w + 3 + 7) // 8 == size:
                    acc2, nb2 = (a2 << w | v) << 3 | 0b111, n2 + w + 3
                    return (acc2 << (size * 8 - nb2)).to_bytes(size, "big")
    return None


def pad_opus(pkt: bytes, size: int):
    """a single-frame Opus packet (code 0) as exactly `size` bytes: a code-3 packet with padding"""
    if len(pkt) == size:
        return bytes(pkt)
    if len(pkt) > size or not pkt or pkt[0] & 3:
        return None
    if size == len(pkt) + 1:
        return bytes([pkt[0] | 3, 1]) + pkt[1:]  # code 3, one frame, no padding
    for full in range(0, 64):  # padding length: `full` bytes of 255 (254 each), then one byte under 255
        pad = size - len(pkt) - full - 2
        if pad < 254 * full:  # also catches a size too small for the header
            return None
        if pad - 254 * full <= 254:
            return bytes([pkt[0] | 3, 0x41] + [255] * full + [pad - 254 * full]) + pkt[1:] + bytes(pad)
    return None


def fit(key: str, frame: bytes, size: int):
    if key == "aac":
        return pad_aac(frame, size)
    if key == "opus":
        return pad_opus(frame, size)
    return bytes(frame) if len(frame) == size else None  # ac3 and E-AC-3 at the original's bitrate


# ---------------------------------------------------------------- reading and encoding, bounded

def _ff(args, tool="ffmpeg"):
    cmd = ["sh", "-c", 'ulimit -v %d; exec "$@"' % CAP_KB, "sh", "nice", "-n", "19", tool, "-nostdin", "-v", "error", *args]
    with FF_LOCK:
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=FF_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise sx.ToolError("%s still running after %d s" % (tool, FF_TIMEOUT_S)) from None
    if r.returncode:
        raise sx.ToolError("%s failed: %s" % (tool, r.stderr[-300:].decode("utf-8", "replace")))
    return r.stdout


def read_packets(path, aidx, t=None, n=None):
    """[(pts s, payload)] of audio stream aidx: n packets from t, or all; no decoding. One ffmpeg run writes
    the payloads and (framecrc) their sizes, so the two always cover the same packets. pts are on the file's own
    timeline (where -ss t points), not relative to t; a copy keeps the packets from the cue before t on"""
    src = ["-copyts", "-start_at_zero", *(["-ss", "%.3f" % t] if t is not None else []), "-i", path]
    cp = ["-map", "0:a:%d" % aidx, "-vn", "-sn", "-dn", "-c", "copy", *(["-frames:a", str(n)] if n else [])]
    with tempfile.TemporaryDirectory() as d:
        fc = os.path.join(d, "fc.txt")
        raw = _ff([*src, *cp, "-f", "data", "-", *cp, "-f", "framecrc", fc])
        tb, rows = 1.0, []
        for ln in open(fc):
            if ln.startswith("#tb"):
                a, _, b = ln.split()[-1].partition("/")
                tb = int(a) / int(b)
            elif not ln.startswith("#"):
                f = [x.strip() for x in ln.split(",")]
                rows.append((int(f[2]) * tb, int(f[4])))
    out, p = [], 0
    for ts, sz in rows:
        out.append((ts, raw[p:p + sz]))
        p += sz
    if p != len(raw):
        raise sx.ToolError("packet sizes do not add up to the stream")
    return out


# per codec: encoder args for a bitrate, packets the encoder emits before the first one of the input, seconds to start the input late
ENC = {"aac": (lambda br: ["-c:a", "aac", "-profile:a", "aac_low", "-b:a", str(br)], 1, 0.0),
       "ac3": (lambda br: ["-c:a", "ac3", "-b:a", str(br)], 0, 256 / 48000),
       "eac3": (lambda br: ["-c:a", "eac3", "-b:a", str(br)], 0, 256 / 48000),
       "opus": (lambda br: ["-c:a", "libopus", "-b:a", str(br), "-vbr", "on", "-frame_duration", "20", "-application", "audio"], 0, 312 / 48000)}


def encode(key, info, inp, n, br):
    """n frames of the original's codec and layout from input args `inp` (an -ss/-i pair, or lavfi silence)"""
    args, lag, late = ENC[key]
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "a.mka")
        dur = (n + lag + 1) * info["spf"] / info["rate"]
        _ff([*inp, "-t", "%.4f" % dur, "-vn", "-sn", "-dn", "-af", "aresample=%d" % info["rate"], "-ac", str(info["ch"]),
             *args(br), "-f", "matroska", out])
        fr = [p for _t, p in read_packets(out, 0)]
    if len(fr) < lag + n:
        raise sx.ToolError("encoder made %d frames, %d wanted" % (len(fr), lag + n))
    return fr[lag:lag + n]


def _inp(src, aidx, t, late):
    return ["-ss", "%.4f" % max(0.0, t + late), "-i", src, "-map", "0:a:%d" % aidx]


def silence(key, info, size):
    fr = encode(key, info, ["-f", "lavfi", "-i", "anullsrc=r=%d:cl=%s" % (info["rate"], {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(info["ch"], "stereo"))],
                3, max(8000, size * 8 * info["rate"] // info["spf"] // 2))
    for f in fr:
        if (r := fit(key, f, size)) is not None:
            return r
    raise sx.ToolError("no silent %s frame of %d bytes" % (key, size))


def _br(info, size):
    """the bitrate whose E-AC-3 frame is `size` bytes (rounded up: the encoder floors)"""
    return math.ceil(size * 8 * info["rate"] / info["spf"])


@functools.lru_cache(maxsize=256)
def _probe(ch, rate, size):
    info = {"ch": ch, "rate": rate, "spf": SPF["eac3"]}
    try:
        fr = encode("eac3", info, ["-f", "lavfi", "-i", "anullsrc=r=%d:cl=%s" % (rate, {1: "mono", 2: "stereo", 6: "5.1"}.get(ch, "stereo"))], 3, _br(info, size))
    except (sx.ToolError, OSError):
        return False
    return all(len(f) == size for f in fr)


def provable(info, sizes) -> bool:
    """whether the rebuild can make every sample of a track at its exact size (decided at offload, so it never falls to silence):
    E-AC-3 needs the encoder to write a frame of each size (a few frames of silence at that bitrate show it)"""
    if info["key"] != "eac3":
        return True
    ss = set(sizes)
    return 0 < len(ss) <= 4 and all(_probe(info["ch"], info["rate"], s) for s in ss)


def _fp(data):
    """the frames' headers of one MP4 sample: (stream type, substream id, size, fscod/blocks/acmod/lfe byte) each"""
    return tuple((f[2] >> 6, f[2] >> 3 & 7, len(f), f[4]) for f in audunits.split("A_EAC3", data) if len(f) > 5)


def copy_frames(pk, ts, sizes, per, fp):
    """a run's samples as the donor's own frames: those nearest the first sample's time and the ones after it, each the
    sample's size, on the same frame layout (fp), within half a frame of its time; else None. pk: [(pts, data)]"""
    if not pk:
        return None
    j = min(range(len(pk)), key=lambda k: abs(pk[k][0] - ts[0]))
    got = pk[j:j + len(sizes)]
    if len(got) < len(sizes) or any(len(d) != z or abs(p - t) > per / 2 + 0.002 or _fp(d) != fp for (p, d), t, z in zip(got, ts, sizes)):
        return None
    return [d for _p, d in got]


def make(key, info, src, aidx, t, sizes, rep):
    """len(sizes) frames, the i-th exactly sizes[i] bytes, from stream aidx of `src` starting at t (s)"""
    n = len(sizes)
    got = [None] * n
    if key == "eac3":  # one encode per frame size, at the bitrate that is that size; a frame that misses is an error, never silence
        for sz in set(sizes):
            fr = encode(key, info, _inp(src, aidx, t, ENC[key][2]), n, _br(info, sz))
            for i in range(n):
                if sizes[i] == sz:
                    got[i] = fit(key, fr[i], sz)
        if None in got:
            raise sx.ToolError("the E-AC-3 encoder missed a frame size")
        return got
    mean = sum(sizes) * 8 * info["rate"] / info["spf"] / n
    for rel in LADDER if key != "ac3" else (1.0,):
        todo = [i for i in range(n) if got[i] is None]
        if not todo:
            break
        fr = encode(key, info, _inp(src, aidx, t, ENC[key][2]), n, int(mean * rel))
        for i in todo:
            got[i] = fit(key, fr[i], sizes[i])
    bad = [i for i in range(n) if got[i] is None]
    for i in bad:
        got[i] = silence(key, info, sizes[i])
    rep["silent"] = rep.get("silent", 0) + len(bad)
    return got


# ---------------------------------------------------------------- the rebuild of one stretch

def rebuild(S, lo, hi):
    """{position: bytes} for every punched audio sample of [lo, hi)"""
    out = {}
    for tid, t in S.orig.atracks.items():
        i0, i1 = bisect.bisect_left(t["offs"], lo), bisect.bisect_left(t["offs"], hi)
        idx = [i for i in range(i0, i1) if t["offs"][i] in S.kept.hashes]
        if not idx:
            continue
        rep = S.rep.setdefault("audio", {}).setdefault(str(tid), {"key": t["key"], "samples": 0, "copied": 0, "silent": 0})
        ds, dcodec = S.donor_audio.get(tid, (None, None))
        t0 = t["clk"] + t["dts"][idx[0]] / t["timescale"] + S.voff_a
        want = {t["offs"][i]: S.kept.hashes[t["offs"][i]][1] for i in idx}
        have, pk = {}, []
        if t["key"] == "eac3" and ds is None:
            raise sx.Refuse("the replacement has no sound track for the E-AC-3 track %s" % tid)
        if ds is not None and dcodec == DONOR_CODEC[t["key"]]:
            n = int((t["dts"][idx[-1]] - t["dts"][idx[0]]) / t["spf_ticks"]) + int(3 * t["rate"] / t["spf"]) + 8
            end = t["clk"] + t["dts"][idx[-1]] / t["timescale"] + S.voff_a + 0.5
            for _ in range(5):  # the read starts at the cue before t0 - 1.5, so n packets can stop short of the stretch's end
                pk = read_packets(S.repl, ds, max(0.0, t0 - 1.5), n)
                if not pk or pk[-1][0] >= end or len(pk) < n:
                    break
                n *= 2
            for _p, data in pk:  # the hash index needs no alignment, so a wide window is free
                have[(len(data), hash8(data))] = data
        miss = []
        for i in idx:
            o = t["offs"][i]
            d = have.get((t["sizes"][i], want[o]))
            if d is not None:
                out[o] = d
            else:
                miss.append(i)
        rep["samples"] += len(idx)
        rep["copied"] += len(idx) - len(miss)
        runs = []
        for i in miss:
            if runs and runs[-1][-1] == i - 1:
                runs[-1].append(i)
            else:
                runs.append([i])
        fp = _same_layout(S, t, ds, pk) if t["key"] == "eac3" and (t["joc"] or t["dep"]) and pk else None
        for run in runs:
            sz = [t["sizes"][i] for i in run]
            ts0 = t["clk"] + t["dts"][run[0]] / t["timescale"] + S.voff_a
            if fp:  # rung: the donor's own frames of the same Atmos / dependent layout, aligned by time
                got = copy_frames(pk, [t["clk"] + t["dts"][i] / t["timescale"] + S.voff_a for i in run], sz, t["spf"] / t["rate"], fp)
                if got:
                    rep["framed"] = rep.get("framed", 0) + len(run)
                    for i, f in zip(run, got):
                        out[t["offs"][i]] = f
                    continue
            if ds is None:  # only a donor with no sound at all, as avaudio refuses
                raise sx.Refuse("the replacement has no audio")
            r2 = {}
            fr = make(t["key"], t, S.repl, ds, ts0, sz, r2)
            rep["silent"] += r2.get("silent", 0)
            if t["key"] == "eac3" and (t["joc"] or t["dep"]):
                rep["cored"] = rep.get("cored", 0) + len(run)
            for i, f in zip(run, fr):
                out[t["offs"][i]] = f
        if rep.get("cored"):
            rep["loses"] = "%s: %d samples hold the 5.1 core only" % ("Dolby Atmos objects" if t["joc"] else "the dependent substream (7.1)", rep["cored"])
    return out


def _same_layout(S, t, ds, pk):
    """the frame layout of the original's own E-AC-3 sample (one outside the punched stretch) when the donor stream has it
    too (same headers, and Atmos exactly when the original has it), else None"""
    k = next((i for i, o in enumerate(t["offs"]) if o not in S.kept.hashes), None)
    if k is None:
        return None
    fp = _fp(S.orig._read(t["offs"][k], t["sizes"][k]))
    pr = sx.ffprobe_json(S.repl, "-select_streams", "a:%d" % ds, "-show_entries", "stream=profile").get("streams") or [{}]
    return fp if fp and any(_fp(d) == fp for _p, d in pk[:50]) and ("Atmos" in (pr[0].get("profile") or "")) == t["joc"] else None
