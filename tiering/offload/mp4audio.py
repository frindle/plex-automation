"""The sound of an MP4's punched stretch (mp4stitch rebuilds the picture).

The moov fixes every audio sample's offset, size and duration, so a lost sample is re-made in place:
the offload keeps a hash per punched sample (subkeep.KeepTap) and the rebuild, per sample,
  1. copies the donor's sample when its bytes hash the same (retail tracks mostly do), else
  2. encodes the donor's sound in the original's codec and layout into EXACTLY the sample's size
     (fit: AAC pads with FIL elements, Opus with code-3 padding, AC-3 at the original's bitrate is
     already that size), a few bitrates tried per sample, else
  3. puts a silent sample of that size there.
HE-AAC (AAC with SBR, SBR+PS; key "heaac") is encoded with fdkaac (stitch.fdk_*; the native encoder has no SBR): CBR at or
under the sample's size, then FIL padding, one bitrate for a whole run. It has no silent rung: a size fdkaac misses is a ToolError.
The SBR state carries over between frames, so after a run the original's own frames must decode clean (stitch.fdk_seam); the
frames that do not are encoded too (only samples of the punched stretch can be), else the rebuild fails.
E-AC-3 (key "eac3") has no silent last resort: its frame size is fixed by the bitrate, so an encode at the original's rate
is the size (provable() shows that with a few frames of silence at offload, else the track stays local); a JOC (Atmos) or
dependent-substream track also takes the donor's own frames when its layout is the same, and the encode then makes the 5.1
core only (the report says so). A track with no donor sound refuses the rebuild instead of going silent.
Only the codecs in PROVEN are punched; any other sound stays beside the stub as before.
CPU audio work is bounded: nice, one thread, a memory cap, a timeout, at most stitch.AUDIO_SLOTS ffmpegs at once.
"""
from __future__ import annotations

import bisect
import contextlib
import functools
import math
import os
import struct
import subprocess
import tempfile

import blake3

from . import audunits
from . import avaudio as av
from . import probe as probe_mod
from . import stitch as sx

# codecs whose rebuild the lab has proven end to end (runner job 2801; E-AC-3 2927: another donor 18.5 dB, identical donor and
# Atmos frames byte-exact; donor of another codec and an identical one, moov and every other byte outside the stretch unchanged,
# zero decode errors, Plex's transcoder across both seams); the rest keep their sound local. TIERING_MP4_AUDIO="" turns it off.
# heaac (lab 2965: 6/6 pass, 16-17 dB another donor, identical donor byte-exact), mp3 and mp2 (lab 2966: 18.5-19.4 dB another
# donor, identical donor byte-exact) on; pcm is built but stays off until its lab passes
PROVEN = frozenset(os.environ.get("TIERING_MP4_AUDIO", "aac,heaac,ac3,eac3,opus,mp3,mp2").split(",")) & {"aac", "heaac", "ac3", "eac3", "opus", "mp3", "mp2", "pcm"}
SPF = {"aac": 1024, "heaac": 2048, "ac3": 1536, "eac3": 1536, "opus": 960, "mp3": 1152, "mp2": 1152}  # samples a frame holds (pcm: the sample table says)
DONOR_CODEC = {"aac": "aac", "heaac": "aac", "ac3": "ac3", "eac3": "eac3", "opus": "opus", "mp3": "mp3", "mp2": "mp2", "pcm": None}  # ffprobe's name: same codec, so bytes may match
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


def donor_streams(orig_tracks, rstreams, ostreams=()):
    """{track id: (a:j index in the donor, its codec name)}: the donor's sound track of the same language (one
    may serve two of ours), else the one at the same place, else its first unused one, else its first (like stitch.pick_stream: sound beats silence).
    In each step a main track for a main track and a commentary for a commentary of ours (as `ostreams`, our file's ffprobe streams, name it)"""
    ds, ours = ([x for x in ss if x.get("codec_type") == "audio"] for ss in (rstreams, ostreams))
    used, out = set(), {}
    for tid, t in sorted(orig_tracks.items(), key=lambda kv: kv[1]["ordinal"]):
        comment = any(sx._is_comment(x) for x in ours[t["ordinal"]:t["ordinal"] + 1])
        fits = [j for j, x in enumerate(ds) if sx._is_comment(x) == comment]
        want = probe_mod.language(t["lang"])
        same = [j for j, x in enumerate(ds) if want and probe_mod.language((x.get("tags") or {}).get("language")) == want]
        same = [j for j in same if j in fits] or same
        j = next((j for j in same if j not in used), same[0] if same else None)  # its own language twice rather than another one
        fits = fits or range(len(ds))
        if j is None and t["ordinal"] in fits and t["ordinal"] not in used:
            j = t["ordinal"]
        if j is None and ds:
            j = next((k for k in fits if k not in used), fits[0])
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


_ACMOD_CH = (2, 1, 2, 3, 3, 4, 4, 5)  # full-range channels of an AC-3 / E-AC-3 audio coding mode


def _dec3(d):
    """(channels of the independent substream, JOC extension, dependent substreams) of a dec3 with one independent
    substream, else None"""
    if len(d) < 5 or d[1] & 7:
        return None
    ndep = d[4] >> 1 & 0xF
    ext = d[6 if ndep else 5:]
    if len(d) < (6 if ndep else 5) or len(ext) not in (0, 2):
        return None
    return _ACMOD_CH[d[3] >> 1 & 7] + (d[3] & 1), bool(ext and ext[0] & 1), bool(ndep)


