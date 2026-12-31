"""The audio of an AVI's punched range: the offload keeps a short hash per codec unit instead of the bytes, and a
rebuild makes the bytes again from another release (the donor), packed into exactly the original's chunks.

The idx1 (or OpenDML) index stays on disk and fixes every chunk's offset and size, so a rebuilt unit must have the
original's size. Per audio stream, best first:
  1. the donor holds the same units: each is found by its hash and copied (the result is the original's bytes);
  2. the units are encoded from the donor to the original's size: MP3 without the bit reservoir, one encode per bit
     rate the original's frames use and each frame refitted into the original's bit rate, padding and CRC bit; AC-3 and
     MP2 at the original's bit rate (their frame sizes are fixed); PCM, A-law, mu-law and ADPCM blocks by construction.
An MP3 frame may read its data from the frames before it (main_data_begin), so a cut keeps the frames from the last
one with main_data_begin 0 up to the cut: the first original frame after a rebuilt stretch then decodes as before.

The offload's file (subkeep.KeepTap) holds, per stream, a table of (size, flag, hash) per unit and the bytes of every
chunk payload outside the holes: the stream's bytes before its first unit and after its last, and the guard bytes
beside each video keyframe (a candidate cut of a rebuild).
"""

from __future__ import annotations

import array
import bisect
import hashlib
import os
import struct
import subprocess
import sys
from types import SimpleNamespace

from . import stitch as sx

# kinds whose rebuild the lab has passed (job 2832: MP3 CBR/VBR/CRC/no-tile and AC-3; job 2928: MP2 44.1/48 kHz, PCM u8/s16/s24,
# A-law, mu-law, IMA and MS ADPCM, 18 of 18; both rungs, zero new decode errors, Plex seams clean); the offload punches the audio of these (the rest stays on disk with the rest of the range's bytes).
# The lab turns on more with TIERING_AVI_AUDIO="mp3,ac3,mp2,pcm_s16,..." (DTS has no rung 2 and cannot be turned on).
_ENABLE = {"mp3", "mp2", "ac3", "pcm_u8", "pcm_s16", "pcm_s24", "pcm_s32", "pcm_f32", "pcm_f64", "alaw", "ulaw", "ima", "msadpcm"}
PROVEN: frozenset = frozenset(os.environ.get("TIERING_AVI_AUDIO", "mp3,ac3,mp2,pcm_u8,pcm_s16,pcm_s24,alaw,ulaw,ima,msadpcm").split(",")) & _ENABLE

MAXBACK = 1000  # frames searched back from a cut for one with main_data_begin 0 (26 s of MP3)
NEED = -1  # a header that needs more bytes to be read
_MAGIC = b"AUD1"
_TH = struct.Struct("<4s12s16sQQIQ")  # magic, kind, first unit's first bytes, bytes before the first unit, total, units, units of the stream before the first
_TU = struct.Struct("<HB8s")  # size, 1 when no earlier frame is needed, hash
_FIXED = {  # kind -> (ffmpeg encoder, extra args)
    "pcm_u8": "pcm_u8", "pcm_s16": "pcm_s16le", "pcm_s24": "pcm_s24le", "pcm_s32": "pcm_s32le",
    "pcm_f32": "pcm_f32le", "pcm_f64": "pcm_f64le", "alaw": "pcm_alaw", "ulaw": "pcm_mulaw",
    "ima": "adpcm_ima_wav", "msadpcm": "adpcm_ms"}
# samples the encoder-decoder chain delays a signal: the MKV table's, so the two cannot differ again (mp2 stood at 0 here from
# a test whose PCM donor was not lined up to the original's decode: every MP2 stretch played 10 ms late, lab chain)
_DELAY = {"mp3": sx.ENC_DELAY["libmp3lame"], "mp2": sx.ENC_DELAY["mp2"], "ac3": sx.ENC_DELAY["ac3"]}
_SPF = {"mp3": 1152, "mp2": 1152, "ac3": 1536}
_AC3_BR = [32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 448, 512, 576, 640]
_BR = {(1, 1): [0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448],
       (1, 2): [0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384],
       (1, 3): [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320],
       (0, 1): [0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256],
       (0, 2): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]}
_BR[(0, 3)] = _BR[(0, 2)]
_SR = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}
_LAYOUT = {1: "mono", 2: "stereo", 3: "3.0", 4: "3.0(back)", 5: "4.0", 6: "quad(side)", 7: "5.0"}


# ---------------------------------------------------------------- what a stream is

def kind_of(wfx) -> str | None:
    """the audio kind of a WAVEFORMATEX, None for a format this module does not take apart"""
    if not wfx or len(wfx) < 16:
        return None
    tag, ch, _sr, _abps, align, bits = struct.unpack_from("<HHIIHH", wfx)
    if tag == 0xFFFE and len(wfx) >= 40:
        tag = struct.unpack_from("<H", wfx, 24)[0]  # the sub-format GUID's first two bytes
    if tag == 0x55:
        return "mp3"
    if tag == 0x50:
        return "mp2"
    if tag == 0x2000:
        return "ac3"
    if tag == 0x2001:
        return "dts"
    if tag == 1 and bits in (8, 16, 24, 32):
        return "pcm_" + {8: "u8", 16: "s16", 24: "s24", 32: "s32"}[bits]
    if tag == 3 and bits in (32, 64):
        return "pcm_f%d" % bits
    if tag == 6:
        return "alaw"
    if tag == 7:
        return "ulaw"
    if tag in (0x11, 2) and ch and align:
        return "ima" if tag == 0x11 else "msadpcm"
    return None


def _ints(wfx):
    return struct.unpack_from("<HHIIHH", wfx)  # tag, channels, rate, bytes per second, block align, bits


# ---------------------------------------------------------------- units