def eac3_joc(frame: bytes) -> bool:
    """whether an independent E-AC-3 frame flags Atmos (flag_ec3_extension_type_a, the first addbsi byte's last bit), as
    ffmpeg's ff_eac3_parse_header reads it. A dec3 box may leave the flag out (12-21 lab 2917: an Atmos MP4 whose dec3 had
    no extension), so the frames have the last word. False for anything that is not such a frame"""
    try:
        g = sx.Bits(frame)
        if g.u(16) != 0x0B77:
            return False
        ftype, _sid, _fsz, fscod = g.u(2), g.u(3), g.u(11), g.u(2)
        nblk = 6 if fscod == 3 else (1, 2, 3, 6)[g.u(2)]
        if fscod == 3:
            g.u(2)
        acmod, lfe = g.u(3), g.u(1)
        if ftype != 0 or g.u(5) <= 10:  # bsid: E-AC-3 is 11 to 16
            return False
        for _ in range(1 if acmod else 2):  # dialnorm, compre/compr
            g.u(5)
            if g.u(1):
                g.u(8)
        if g.u(1):  # mixmdate
            if acmod > 2:
                g.u(2)
                if acmod & 1:
                    g.u(6)
                if acmod & 4:
                    g.u(6)
            if lfe and g.u(1):
                g.u(5)
            for _ in range(1 if acmod else 2):  # pgmscle
                if g.u(1):
                    g.u(6)
            if g.u(1):  # extpgmscle
                g.u(6)
            mixdef = g.u(2)
            g.u((0, 5, 12)[mixdef] if mixdef < 3 else (g.u(5) + 2) * 8)
            if acmod < 2:
                for _ in range(1 if acmod else 2):  # paninfoe
                    if g.u(1):
                        g.u(14)
            if g.u(1):  # frmmixcfginfoe
                for _ in range(nblk):
                    if nblk == 1 or g.u(1):
                        g.u(5)
        if g.u(1):  # infomdate
            g.u(5)
            if acmod == 2:
                g.u(4)
            if acmod >= 6:
                g.u(2)
            for _ in range(1 if acmod else 2):
                if g.u(1):
                    g.u(8)
            if fscod < 3:
                g.u(1)
        if nblk != 6:  # convsync
            g.u(1)
        return bool(g.u(1) and g.u(6) >= 0 and g.u(8) & 1)  # addbsie, addbsil, then the flag
    except IndexError:
        return False


def _mpa_info(heads, ch, rate):
    """mp3 / mp2 info from the first valid MPEG audio frame header among heads [(sample size, first 6 bytes)] (a punched sample
    reads as zeros and is skipped), else None. MP3 is MPEG-1 only (1152 samples a frame; the 576 of MPEG-2 is not in SPF)"""
    for size, h in heads:
        for kind in ("mp3", "mp2"):
            m = av._mpa(h, 0, kind)
            if m is None or m == av.NEED or m[0] != size:
                continue
            ver = h[1] >> 3 & 3
            sr = av._SR[ver][h[2] >> 2 & 3]
            if (kind == "mp3" and ver != 3) or sr != rate or ch != (1 if h[3] >> 6 == 3 else 2):
                return None
            return dict(key=kind, ch=ch, rate=rate, first=bytes(h[:4]))
    return None


# QuickTime / ISO PCM sample entries -> (ffmpeg kind, bits, big endian) when the layout is one the rebuild writes
def _pcm_info(fourcc, cfgs, ch, rate, bits, flags):
    be = cfgs.get(b"enda", b"")[-1:] != b"\x01"  # QuickTime: big endian unless enda says 1
    if fourcc == b"sowt":
        kind, bits, be = "pcm_s16", 16, False
    elif fourcc == b"twos" and bits == 16:
        kind = "pcm_s16"
    elif fourcc in (b"in24", b"in32") and bits == (24 if fourcc == b"in24" else 32):
        kind = "pcm_s%d" % bits
    elif fourcc in (b"fl32", b"fl64") and bits == int(fourcc[2:]):
        kind = "pcm_f%d" % bits
    elif fourcc == b"raw " and bits == 8:
        kind, be = "pcm_u8", False
    elif fourcc == b"lpcm" and flags is not None and flags & 8:  # packed: kFloat 1, BigEndian 2, SignedInteger 4
        be = bool(flags & 2)
        kind = ("pcm_f%d" % bits if bits in (32, 64) else None) if flags & 1 else ("pcm_s%d" % bits if flags & 4 and bits in (16, 24, 32) else "pcm_u8" if bits == 8 and not flags & 4 else None)
    elif fourcc in (b"ipcm", b"fpcm") and b"pcmC" in cfgs and len(cfgs[b"pcmC"]) >= 6:
        be, bits = not cfgs[b"pcmC"][4] & 1, cfgs[b"pcmC"][5]  # format_flags bit 0: little endian
        kind = ("pcm_f%d" % bits if bits in (32, 64) else None) if fourcc == b"fpcm" else ("pcm_s%d" % bits if bits in (16, 24, 32) else None)
    else:
        return None
    return dict(key="pcm", kind=kind, ch=ch, rate=rate, bits=bits, be=be and bits > 8, fb=ch * bits // 8) if kind and ch in (1, 2) else None


# ALAC ('alac') and FLAC ('fLaC') stay refused (entry_info falls through to None). A lossless frame can grow (ALAC: bytes after the
# END tag are never read; FLAC: no, the CRC-16 closes the frame) but cannot be cut to an exact smaller size without an encoder that
# targets a bit count, and the donor's audio can need more bytes than a quiet original frame holds (ffmpeg's ALAC decoder rejects FIL
# elements; its alac/flac encoders have fixed layouts). provable() could not decide that at offload time, so no entry is offered.
def entry_info(fourcc: bytes, cfgs: dict, ch: int, rate: int, bits: int = 16, heads=(), flags=None):
    """{key, ch, rate} for a track the rebuild can make, else None. cfgs: {box type: payload}; bits: the entry's sample size;
    heads: [(sample size, first 6 bytes)] of some samples (mp3 / mp2: the layer is in the frame header); flags: lpcm's format flags"""
    try:
        if fourcc == b"mp4a" and b"esds" in cfgs and _esds(cfgs[b"esds"])[0] in (0x69, 0x6B) or fourcc == b".mp3":
            return _mpa_info(heads, ch, rate)
        pcm = _pcm_info(fourcc, cfgs, ch, rate, bits, flags)
        if pcm:
            return pcm
        if fourcc == b"mp4a" and b"esds" in cfgs:
            oti, asc = _esds(cfgs[b"esds"])
            a = sx.asc_info(asc) if asc else None  # (core type, core rate, channel configuration, SBR rate)
            if oti == 0x40 and a and a[0] == 2:
                # HE-AAC: explicit SBR/PS (types 5, 29) over an LC core, or an LC config at half the entry's rate (implicit
                # SBR). rate: the SBR output rate, so a sample is 2048 of it. xHE (42) and other types are neither
                if asc[0] >> 3 in (5, 29) and a[3] or asc[0] >> 3 == 2 and a[1] * 2 == rate:
                    return dict(key="heaac", ch=ch, rate=a[3] or rate, asc=asc, core=a[1])
                if asc[0] >> 3 == 2 and rate >= 32000:  # a half-rate LC that is not at twice the core may hide implicit SBR
                    # ch: the config's own (0: a layout of its own, so the entry's). A muxer may write 2 in the entry for any
                    # stream, and a frame encoded for another count does not decode in this track
                    return dict(key="aac", ch=(ch, 1, 2, 3, 4, 5, 6, 8)[a[2]] if a[2] < 8 else ch, rate=rate, asc=asc)
        elif fourcc == b"ac-3" and b"dac3" in cfgs and cfgs[b"dac3"][0] >> 1 & 0x1F <= 8:
            d = cfgs[b"dac3"][1]  # acmod and lfeon: the stream's channels, which the entry's count need not be
            return dict(key="ac3", ch=_ACMOD_CH[d >> 3 & 7] + (d >> 2 & 1), rate=rate)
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
    full = (size * 8 - end - 3) // (15 + 8 * FIL_MAX)  # as many as the gap holds (a 5.1 slot can be 4 kB over a silent frame)
    for lead in range(full, max(0, full - 1) - 1, -1):  # FIL_MAX-byte elements, then one or two that land on the size; one fewer when under 7 bits stay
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
    if key in ("aac", "heaac"):
        return pad_aac(frame, size)
    if key == "opus":
        return pad_opus(frame, size)
    return bytes(frame) if len(frame) == size else None  # ac3 and E-AC-3 at the original's bitrate


# ---------------------------------------------------------------- reading and encoding, bounded

def _ff(args, tool="ffmpeg", read=False):  # read: only demuxes or copies, so it takes no audio slot
    cmd = ["sh", "-c", 'ulimit -v %d; exec "$@"' % CAP_KB, "sh", "nice", "-n", "19", tool, "-nostdin", "-v", "error", *args]
    with contextlib.nullcontext() if read else sx.audio_slot():
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=FF_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise sx.ToolError("%s still running after %d s" % (tool, FF_TIMEOUT_S)) from None
    if r.returncode:
        raise sx.ToolError("%s failed: %s" % (tool, sx.err_text(r.stderr, 150)))
    return r.stdout


def read_packets(path, aidx, t=None, n=None):
    """[(pts s, payload)] of audio stream aidx: n packets from t, or all; no decoding. One ffmpeg run writes
    the payloads and (framecrc) their sizes, so the two always cover the same packets. pts are on the file's own
    timeline (where -ss t points), not relative to t; a copy keeps the packets from the cue before t on"""
    src = ["-copyts", "-start_at_zero", *(["-ss", "%.3f" % t] if t is not None else []), "-i", path]
    cp = ["-map", "0:a:%d" % aidx, "-vn", "-sn", "-dn", "-c", "copy", *(["-frames:a", str(n)] if n else [])]
    with tempfile.TemporaryDirectory() as d:
        fc = os.path.join(d, "fc.txt")
        raw = _ff([*src, *cp, "-f", "data", "-", *cp, "-f", "framecrc", fc], read=True)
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


# Opus packets encoded ahead of a stretch and dropped: CELT predicts each band's energy from the frame before, so the first
# frames of an encoder started at the stretch played up to 11 dB off for 0.1 s (lab open: 5 packets leave 0.3 dB)
# shortcut: a stretch in the donor's first 0.1 s starts that much late, give the input a silent head if a donor ever starts there
OPUS_PRE = 5


def _opus(app, look):
    """libopus with application `app`, which looks `look` samples ahead"""
    return (lambda br: ["-c:a", "libopus", "-b:a", str(br), "-vbr", "on", "-frame_duration", "20", "-application", app],
            OPUS_PRE, (look - OPUS_PRE * SPF["opus"]) / 48000)


# per codec: encoder args for a bitrate, packets to drop at the encode's head (the one the encoder emits before the first of
# the input, Opus's run-in), seconds to start the input late
# opus_celt: CELT only. At a low rung libopus goes hybrid on speech, and a hybrid frame among CELT ones empties the decoder's
# band energies: the 0.1 s after it played up to 15 dB down (lab open: 4 of 2809 frames, each a dip)
ENC = {"aac": (lambda br: ["-c:a", "aac", "-profile:a", "aac_low", "-b:a", str(br)], 1, 0.0),
       "ac3": (lambda br: ["-c:a", "ac3", "-b:a", str(br)], 0, 256 / 48000),
       "eac3": (lambda br: ["-c:a", "eac3", "-b:a", str(br)], 0, 256 / 48000),
       "opus": _opus("audio", 312), "opus_celt": _opus("lowdelay", 120)}


def encode(key, info, inp, n, br, af=None):
    """n frames of the original's codec and layout from input args `inp` (an -ss/-i pair, or lavfi silence); af: the donor
    filter (stitch.donor_filter), run first"""
    args, lag, late = ENC[key]
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "a.mka")
        dur = (n + lag + 1) * info["spf"] / info["rate"]
        _ff([*inp, "-t", "%.4f" % dur, "-vn", "-sn", "-dn", "-af", (af + "," if af else "") + "aresample=%d" % info["rate"], "-ac", str(info["ch"]),
             *args(br), "-f", "matroska", out])
        fr = [p for _t, p in read_packets(out, 0)]
    if len(fr) < lag + n:
        raise sx.ToolError("encoder made %d frames, %d wanted" % (len(fr), lag + n))
    return fr[lag:lag + n]