def _mpa(b, i, kind="mp3"):
    """(size, flag) of the MPEG audio frame at b[i], None when no frame starts there, NEED when b ends too soon"""
    if len(b) - i < 4:
        return NEED
    x = b[i:i + 4]
    ver, lay = (x[1] >> 3) & 3, 4 - ((x[1] >> 1) & 3)
    if x[0] != 0xFF or x[1] & 0xE0 != 0xE0 or ver == 1 or lay == 4 or lay != (3 if kind == "mp3" else 2):
        return None
    bri, sri = x[2] >> 4, (x[2] >> 2) & 3
    if bri in (0, 15) or sri == 3:
        return None
    br, sr, pad = _BR[(int(ver == 3), lay)][bri] * 1000, _SR[ver][sri], (x[2] >> 1) & 1
    size = 72 * br // sr + pad if lay == 3 and ver != 3 else 144 * br // sr + pad
    if lay == 2 and x[1] & 1 == 0:
        return None  # an MP2 with a CRC is refitted by nobody here
    if lay == 3:
        o = i + 4 + (0 if x[1] & 1 else 2)
        if len(b) - o < 2:
            return NEED
        mdb = (b[o] << 1 | b[o + 1] >> 7) if ver == 3 else b[o]
        return size, int(mdb == 0)
    return size, 1


def _ac3(b, i, kind="ac3"):
    if len(b) - i < 6:
        return NEED
    if b[i] != 0x0B or b[i + 1] != 0x77:
        return None
    fs, code = b[i + 4] >> 6, b[i + 4] & 63
    if fs == 3 or code > 37 or b[i + 5] >> 3 > 8:
        return None
    br = _AC3_BR[code >> 1]
    words = 2 * br if fs == 0 else 3 * br if fs == 2 else br * 1536000 // 705600 + (code & 1)
    return words * 2, 1


def _dts(b, i, kind="dts"):
    if len(b) - i < 8:
        return NEED
    if bytes(b[i:i + 4]) != b"\x7f\xfe\x80\x01":
        return None
    size = ((int.from_bytes(b[i + 4:i + 8], "big") >> 4) & 0x3FFF) + 1
    return (size, 1) if size >= 95 else None


_HDR = {"mp3": _mpa, "mp2": _mpa, "ac3": _ac3, "dts": _dts}


def h8(b) -> bytes:
    return hashlib.blake2b(b, digest_size=8).digest()


class Splitter:
    """Cuts a stream that arrives in pieces into the codec's units. units: (start, size, flag, hash), start counted
    in stream bytes; head: where the first whole unit starts (bytes before it are the end of one from before).
    ValueError when a unit is followed by anything but another unit."""

    def __init__(self, kind):
        self.kind, self.fn = kind, _HDR[kind]
        self.buf, self.base, self.head, self.units = bytearray(), 0, None, []

    def add(self, data):
        self.buf += data
        b, kind, fn = self.buf, self.kind, self.fn
        cur = 0
        if self.head is None:
            while cur < len(b):
                h = fn(b, cur, kind)
                if h == NEED:
                    break
                if h:
                    nx = fn(b, cur + h[0], kind) if cur + h[0] < len(b) else NEED
                    if nx == NEED:
                        break  # the next header is not here yet: the first one is not yet certain
                    if nx:
                        self.head = self.base + cur
                        break
                cur += 1
        if self.head is not None:
            while cur < len(b):
                h = fn(b, cur, kind)
                if h == NEED:
                    break
                if not h:
                    raise ValueError("bytes that are no %s frame at %d" % (kind, self.base + cur))
                if cur + h[0] > len(b):
                    break
                self.units.append((self.base + cur, h[0], h[1], h8(b[cur:cur + h[0]])))
                cur += h[0]
        del b[:cur]
        self.base += cur

    def end(self):
        """total stream bytes seen"""
        return self.base + len(self.buf)


def split(kind, data):
    """(head, units, total) of a whole byte string"""
    sp = Splitter(kind)
    sp.add(data)
    return sp.head, sp.units, sp.end()


# ---------------------------------------------------------------- the offload's side

def _chunks(lay, n, lo, hi):
    """(first, end) of the chunks of stream n wholly inside [lo, hi); ValueError when they are not in file order"""
    offs, sizes = lay.ach[n]
    i = bisect.bisect_left(offs, lo + 8)
    j = i
    while j < len(offs) and offs[j] + sizes[j] <= hi:
        j += 1
    if any(offs[k + 1] < offs[k] + sizes[k] for k in range(i, j - 1)):
        raise ValueError("audio chunks out of order in the file")
    return i, j


def edge(S, E, F, pc, res):
    """(first unit starting at or after the stream byte pc, guard) for a cut at pc: a rebuild that begins at the cut
    starts with the first; one that ends there ends before the guard, the first of the units kept up to the cut (an
    MP3 frame with main_data_begin 0 at or before the cut, so the kept frames after it read only kept bytes). guard
    None when no such frame is within MAXBACK units."""
    n = len(S)
    u, g = bisect.bisect_left(S, pc), bisect.bisect_right(E, pc)
    m = g
    while res and g < n and not F[g] and S[g] != pc:  # a unit that starts at the cut is remade, with no back reference
        g -= 1
        if g < 0 or g <= m - MAXBACK:
            return u, None
    return u, g


def _span(S, E, pc, g):
    """stream byte where a rebuild that ends at the cut pc stops: the start of the guard unit"""
    return S[g] if g < len(S) else (E[-1] if E else pc)


def _mdb(h):
    """(main_data_begin, bytes of the header, CRC and side information) of the MP3 frame that starts h"""
    mpeg1, mono = (h[1] >> 3) & 3 == 3, h[3] >> 6 == 3
    sl = (17 if mono else 32) if mpeg1 else (9 if mono else 17)
    o = 4 if h[1] & 1 else 6
    if len(h) < o + 2:
        raise ValueError("short MP3 header")
    return ((h[o] << 1 | h[o + 1] >> 7) if mpeg1 else h[o]), o + sl