def _inp(src, aidx, t, late):
    return ["-ss", "%.4f" % max(0.0, t + late), "-i", src, "-map", "0:a:%d" % aidx]


def silence(key, info, size):
    # Opus: CELT only. At a low rate libopus makes silence of SILK frames of 6 bytes: a slot of 3 (what digital silence takes)
    # cannot hold one, and in a CELT-only track each resets the decoder
    br = size * 8 * info["rate"] // info["spf"]  # half of it: the frame is padded up to the size; AC-3 takes no padding, so the slot's own
    fr = encode("opus_celt" if key == "opus" else key, info, ["-f", "lavfi", "-i", "anullsrc=r=%d:cl=%s" % (info["rate"], {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(info["ch"], "stereo"))],
                3, max(8000, br if key == "ac3" else br // 2))
    for f in fr:
        if (r := fit(key, f, size)) is not None:
            return r
    raise sx.ToolError("no silent %s frame of %d bytes" % (key, size))


def _br(info, size):
    """the bitrate whose E-AC-3 frame is `size` bytes (rounded up: the encoder floors)"""
    return math.ceil(size * 8 * info["rate"] / info["spf"])


@functools.lru_cache(maxsize=256)
def _probe(ch, rate, size):  # raises when the encode fails: a timeout under load is no answer to remember until the restart
    info = {"ch": ch, "rate": rate, "spf": SPF["eac3"]}
    fr = encode("eac3", info, ["-f", "lavfi", "-i", "anullsrc=r=%d:cl=%s" % (rate, {1: "mono", 2: "stereo", 6: "5.1"}.get(ch, "stereo"))], 3, _br(info, size))
    return all(len(f) == size for f in fr)


def _sxt(t):
    """track t as the stitch.fdk_* helpers take an AAC track (Matroska's field names)"""
    return {"codec": "A_AAC", "private": t["asc"], "rate": t["core"], "orate": t["rate"], "ch": t["ch"]}


@functools.lru_cache(maxsize=16)
def _he_floor(asc, core, orate, ch):
    """bytes of the biggest frame fdkaac writes for steady noise at HE_LOW (a sample below it may not fit even at the
    rebuild's last rung: lab 2946's v2 track at 32 kbit/s overshot 180-byte slots that silence's floor let through), or None
    when it cannot encode the layout at all; raises when the encode fails (not remembered: _floor asks again next time)"""
    t = _sxt(dict(asc=asc, core=core, rate=orate, ch=ch))
    info, why = sx.fdk_info(t)
    if why:
        return None
    with tempfile.TemporaryDirectory() as d:
        wav, aac = os.path.join(d, "s.wav"), os.path.join(d, "s.aac")
        with sx.audio_slot():
            sx.audio_run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "anoisesrc=r=%d:c=pink:a=0.2:d=3" % orate,
                          "-map", "0:a:0", "-vn", "-af", "aformat=channel_layouts=%s" % sx.FDK_LAYOUT[ch], "-c:a", "pcm_s16le",
                          "-f", "wav", wav], timeout=60)
            sx._bounded(sx.fdk_cmd(info["profile"], HE_LOW * ch, wav, aac), "fdkaac", 60, True)
        # the first frames carry the SBR header and fill the bit reservoir: the floor is what the steady state needs
        return max(len(f) for f, _k in sx.adts_frames(open(aac, "rb").read())[4:])


def _floor(t):
    try:
        return _he_floor(t["asc"], t["core"], t["rate"], t["ch"])
    except (sx.ToolError, OSError, ValueError):
        return None


PCM_MIN = 256  # shortcut: a PCM track cut into samples of one frame (4 bytes) stays local; group them when such files turn up


def provable(info, sizes) -> bool:
    """whether the rebuild can make the samples of a track at their exact size (decided at offload, so it never falls to silence):
    HE-AAC needs fdkaac to work for the layout (punch() keeps the samples under its smallest frame local); E-AC-3 needs the
    encoder to write a frame of each size (a few frames of silence at that bitrate show it); AC-3 one frame size (its one
    encode is at one bit rate); MP3/MP2 frame sizes the encoder can hit; PCM whole frames"""
    if info["key"] == "heaac":
        return _floor(info) is not None
    if info["key"] == "mp3":  # every frame size one of the bit rates' sizes (with or without the padding byte)
        return bool(sizes) and set(sizes) <= set(av._mp3_rates(3, info["rate"]))
    if info["key"] == "mp2":  # the encoder's padding pattern has to give the original's sizes from some frame on
        return bool(sizes) and av._mp2_fits(info["first"], list(sizes))
    if info["key"] == "pcm":  # whole PCM frames, and samples big enough to be worth a hash record each
        return bool(sizes) and all(z % info["fb"] == 0 and z >= PCM_MIN for z in sizes)
    if info["key"] == "ac3":  # one frame size: a 44.1 kHz track's padding pattern or a second bit rate is missed by the one encode, and only a silent frame would fill it
        return len(set(sizes)) == 1
    if info["key"] != "eac3":
        return True
    ss = set(sizes)
    try:
        return 0 < len(ss) <= 4 and all(_probe(info["ch"], info["rate"], s) for s in ss)
    except (sx.ToolError, OSError):
        return False


HE_TRIES = 40  # frames a run's end moves back at most to reach one that decodes clean
HE_LOW = 16000  # bit/s per channel: the lowest rate the HE-AAC rebuild encodes at, where punch()'s floor is measured


def _he_hist(t, bps, d):
    """the first frames (with fdkaac's SBR header) of an encode of noise at bps bit/s: a history that is not the original's own,
    the header of the rebuilt run's encode at that rate; [] when fdkaac fails"""
    info, why = sx.fdk_info(_sxt(t))
    if why:
        return []
    ch = t["ch"]
    bps = int(min(max(bps, HE_LOW * ch), 80000 * ch))
    try:
        wav, aac = os.path.join(d, "h%d.wav" % bps), os.path.join(d, "h%d.aac" % bps)
        sx.audio_run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "anoisesrc=r=%d:c=pink:a=0.2:d=3" % t["rate"],
                      "-map", "0:a", "-vn", "-af", "aformat=channel_layouts=%s" % sx.FDK_LAYOUT[ch], "-c:a", "pcm_s16le", "-f", "wav", wav], timeout=60)
        sx._bounded(sx.fdk_cmd(info["profile"], bps, wav, aac), "fdkaac", 60, True)
        return [f for f, _k in sx.adts_frames(open(aac, "rb").read())][:math.ceil(sx.SEAM_PRE_S * t["core"] / 1024)]
    except (sx.ToolError, OSError, ValueError, KeyError):
        return []


def _he_independent(t, rd, j, hist, d):
    """whether the original's frame j decodes clean, to the same samples, after each of two histories (hist: frames of fdkaac
    encodes at two bitrates, headers unlike the original's): the decoder reads a frame that carries no SBR header under the
    history's settings, so only a frame that resets it (one with a header) passes: what the rebuilt run before it was cannot
    spoil it. fdk_seam's test, made at offload on the original alone"""
    x, n = _sxt(t), len(t["offs"])
    f = 1024 / t["core"]
    win = [rd(i) for i in range(j, min(n, j + sx.SEAM_WIN))]
    if len(win) < sx.SEAM_WIN // 2 or len(hist) != 2 or not all(hist):
        return False
    a, e1 = sx.aac_pcm(x, [(q * f, b) for q, b in enumerate(hist[0] + win)], d)
    if e1:
        return False
    b, e2 = sx.aac_pcm(x, [(q * f, b) for q, b in enumerate(hist[1] + win)], d)
    fl = t["ch"] * 1024 * t["rate"] // t["core"]
    if e2 or not sx.pcm_agrees(a, b, fl, len(win)):
        return False
    # the truth: the window after the original's own previous frames (its start may err for want of a header: only its tail counts)
    pre = math.ceil(sx.SEAM_PRE_S / f)
    if j < pre:
        return True
    own, _e = sx.aac_pcm(x, [(q * f, rd(i)) for q, i in enumerate(range(j - pre, j))] + [(( pre + q) * f, b_) for q, b_ in enumerate(win)], d)
    return sx.pcm_agrees(a, own, fl, len(win)) and sx.pcm_agrees(b, own, fl, len(win))


MP3_BACK = 100  # frames (2.4 s) a MP3 run's end moves back at most; further back costs more local bytes than the muted frame it spares


def _mp3_run(t, rd, ix):
    """ix cut back to end before the sample (within av.MAXBACK of its end) that reads the fewest bytes back from the ones before
    it (the first with none) among the last MP3_BACK: the rebuild cannot make the end of its last frame as the original had it, and the sample after
    the run decodes to silence over those bytes. ix as it was when no sample in reach can be read"""
    best = None
    for c in range(min(MP3_BACK, len(ix))):
        j = ix[-1] + 1 - c
        if j >= len(t["offs"]):
            continue
        try:
            m = av._mdb(rd(j)[:40])[0]
        except (ValueError, IndexError):  # bytes short of a header (the file ends before its index says): not a frame to end at
            continue
        if best is None or m < best[0]:
            best = (m, c)
        if not m:
            break
    return ix if best is None else ix[:len(ix) - best[1]]