def _tail(rd, S, g):
    """(j, start) for a cut before unit g when no unit before it is free of back references: the kept bytes begin at
    the stream byte start, the rebuild stops with unit j - 1 (which keeps its last S[j] - start bytes) and the units
    from j on read back only kept bytes. None when the bytes they read back reach beyond the unit before."""
    j = start = g
    start = S[g]
    for _ in range(4):
        try:
            mdb, hl = _mdb(rd(S[j], 40))
        except ValueError:
            return None
        start = min(start, S[j] - mdb)
        if j and start >= S[j - 1] + hl:
            return j, start
        if not j:
            return None
        j -= 1
        start = min(start, S[j])
    return None


def _stream_read(lay, offs, cum, pos, n):
    """n bytes of the stream from byte pos on"""
    out, k = b"", bisect.bisect_right(cum, pos) - 1
    while len(out) < n and k < len(offs):
        a = pos + len(out) - cum[k]
        out += lay._read(offs[k] + a, min(n - len(out), cum[k + 1] - cum[k] - a))
        k += 1
    return out


def keep_plan(lay, lo, hi, cuts, kinds=None):
    """({stream: table bytes}, [(file offset, size)] holes) for an AVI's audio in [lo, hi): the holes are the payload
    bytes the offload does not keep. cuts: file offsets a rebuild may start or end at (the video keyframes)."""
    kinds = PROVEN if kinds is None else kinds
    tables, holes = {}, []
    for n, t in lay.tracks.items():
        kind = kind_of(t.get("wfx")) if t["type"] == 2 and n in lay.ach else None
        if kind not in kinds:
            continue
        try:
            i, j = _chunks(lay, n, lo, hi)
            offs, sizes = lay.ach[n][0][i:j], lay.ach[n][1][i:j]
            cum = [0]
            for z in sizes:
                cum.append(cum[-1] + z)
            if kind in _FIXED:
                al = _ints(t["wfx"])[4]
                if not offs or not _fixed_ok(kind, t["wfx"]) or any(z % al for z in sizes):
                    continue
                tables[n] = _TH.pack(_MAGIC, kind.encode(), b"", 0, cum[-1], 0, 0)
                holes += list(zip(offs, sizes))
                continue
            sp = Splitter(kind)
            for o, z in zip(offs, sizes):
                sp.add(lay._read(o, z))
            pre = Splitter(kind)  # the units before the range give the first one its place in time
            for o, z in zip(*(x[:i] for x in lay.ach[n])):
                pre.add(lay._read(o, z))
        except ValueError:
            continue  # not a clean stream: its bytes stay on disk
        if not sp.units:
            continue
        first = _stream_read(lay, offs, cum, sp.head, 16)
        if len(first) < 16 or (kind == "mp2" and not _mp2_fits(first, [u[1] for u in sp.units])):
            continue  # a stream whose frames no encoder here can remake stays on disk
        S, E, F = ([u[0] for u in sp.units], [u[0] + u[1] for u in sp.units], [u[2] for u in sp.units])
        keep = [(0, sp.head), (E[-1], cum[-1])]
        for c in cuts:
            pc = cum[bisect.bisect_left(offs, c)]
            u, g = edge(S, E, F, pc, kind == "mp3")
            keep.append((pc, S[u] if u < len(S) else cum[-1]))
            if g is None and pc:  # every frame reads back: keep the bytes the frames after the cut read (no rebuild ends at the first byte)
                t = _tail(lambda q, z: _stream_read(lay, offs, cum, q, z), S, bisect.bisect_right(E, pc))
                if t is None:
                    keep = None  # a cut no rebuild could end at: punching would leave bytes nothing can remake
                    break
                keep.append((t[1], pc))
            elif g is not None and (s := _span(S, E, pc, g)) < pc:
                keep.append((s, pc))
        if keep is None:
            continue
        keep.sort()
        tables[n] = _TH.pack(_MAGIC, kind.encode(), first, sp.head, cum[-1], len(sp.units), len(pre.units) + bool(pre.buf)) + b"".join(
            _TU.pack(u[1], u[2], u[3]) for u in sp.units)
        # holes: the stream bytes outside `keep`, cut at the chunk payloads
        p = 0
        gaps = []
        for a, b in keep:
            if a > p:
                gaps.append((p, a))
            p = max(p, b)
        if p < cum[-1]:
            gaps.append((p, cum[-1]))
        for a, b in gaps:
            k = bisect.bisect_right(cum, a) - 1
            while a < b:
                e = min(b, cum[k + 1])
                holes.append((offs[k] + a - cum[k], e - a))
                a, k = e, k + 1
    return tables, sorted(holes)


# ---------------------------------------------------------------- the rebuild's side

def read_table(raw):
    """(kind, first bytes, head, total, [(start, size, flag, hash)], units before the first) of a table record"""
    mg, kind, first, head, total, n, n0 = _TH.unpack_from(raw)
    if mg != _MAGIC:
        raise ValueError("not an audio table")
    units, at = [], head
    for k in range(n):
        z, f, h = _TU.unpack_from(raw, _TH.size + k * _TU.size)
        units.append((at, z, f, h))
        at += z
    return kind.rstrip(b"\0").decode(), first, head, total, units, n0