def punch(t, rd, lo, hi):
    """the sample indices of track t inside [lo, hi) the rebuild may make again. HE-AAC: not the samples under fdkaac's smallest
    frame (they stay beside the stub), and each run of the rest ends before an original frame that decodes clean whatever the
    rebuilt frames before it were (the original's bytes after the run cannot change, so the seam is settled here, on the
    original alone); a run with no such end within HE_TRIES frames stays local. rd(i): the bytes of sample i"""
    ix = [i for i, o in enumerate(t["offs"]) if lo <= o < hi]
    if t["key"] == "mp3" and ix and provable(t, t["sizes"]):
        ix = _mp3_run(t, rd, ix)
    if t["key"] != "heaac":
        return ix if provable(t, t["sizes"]) else []
    fl = _floor(t)
    if fl is None:
        return []
    runs, got = [], []
    for i in ix:
        if t["sizes"][i] >= fl and (not got or got[-1] == i - 1):
            got.append(i)
            continue
        if got:
            runs.append(got)
        got = [i] if t["sizes"][i] >= fl else []
    if got:
        runs.append(got)
    keep = []
    if not runs:
        return keep
    mean = sum(t["sizes"][i] for r_ in runs for i in r_) * 8 * t["core"] / 1024 / sum(len(r_) for r_ in runs)
    with sx.audio_slot(), tempfile.TemporaryDirectory() as d:
        hist = [_he_hist(t, mean * LADDER[0], d), _he_hist(t, mean * LADDER[-1], d)]
        for r_ in runs:
            for c in range(HE_TRIES):
                if c >= len(r_):
                    break
                j = r_[-1] + 1 - c  # the original frame the rebuilt run is followed by
                if j >= len(t["offs"]) or _he_independent(t, rd, j, hist, d):
                    keep += r_[:len(r_) - c]
                    break
    return keep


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


def make_he(S, t, ds, run, punched, out, af=None):
    """{sample index: frame} for the consecutive samples `run` of HE-AAC track t, each its size exactly, and for the k samples
    after them the original's own frames would not decode clean after (fdk_seam; only a punched one can be replaced).
    One bitrate for the whole run (frames of two encodes do not share an SBR state): the first rung of LADDER at which
    every frame fits. out: the frames known so far, by offset (the copies); the original's own are read for the seam"""
    x, core, n = _sxt(t), t["core"], len(run)
    kw = {"af": af} if af else {}  # no filter: the call is the one made before
    f = 1024 / core

    def r(i):
        return t["clk"] + t["dts"][i] / t["timescale"] + S.voff_a
    def frame(j):
        o = t["offs"][j]
        if o in out:
            return out[o]
        if o in S.kept.hashes:
            return None  # rebuild merged runs that near one another, so this is not reached
        if S.kept.klo <= o < S.kept.khi:
            return S.kept.read(o, o + t["sizes"][j])  # a sample punch() left local: the stub has a hole there
        return S.orig._read(o, t["sizes"][j])
    need = math.ceil(sx.SEAM_CAP_S / f) + sx.SEAM_WIN + 2
    nxt, j = [], run[-1] + 1
    while j < len(t["offs"]) and len(nxt) < need and (fr_ := frame(j)) is not None:
        nxt.append((j, r(j), fr_))
        j += 1
    pre = [(r(i), frame(i)) for i in range(max(0, run[0] - math.ceil(1.3 / f)), run[0])]
    pre = pre[next((q + 1 for q in range(len(pre) - 1, -1, -1) if pre[q][1] is None), 0):]

    def head_errs(E, h):
        """seam A: the decoder's error lines for the original's frames before the run then the encode's from E[h] on. The
        decoder keeps the original's SBR header until one of ours carries a header (env_facs_q 255, lab 2948)"""
        w = [(r(run[0]) + q * f, E[h + q][1]) for q in range(min(sx.SEAM_WIN, len(E) - h))]
        return sx.aac_pcm(x, pre + w, d)[1] if len(pre) >= 4 and len(w) >= 4 else []
    mean = sum(t["sizes"][i] for i in run) * 8 * core / 1024 / n
    # the encode starts on the original's frame grid, early enough that the seam test has its history
    m = min(math.ceil(max(0.0, r(run[0]) - (r(run[-1]) + f - sx.SEAM_PRE_S - sx.SEAM_SHIFT * f - 0.1)) / f), int(r(run[0]) / f))
    why = "no rung"
    low = HE_LOW * t["ch"]  # the last rung is punch()'s floor rate, so a sample at or above the floor fits there
    m0 = m
    for bps in [mean * rel for rel in LADDER] + ([low] if mean * LADDER[-1] > low else []):
        with sx.audio_slot(), tempfile.TemporaryDirectory() as d:
            m = m0
            ss = r(run[0]) - m * f
            pk = sx.fdk_encode(x, S.repl, ds, ss, (m + n) * f + sx.SEAM_CAP_S + 0.2, bps, d, **kw)
            E = [(ss + p[0], p[1]) for p in pk if p[0] >= -0.0005]
            e0 = head_errs(E, m) if len(E) >= m + 4 else ["the encode is shorter than its lead"]
            if e0:
                # header frames come at fixed counts from the encode's start: lengthen the lead so one lands on the run's first sample
                h = next((h for h in range(m + 1, min(m + sx.HEAD_MAX_FRAMES, len(E) - 4, int(r(run[0]) / f)) + 1)
                          if not head_errs(E, h)), None)
                if h is None:
                    why = "HE-AAC seam A: no encode frame within %d of the run's start decodes clean after the original's (first: %s)" % (
                        sx.HEAD_MAX_FRAMES, str(e0[0])[:100])
                    continue
                m, ss = h, r(run[0]) - h * f
                pk = sx.fdk_encode(x, S.repl, ds, ss, (m + n) * f + sx.SEAM_CAP_S + 0.2, bps, d, **kw)
                E = [(ss + p[0], p[1]) for p in pk if p[0] >= -0.0005]
                e1 = head_errs(E, m) if len(E) >= m + 4 else ["the encode is shorter than its lead"]
                if e1:
                    why = "HE-AAC seam A: the encode frame that parsed clean at lead %d does not with the lead moved there (%s)" % (h, str(e1[0])[:100])
                    continue
            if len(E) < m + n or any(len(E[m + q][1]) > t["sizes"][run[q]] for q in range(n)):
                over = [(len(E[m + q][1]) - t["sizes"][run[q]], q) for q in range(min(n, len(E) - m))]
                w_ = max(over) if over else (0, 0)
                why = ("fdkaac cannot fit a %d-sample run into the original's sample sizes (%d frames of %d at %d %%: worst %d bytes "
                       "over a %d-byte slot; slots %d-%d)" % (n, sum(o > 0 for o, _q in over), n, bps * 100 / mean, w_[0], t["sizes"][run[w_[1]]],
                                                              min(t["sizes"][i] for i in run), max(t["sizes"][i] for i in run)))
                continue
            k = 0
            # fewer frames follow than the seam test needs when the next sample is a punched one of another run (or the file ends):
            # punch() ended this run before a frame that decodes clean, which is the seam's answer there
            if len(nxt) >= sx.SEAM_WIN // 2:
                k, w = sx.fdk_seam(x, E, [(s_, d_) for _j, s_, d_ in nxt], d)
                if k is None:
                    why = w
                    continue
            ext = [j_ for j_, _s, _d in nxt[:k]]
        if any(j_ not in punched for j_ in ext):  # punch() ends a run before a clean frame, so this is rare: another rung's frames may do
            why = "the original's audio after the rebuilt run decodes clean only %d frames later, past the punched stretch" % k
            continue
        idx = [*run, *ext]
        if len(E) < m + len(idx):
            why = "the encode ends before the frames the seam replaces"
            continue
        got = {i: pad_aac(E[m + q][1], t["sizes"][i]) for q, i in enumerate(idx)}
        if None not in got.values():
            return got
        why = "fdkaac cannot fit the %d frames after the run into their sizes" % k
    raise sx.ToolError("HE-AAC rebuild: " + why)


def make_pcm(info, src, aidx, t, sizes, af=None):
    """PCM samples of the original's format from the donor's sound (avaudio.encode_fixed makes little-endian WAV samples)"""
    kind, fb = info["kind"], info["fb"]
    wfx = struct.pack("<HHIIHH", 3 if kind.startswith("pcm_f") else 1, info["ch"], info["rate"], info["rate"] * fb, fb, info["bits"])
    b = av.encode_fixed(kind, src, aidx, t, sum(sizes), wfx, af=af)
    if info["be"]:
        w = info["bits"] // 8
        a = bytearray(b)
        for k in range(w):
            a[k::w] = b[w - 1 - k::w]
        b = bytes(a)
    out, p = [], 0
    for z in sizes:
        out.append(b[p:p + z])
        p += z
    return out


def make(key, info, src, aidx, t, sizes, rep, tail=0, af=None, celt=False):
    """len(sizes) frames, the i-th exactly sizes[i] bytes, from stream aidx of `src` starting at t (s). tail: bytes at the
    last MP3 frame's end the original's next frame takes from the bit reservoir (left zero). celt: the original's Opus frames
    are CELT only, so these are too"""
    n = len(sizes)
    got = [None] * n
    if key == "pcm":
        return make_pcm(info, src, aidx, t, sizes, af)
    if key == "mp3":  # avaudio's rung 2: encoder frames re-headed to the original's bit rate index and padding
        return av.encode_mp3(src, aidx, t, sizes, info["first"], info["ch"], min(tail, max(0, sizes[-1] - 38)), af=af)
    if key == "mp2":
        return av.encode_framed("mp2", src, aidx, t, sizes, info["first"], info["ch"], af=af)
    if key == "eac3":  # one encode per frame size, at the bitrate that is that size; a frame that misses is an error, never silence
        for sz in set(sizes):
            fr = encode(key, info, _inp(src, aidx, t, ENC[key][2]), n, _br(info, sz), af)
            for i in range(n):
                if sizes[i] == sz:
                    got[i] = fit(key, fr[i], sz)
        if None in got:
            raise sx.ToolError("the E-AC-3 encoder missed a frame size")
        return got
    mean = sum(sizes) * 8 * info["rate"] / info["spf"] / n
    enc = "opus_celt" if celt else key
    for rel in LADDER if key != "ac3" else (1.0,):
        todo = [i for i in range(n) if got[i] is None]
        if not todo:
            break
        fr = encode(enc, info, _inp(src, aidx, t, ENC[enc][2]), n, int(mean * rel), af)
        for i in todo:
            got[i] = fit(key, fr[i], sizes[i])
    bad = [i for i in range(n) if got[i] is None]
    for i in bad:
        got[i] = silence(key, info, sizes[i])
    rep["silent"] = rep.get("silent", 0) + len(bad)
    return got