def _ff(args, secs=300, inp=None):
    """one bounded audio ffmpeg: nice, one thread, 2 GiB of memory, a time limit, no video, its stdout (inp: its stdin)"""
    cmd = ["sh", "-c", 'ulimit -v 2097152; exec nice -n 19 timeout -k 5 %d ffmpeg -nostdin -hide_banner -v error '
           '-threads 1 -filter_threads 1 "$@"' % secs, "sh", *args]
    try:
        r = subprocess.run(cmd, input=inp, capture_output=True, timeout=secs + 30)
    except subprocess.TimeoutExpired:
        raise sx.ToolError("audio ffmpeg still running after %d s" % secs) from None
    if r.returncode:
        raise sx.ToolError("audio ffmpeg failed: %s" % sx.err_text(r.stderr, 150))
    return r.stdout


def _donor_streams(repl):
    """[(audio index, codec, channels, language, commentary)] of the donor's audio streams"""
    out = []
    for k, s in enumerate(x for x in sx.ffprobe_json(repl, "-show_streams").get("streams", []) if x.get("codec_type") == "audio"):
        out.append((k, s.get("codec_name"), int(s.get("channels") or 0), (s.get("tags") or {}).get("language", ""), sx._is_comment(s)))
    return out


def _wav_data(b):
    """the sample bytes of a WAV a pipe produced"""
    p = 12
    while p + 8 <= len(b):
        cid, z = struct.unpack_from("<4sI", b, p)
        if cid == b"data":
            return b[p + 8:] if z in (0, 0xFFFFFFFF) else b[p + 8:p + 8 + z]
        p += 8 + z + (z & 1)
    raise sx.ToolError("no sample data in the encoder's output")


def _crc16(b):
    c = 0xFFFF
    for x in b:
        c ^= x << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x8005 if c & 0x8000 else c << 1) & 0xFFFF
    return c