# ---------------------------------------------------------------- the rebuild of one stretch

def _level(S, t, ds, rep):
    """the donor filter for track t's donor stream ds (upmix and level match against the original), None when S names no
    original file; what it does goes in the track's report"""
    if not getattr(S, "src", None):
        return None
    d = sx.ffprobe_json(S.repl, "-select_streams", "a:%d" % ds, "-show_entries", "stream=channels").get("streams") or [{}]
    notes = []
    af, info = sx.donor_level(S.src, t["ordinal"], S.repl, ds, t["ch"], int(d[0].get("channels") or 0), S.cA, S.cB, S.voff_a,
                              getattr(S, "odur", None), notes, getattr(S, "lpre", 0.5), getattr(S, "post", 0.5),
                              int_enc=t["key"] == "mp2" or t["key"] == "pcm" and not t["kind"].startswith("pcm_f"),
                              oc=8 if t.get("dep") else 0)  # a dependent substream is the 7.1's: its independent one is the 5.1 core
    if info:
        rep["level"] = info
    if notes:
        rep["level_note"] = notes[0]
    return af


def rebuild(S, lo, hi):
    """{position: bytes} for every punched audio sample of [lo, hi)"""
    out = {}
    if not hasattr(S, "level_af"):
        S.level_af = {}
    levels = S.level_af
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
        if ds is not None and DONOR_CODEC[t["key"]] and dcodec == DONOR_CODEC[t["key"]]:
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
        runs, idxset = [], set(idx)
        for i in miss:
            if runs and runs[-1][-1] == i - 1:
                runs[-1].append(i)
            else:
                runs.append([i])
        if t["key"] == "heaac":  # runs that near one another are one: the seam needs the original's frames after each
            gap, merged = math.ceil(sx.SEAM_CAP_S * t["core"] / 1024) + sx.SEAM_WIN + 2, []
            for r_ in runs:
                lo_ = merged[-1][-1] + 1 if merged else 0
                if merged and r_[0] - lo_ < gap and all(i in idxset for i in range(lo_, r_[0])):
                    rep["copied"] -= r_[0] - lo_
                    merged[-1] += list(range(lo_, r_[-1] + 1))
                else:
                    merged.append(r_)
            runs = merged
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
            if tid not in levels:  # once a track (a copy of the donor's own frames is never filtered)
                levels[tid] = _level(S, t, ds, rep)
            if t["key"] == "heaac":
                for i, f in make_he(S, t, ds, run, idxset, out, levels[tid]).items():
                    out[t["offs"][i]] = f
                continue
            fr = make(t["key"], t, S.repl, ds, ts0, sz, r2, _reservoir(S, t, out, run[-1] + 1) if t["key"] == "mp3" else 0, levels[tid],
                      t["key"] == "opus" and _celt(S, t, run[0]))
            rep["silent"] += r2.get("silent", 0)
            if t["key"] == "eac3" and (t["joc"] or t["dep"]):
                rep["cored"] = rep.get("cored", 0) + len(run)
            for i, f in zip(run, fr):
                out[t["offs"][i]] = f
        if rep.get("cored"):
            rep["loses"] = "%s: %d samples hold the 5.1 core only" % ("Dolby Atmos objects" if t["joc"] else "the dependent substream (7.1)", rep["cored"])
    return out


def _celt(S, t, j):
    """whether the original's last sample before sample j that was never punched is a CELT-only Opus packet (TOC
    configurations 16 to 31); False when there is none"""
    k = next((i for i in range(j - 1, -1, -1) if t["offs"][i] not in S.kept.hashes), None)
    if k is None:
        return False
    o = t["offs"][k]  # one punch() left local is a hole in the stub, as make_he reads it
    return (S.kept.read(o, o + 1) if S.kept.klo <= o < S.kept.khi else S.orig._read(o, 1))[:1] >= b"\x80"


def _reservoir(S, t, out, j):
    """main_data_begin (bytes taken from the frames before it) of MP3 sample j, the one after a rebuilt run: its data starts
    that far back in the run's last frame, which is left zero there. 0 when there is no such sample or it cannot be read"""
    if j >= len(t["offs"]):
        return 0
    o = t["offs"][j]
    d = out[o] if o in out else S.orig._read(o, 8)
    k = 4 if d[1] & 1 else 6
    try:
        return (d[k] << 1 | d[k + 1] >> 7) if d[1] >> 3 & 3 == 3 else d[k]
    except IndexError:
        return 0


def _same_layout(S, t, ds, pk):
    """the frame layout of the original's own E-AC-3 sample (one outside the punched stretch) when the donor stream has it
    too (same headers, and Atmos exactly when the original has it), else None"""
    k = next((i for i, o in enumerate(t["offs"]) if o not in S.kept.hashes), None)
    if k is None:
        return None
    fp = _fp(S.orig._read(t["offs"][k], t["sizes"][k]))
    pr = sx.ffprobe_json(S.repl, "-select_streams", "a:%d" % ds, "-show_entries", "stream=profile").get("streams") or [{}]
    return fp if fp and any(_fp(d) == fp for _p, d in pk[:50]) and ("Atmos" in (pr[0].get("profile") or "")) == t["joc"] else None