def _p23(side, mpeg1, mono):
    """bits the frame's main data uses, from its side information's part2_3_length fields"""
    pos = (9 + (5 if mono else 3) + (4 if mono else 8)) if mpeg1 else (8 + (1 if mono else 2))
    nch, step = (1 if mono else 2), 59 if mpeg1 else 63
    tot = 0
    for k in range((2 if mpeg1 else 1) * nch):
        bit = pos + k * step
        v = int.from_bytes(side[bit // 8:bit // 8 + 3], "big") >> (24 - 12 - bit % 8)
        tot += v & 0xFFF
    return tot


def mp3_frame(enc, size, bri, pad, prot, res=0, silent=False):
    """an encoded frame (no bit reservoir) remade as one of exactly `size` bytes with the original's bit rate index,
    padding and CRC bit, its last `res` bytes left for the original's; None when its data does not fit. silent: a frame
    of no data instead (the frame that can carry none, or whose bit rate leaves no room)"""
    mpeg1 = (enc[1] >> 3) & 3 == 3
    mono = enc[3] >> 6 == 3
    sl = (17 if mono else 32) if mpeg1 else (9 if mono else 17)
    o = 4 if enc[1] & 1 else 6
    side, main = enc[o:o + sl], enc[o + sl:]
    mdb = (side[0] << 1 | side[1] >> 7) if mpeg1 else side[0]
    if mdb:
        raise sx.ToolError("the MP3 encoder used the bit reservoir")
    cap = size - 4 - (0 if prot else 2) - sl - res
    if silent:
        side, main, used = bytes(sl), b"", 0
    else:
        used = (_p23(side, mpeg1, mono) + 7) // 8
        if used > cap or used > len(main):
            return None
    h = bytearray(enc[:4])
    h[1] = (h[1] & 0xFE) | prot
    h[2] = bri << 4 | (h[2] & 0x0D) | pad << 1
    crc = b"" if prot else struct.pack(">H", _crc16(bytes(h[2:4]) + side))
    return bytes(h) + crc + side + main[:used] + bytes(cap - used + res)


def _frames(kind, data):
    """[bytes] of the units of an encoder's output"""
    head, units, _t = split(kind, data)
    return [data[u[0]:u[0] + u[1]] for u in units] if units else []


def _mp3_rates(ver, sr):
    """{frame size: (bit rate index, padding)} of this version and rate"""
    out = {}
    for bri in range(1, 15):
        for pad in (0, 1):
            br = _BR[(int(ver == 3), 3)][bri] * 1000
            out.setdefault((72 if ver != 3 else 144) * br // sr + pad, (bri, pad))
    return out


def encode_mp3(repl, di, t0, sizes, first, ch, tail=0, af=None):
    """frames of exactly `sizes` bytes from the donor audio di, whose first frame's content is at donor time t0; the last
    one carries data in all but its last `tail` bytes (they are left zero)"""
    x = first
    ver, sr = (x[1] >> 3) & 3, _SR[(x[1] >> 3) & 3][(x[2] >> 2) & 3]
    prot = x[1] & 1
    rates = _mp3_rates(ver, sr)
    want = []
    for z in sizes:
        if z not in rates:
            raise sx.Unsupported("an MP3 frame size no bit rate makes")
        want.append(rates[z])
    spf = 1152 if ver == 3 else 576
    R = 3
    ts = t0 - R * spf / sr + _DELAY["mp3"] / sr
    if ts < 0:
        raise sx.Refuse("the donor has no audio at the stretch's start")
    brs = _BR[(int(ver == 3), 3)]
    encs, cur = {}, [w[0] for w in want]
    out = [None] * len(sizes)
    for _round in range(6):
        for bri in sorted(set(cur[k] for k in range(len(sizes)) if out[k] is None)):
            if bri not in encs:
                b = _ff(["-ss", "%.6f" % ts, "-t", "%.6f" % ((R + len(sizes) + 3) * spf / sr), "-i", repl, "-vn",
                         "-map", "0:a:%d" % di, *(["-af", af] if af else []), "-ac", str(ch), "-ar", str(sr), "-c:a", "libmp3lame", "-b:a",
                         "%dk" % brs[bri], "-reservoir", "0", "-write_xing", "0", "-id3v2_version", "0", "-f", "mp3", "-"])
                encs[bri] = _frames("mp3", b)
                if len(encs[bri]) < R + len(sizes):
                    raise sx.ToolError("the MP3 encoder made too few frames")
        left = 0
        for k in range(len(sizes)):
            if out[k] is None:
                r = tail * (k == len(sizes) - 1)
                f = mp3_frame(encs[cur[k]][R + k], sizes[k], want[k][0], want[k][1], prot, r)  # the header keeps the original's rate
                if f is None and cur[k] > 1 and _round < 5:
                    cur[k] -= 1  # a smaller frame's data fits where this one's does not
                    left += 1
                else:
                    out[k] = f or mp3_frame(encs[cur[k]][R + k], sizes[k], want[k][0], want[k][1], prot, r, True)
        if not left:
            break
    return out


def _pattern(kind, sr, br, layout):
    """frame sizes an encoder gives for 2 s of silence: the smallest is the size without padding"""
    b = _ff(["-f", "lavfi", "-i", "anullsrc=r=%d:cl=%s" % (sr, layout), "-t", "2", "-c:a", kind, "-b:a", "%dk" % br,
             "-f", kind, "-"])
    return [len(f) for f in _frames(kind, b)]


_PERIOD = 65536  # frames of the padding sequence searched for a phase: mp2's 16-bit accumulator repeats within this


def _pads(kind, sr, br, n, base):
    """(size without padding, padding units of the next n encoder frames from frame 0, bytes per unit), as ffmpeg's encoders pad:
    mp2 (mpegaudioenc.c l.132-137, 530-534): a = (float)(br*1152) / (sr*8.0), frame_frac_incr = (int)((a - floor(a)) * 65536.0), and
    a frame gets one more byte when frame_frac += incr passes 65536; ac3 (ac3enc.c ac3_adjust_frame_size): two more bytes
    while bits_written * sr < samples_written * bit_rate, both counters cut by a second's worth as they pass it"""
    if kind == "mp2":
        a = struct.unpack("f", struct.pack("f", br * 1000 * 1152 / (sr * 8.0)))[0]
        inc = int((a - int(a)) * 65536.0)
        return int(a), bytes((k + 1) * inc // 65536 - k * inc // 65536 for k in range(n)), 1
    out, bw, sw, bit = bytearray(), 0, 0, br * 1000
    for _ in range(n):
        while bw >= bit and sw >= sr:
            bw -= bit
            sw -= sr
        up = bw * sr < sw * bit
        out.append(up)
        bw += (base + 2 * up) * 8
        sw += 1536
    return base, bytes(out), 2


def _phase(kind, sr, br, sizes, R, base=None):
    """the encoder frame number j >= R (within one period) from which ffmpeg's padding gives exactly `sizes`; None when no phase does.
    shortcut: an original padded by exact rational arithmetic (another encoder) matches no phase and stays local; upgrade
    when such streams turn up and a model of that encoder is worth writing"""
    base, pads, step = _pads(kind, sr, br, _PERIOD + R + len(sizes), base)
    d = [z - base for z in sizes]
    if any(z % step or not 0 <= z // step < 2 for z in d):
        return None
    want = bytes(z // step for z in d)
    j = pads.find(want[:64], R)  # the first 64 sizes give the candidates, the whole stretch then settles each
    while 0 <= j < R + _PERIOD:
        if pads[j:j + len(want)] == want:
            return j
        j = pads.find(want[:64], j + 1)
    return None


def _mp2_params(x):
    return (_SR[(x[1] >> 3) & 3][(x[2] >> 2) & 3], _BR[(1 if (x[1] >> 3) & 3 == 3 else 0, 2)][x[2] >> 4],
            "mono" if x[3] >> 6 == 3 else "stereo")


def _mp2_fits(first, sizes):
    """True when the encoder here makes an MP2 stream whose frame sizes are `sizes` (rung 2 cannot fail on sizes then)"""
    try:
        sr, br, layout = _mp2_params(first)
        return _phase("mp2", sr, br, sizes, 4) is not None
    except (sx.ToolError, sx.Unsupported):
        return False


def _fixed_ok(kind, wfx):
    """True when ffmpeg can make this fixed-block stream's blocks at the original's block size: ADPCM needs mono or
    stereo, a power of 2 block size and the samples per block its block size gives"""
    _t, ch, sr, abps, al, _b = _ints(wfx)
    if not (sr and abps and al):  # no rate, byte rate or block size in the header: no times and no whole blocks to divide by
        return False
    if kind not in ("ima", "msadpcm"):
        return True
    spb = (al - 4 * ch) * 2 // ch + 1 if kind == "ima" else (al - 7 * ch) * 2 // ch + 2
    cb = struct.unpack_from("<H", wfx, 16)[0] if len(wfx) >= 18 else 0
    return ch in (1, 2) and al & (al - 1) == 0 and al >= 64 and (cb < 2 or len(wfx) < 20 or struct.unpack_from("<H", wfx, 18)[0] == spb)


def encode_framed(kind, repl, di, t0, sizes, first, ch, af=None):
    """AC-3 or MP2 frames of exactly `sizes` bytes from the donor audio di, at the original's bit rate"""
    if kind == "ac3":
        fs, code = first[4] >> 6, first[4] & 63
        sr, br = (48000, 44100, 32000)[fs], _AC3_BR[code >> 1]
        v = int.from_bytes(first[6:8], "big")  # acmod, the mix levels it asks for, lfeon, dialnorm
        acmod = v >> 13
        pos = 3 + 2 * (acmod & 1 and acmod != 1) + 2 * bool(acmod & 4) + 2 * (acmod == 2)
        lfe, dn = (v >> (15 - pos)) & 1, (v >> (10 - pos)) & 31
        layout = {(7, 1): "5.1", (2, 1): "2.1"}.get((acmod, lfe)) or (_LAYOUT.get(acmod) if not lfe else None)
        if layout is None:
            raise sx.Unsupported("AC-3 channel layout acmod %d lfe %d" % (acmod, lfe))
        extra = ["-dialnorm", str(-(dn or 31))]
    else:
        sr, br, layout = _mp2_params(first)
        extra = []
    spf = _SPF[kind]
    R = 4
    j0 = R
    if kind == "mp2" or sr == 44100:  # the pad-byte pattern depends on a frame's number
        j0 = _phase(kind, sr, br, sizes, R, min(_pattern(kind, sr, br, layout)) if kind == "ac3" else None)
        if j0 is None:
            raise sx.Unsupported("the original's frame sizes follow no encoder's padding pattern")
    ts = t0 - R * spf / sr + _DELAY[kind] / sr
    if ts < 0:
        raise sx.Refuse("the donor has no audio at the stretch's start")
    fmt = "aresample=%d,aformat=sample_fmts=fltp:channel_layouts=%s" % (sr, layout)
    # frame j0 is the original's first: j0-R frames of silence (the phase), then R frames of the donor's audio as warm-up
    pre = ["-f", "lavfi", "-i", "anullsrc=r=%d:cl=%s,atrim=end_sample=%d" % (sr, layout, (j0 - R) * spf)] if j0 > R else []
    dfmt = (af + "," if af else "") + fmt  # the donor's branch only, not the silence
    fg = ("[0:a]%s[s];[1:a:%d]%s[d];[s][d]concat=n=2:v=0:a=1[o]" % (fmt, di, dfmt)) if pre else "[0:a:%d]%s[o]" % (di, dfmt)
    b = _ff([*pre, "-ss", "%.6f" % ts, "-t", "%.6f" % ((R + len(sizes) + 3) * spf / sr), "-i", repl, "-vn",
             "-filter_complex", fg, "-map", "[o]",
             "-c:a", kind, "-b:a", "%dk" % br, *extra, "-f", kind, "-"])
    fr = _frames(kind, b)
    if len(fr) < j0 + len(sizes):
        raise sx.ToolError("the %s encoder made too few frames" % kind)
    out = fr[j0:j0 + len(sizes)]
    if [len(f) for f in out] != list(sizes):
        raise sx.Unsupported("encoded %s frames differ in size from the original's" % kind)
    return out


FIX_EDGE = 2048  # samples of the original just before a fixed-block stretch, matched against the donor's
FIX_SEARCH_S = 0.002  # the offset is found to 1 ms and Matroska times are whole ms: the donor's start is refined within +-2 ms
FIX_CONF = 0.9  # a weaker match (another master) keeps the offset as found


def _wav(fmt, data):
    """a WAV of a WAVEFORMATEX and sample bytes, for ffmpeg to read from a pipe"""
    return (b"RIFF" + struct.pack("<I", 20 + len(fmt) + (len(fmt) & 1) + len(data)) + b"WAVEfmt " + struct.pack("<I", len(fmt)) + fmt
            + bytes(len(fmt) & 1) + b"data" + struct.pack("<I", len(data)) + data)


def _mid(kind):
    """(ffmpeg codec, array code, WAVE tag) of the lossless samples a fixed kind is matched and trimmed in"""
    return ("pcm_f64le", "d", 3) if kind in ("pcm_f32", "pcm_f64") else ("pcm_s32le", "i", 1)


def _mono(raw, ch, code):
    a = array.array(code)
    a.frombytes(raw[:len(raw) // a.itemsize * a.itemsize])
    if sys.byteorder == "big":
        a.byteswap()
    return [sum(a[i:i + ch]) / ch for i in range(0, len(a) - ch + 1, ch)]


def fixed_edge(o, src, kind, wfx, pa):
    """mono samples of the original's stream just before its byte pa, read from the original file itself (outside the
    stretch, so there); None when it cannot be read"""
    _tag, ch, sr, abps, align, _bits = _ints(wfx)
    nb = min(-(-FIX_EDGE * abps // (sr * align)), pa // align) * align  # whole blocks: an ADPCM decode starts at a block
    if not src or nb <= 0:
        return None
    try:
        fd = os.open(src, os.O_RDONLY)
        try:
            raw = o.kread(SimpleNamespace(read=lambda a, b: os.pread(fd, b - a, a)), pa - nb, nb)
        finally:
            os.close(fd)
        if len(raw) != nb:
            return None
        codec, code, _w = _mid(kind)
        return _mono(_ff(["-f", "wav", "-i", "pipe:0", "-c:a", codec, "-f", codec[4:], "-"], inp=_wav(wfx, raw)), ch, code) or None
    except (OSError, sx.ToolError, sx.OrigRefuse):
        return None


def encode_fixed(kind, repl, di, t0, nbytes, wfx, edge=None, af=None):
    """nbytes of PCM, A-law, mu-law or ADPCM from the donor audio di starting at donor time t0. edge: the original's mono
    samples just before the stretch (fixed_edge); the donor's start then moves to the sample that matches them"""
    _tag, ch, sr, abps, align, _bits = _ints(wfx)
    m = round(FIX_SEARCH_S * sr)
    pre = len(edge) + m if edge else 0
    if edge and t0 - pre / sr >= 0:
        codec, code, wtag = _mid(kind)
        fb = ch * array.array(code).itemsize
        w = _wav_data(_ff(["-ss", "%.6f" % (t0 - pre / sr), "-t", "%.6f" % ((pre + m) / sr + nbytes / abps + 0.5), "-i", repl, "-vn",
                           "-map", "0:a:%d" % di, *(["-af", af] if af else []), "-ac", str(ch), "-ar", str(sr), "-c:a", codec, "-f", "wav", "-"]))
        lag, conf = sx.best_lag(edge, _mono(w[:(pre + m) * fb], ch, code), m)
        skip = pre + (lag if conf >= FIX_CONF else 0)
        fmt = struct.pack("<HHIIHH", wtag, ch, sr, sr * fb, fb, 8 * fb // ch)
        enc = ["-block_size", str(align)] if kind in ("ima", "msadpcm") else []
        b = _wav_data(_ff(["-f", "wav", "-i", "pipe:0", "-c:a", _FIXED[kind], *enc, "-f", "wav", "-"], inp=_wav(fmt, w[skip * fb:])))
        if len(b) < nbytes:
            raise sx.Refuse("the donor's audio ends inside the stretch")
        return b[:nbytes]
    args = ["-ss", "%.6f" % t0, "-t", "%.6f" % (nbytes / abps + 0.5), "-i", repl, "-vn", "-map", "0:a:%d" % di,
            *(["-af", af] if af else []), "-ac", str(ch), "-ar", str(sr), "-c:a", _FIXED[kind]]
    if kind in ("ima", "msadpcm"):
        args += ["-block_size", str(align)]
    b = _wav_data(_ff(args + ["-f", "wav", "-"]))
    if len(b) < nbytes:
        raise sx.Refuse("the donor's audio ends inside the stretch")
    return b[:nbytes]


def _copy_units(kind, repl, di, t0, t1):
    """{hash: bytes} of the donor's units of stream di between donor times t0 and t1, copied out without decoding"""
    fmt = {"mp3": "mp3", "mp2": "mp2", "ac3": "ac3", "dts": "dts"}[kind]
    extra = ["-write_xing", "0", "-id3v2_version", "0"] if kind == "mp3" else []
    b = _ff(["-ss", "%.6f" % max(0.0, t0), "-t", "%.6f" % (t1 - max(0.0, t0)), "-i", repl, "-vn", "-map", "0:a:%d" % di,
             "-c:a", "copy", *extra, "-f", fmt, "-"])
    _h, units, _t = split(kind, b)
    return {u[3]: b[u[0]:u[0] + u[1]] for u in units}


_CODEC = {"mp3": "mp3", "mp2": "mp2", "ac3": "ac3", "dts": "dts"}


class Orig:
    """one audio stream of the original inside the kept range: its chunks there, and the time of its bytes"""

    def __init__(self, lay, n, lo, hi):
        self.lay, self.n, self.t = lay, n, lay.tracks[n]
        self.i, j = _chunks(lay, n, lo, hi)
        self.offs, self.sizes = lay.ach[n][0][self.i:j], lay.ach[n][1][self.i:j]
        self.cum = [0]
        for z in self.sizes:
            self.cum.append(self.cum[-1] + z)
        self.glob = [0]  # bytes of the stream before each of its chunks
        for z in lay.ach[n][1]:
            self.glob.append(self.glob[-1] + z)

    def at(self, pc):
        """the stream byte of a cut at file offset pc: the bytes of the chunks whose payload starts before it"""
        return self.cum[bisect.bisect_left(self.offs, pc)]

    def time(self, q):
        """seconds of stream byte q of a stream with a sample size, in the file's own timing (from 0)"""
        t, k = self.t, bisect.bisect_right(self.cum, q) - 1
        g, inside = self.i + k, q - self.cum[k]
        if t["ssize"]:
            return (self.glob[g] + inside) / t["ssize"] * t["tick"] / t["rate"]
        return (self.glob[g] + inside) / _ints(t["wfx"])[3]

    def kread(self, kept, q, n):
        """n bytes of the stream from byte q on, from what the offload kept"""
        out, k = b"", bisect.bisect_right(self.cum, q) - 1
        try:
            while len(out) < n and k < len(self.offs):
                a = q + len(out) - self.cum[k]
                z = min(n - len(out), self.sizes[k] - a)
                out += kept.read(self.offs[k] + a, self.offs[k] + a + z)
                k += 1
        except ValueError as e:
            raise sx.OrigRefuse("the offload did not keep the bytes after the stretch: %s" % e) from e
        return out

    def pieces(self, q0, blob):
        """[(file offset, bytes)] that lay blob over the stream from byte q0 on"""
        out, k, p = [], bisect.bisect_right(self.cum, q0) - 1, 0
        while p < len(blob):
            a = q0 + p - self.cum[k]
            z = min(len(blob) - p, self.sizes[k] - a)
            if z:
                out.append((self.offs[k] + a, blob[p:p + z]))
            p, k = p + z, k + 1
        return out


def _pick(streams, ch):
    """the donor audio stream a rebuild encodes from: English if it has one, else the same channel count, else the first;
    a commentary only when it has nothing else"""
    streams = [s for s in streams if not s[4]] or streams
    for want in (lambda s: s[3] == "eng" and s[2] == ch, lambda s: s[3] == "eng", lambda s: s[2] == ch, lambda s: True):
        for s in streams:
            if want(s):
                return s[0]
    raise sx.Refuse("the replacement has no audio")


def int_kind(kind) -> bool:
    """the encode of a stream of this kind takes integer samples (MP2, integer PCM, A-law, mu-law, ADPCM); MP3, AC-3 and float PCM take float"""
    return kind not in ("mp3", "ac3", "pcm_f32", "pcm_f64")


def _level(win, src, repl, off, o, di, ch, streams, r, kind):
    """the donor filter for donor stream di under original stream o of this kind (upmix and level match), None without a
    window; the report r says what it does"""
    if not win or not src:
        return None
    oi = [k for k, t in sorted(o.lay.tracks.items()) if t["type"] == 2].index(o.n)
    notes = []
    af, info = sx.donor_level(src, oi, repl, di, ch, streams[di][2], win[0], win[1], off, win[2], notes, *win[3:], int_enc=int_kind(kind))
    if info:
        r["level"] = info
    if notes:
        r["level_note"] = notes[0]
    return af


def _unit_rate(kind, first, sr):
    """(samples per unit, sample rate) of a framed stream from its first unit's header"""
    mpeg1 = (first[1] >> 3) & 3 == 3
    spf = _SPF.get(kind, 512) // (1 if kind != "mp3" or mpeg1 else 2)
    return spf, (_SR[(first[1] >> 3) & 3][(first[2] >> 2) & 3] if kind in ("mp3", "mp2")
                 else (48000, 44100, 32000)[first[4] >> 6] if kind == "ac3" else sr)


def seam_reach(lay, kept, at, to, base, cA, cB):
    """(reach_a, reach_b) s: how far the audio stored inside the lost stretch [at, to) lies before cA and after cB, on
    ffmpeg's clock (base: the original's start time, as rebuild's). The stub reads it as zeros, so the plan's reads of the
    original's sound must keep that far from the seams. Audio preloaded ahead of its video is the common case"""
    ra = rb = 0.0
    for n, raw in sorted(kept.aud.items()):
        kind, first, _h, _t, units, n0 = read_table(raw)
        o = Orig(lay, n, kept.klo, kept.khi)
        pa, pb = o.at(at), o.at(to)
        if kind in _FIXED:
            if pb <= pa:
                continue
            t0, t1 = o.time(pa) + base, o.time(pb) + base
        else:
            S = [u[0] for u in units]
            k0, k1 = bisect.bisect_left(S, pa), bisect.bisect_left(S, pb)
            if k1 <= k0:
                continue
            spf, sr_f = _unit_rate(kind, first, _ints(lay.tracks[n]["wfx"])[2])
            t0, t1 = (n0 + k0) * spf / sr_f + base, (n0 + k1) * spf / sr_f + base
        ra, rb = max(ra, cA - t0), max(rb, t1 - cB)
    return ra, rb


def rebuild(lay, kept, at, to, repl, off, base, rep, src=None, win=None):
    """[(file offset, bytes)] that put back the audio of the original's [at, to) for every stream the offload punched.
    off: donor time minus original time; base: the original's start time; src: the original file, read outside the
    stretch to line a fixed-block stream's donor up to the sample; win: (cA, cB, the original's length in s[, level pre, post]) to match the
    donor's level to the original's around the stretch. Refuse when a stream cannot be made."""
    pieces = []
    streams = None
    for n, raw in sorted(kept.aud.items()):
        kind, first, head, total, units, n0 = read_table(raw)
        o = Orig(lay, n, kept.klo, kept.khi)
        if o.cum[-1] != total:
            raise sx.OrigRefuse("the audio chunks are not the ones the offload saw")
        wfx = o.t["wfx"]
        tag, ch, sr, abps, align, _bits = _ints(wfx)
        pa, pb = o.at(at), o.at(to)
        r = rep.setdefault("audio", {})[str(n)] = {"kind": kind}
        if streams is None:
            streams = _donor_streams(repl)
        if not streams:
            raise sx.Refuse("the replacement has no audio")
        if kind in _FIXED:
            if not _fixed_ok(kind, wfx):
                raise sx.OrigRefuse("the %s stream's header has no rate, byte rate or block size" % kind)
            if pb > pa:
                di = _pick(streams, ch)
                blob = encode_fixed(kind, repl, di, o.time(pa) + base + off, pb - pa, wfx, fixed_edge(o, src, kind, wfx, pa),
                                    _level(win, src, repl, off, o, di, ch, streams, r, kind))
                pieces += o.pieces(pa, blob)
                r.update(rung=2, bytes=pb - pa)
            continue
        S, E, F = [u[0] for u in units], [u[0] + u[1] for u in units], [u[2] for u in units]
        u0, _ = edge(S, E, F, pa, kind == "mp3")
        _, g = edge(S, E, F, pb, kind == "mp3")
        tail = 0
        if g is None:
            t = _tail(lambda q, z: o.kread(kept, q, z), S, bisect.bisect_right(E, o.at(to)))
            if t is None:
                raise sx.OrigRefuse("no %s frame without back references before the stretch's end" % kind)
            g, tail = t[0], S[t[0]] - t[1]
        if g <= u0:
            continue
        want = units[u0:g]
        spf, sr_f = _unit_rate(kind, first, sr)
        t0 = (n0 + u0) * spf / sr_f + base + off  # a unit's content is where the stream's units before it put it
        t1 = (n0 + g - 1) * spf / sr_f + base + off + 2 * spf / sr_f
        got = None
        for di, codec, *_ in streams:
            if codec != _CODEC.get(kind):
                continue
            have = _copy_units(kind, repl, di, t0 - 2.0, t1 + 2.0)
            if all(u[3] in have for u in want):
                got = [have[u[3]] for u in want]
                r.update(rung=1, units=len(want))
                break
        if got is None:
            sizes = [u[1] for u in want]
            di = _pick(streams, ch)
            if kind == "dts":
                raise sx.Unsupported("the replacement's DTS frames are not the original's and no open encoder makes DTS")
            af = _level(win, src, repl, off, o, di, ch, streams, r, kind)
            if kind == "mp3":
                got = encode_mp3(repl, di, t0, sizes, first, ch, tail, af)
            else:
                got = encode_framed(kind, repl, di, t0, sizes, first, ch, af)
            r.update(rung=2, units=len(want))
        if [len(f) for f in got] != [u[1] for u in want]:
            raise sx.ToolError("rebuilt %s units differ in size from the original's" % kind)
        if tail:
            got[-1] = got[-1][:-tail]  # the original's bytes there were kept
        pieces += o.pieces(S[u0], b"".join(got))
    return sorted(pieces)
