"""Codec units of lossy-extension audio (AC-3 / E-AC-3 access units, TrueHD access units, DTS frames).

Two releases of one source usually carry the same audio units byte for byte, but their muxers group units
into blocks differently, so a rebuild compares and copies by unit, not by container block. `split` cuts a
block's (or an elementary stream's) bytes into units; `hashes` gives each one a short hash; `best_shift` finds
where one release's unit sequence sits in another's.
"""

from __future__ import annotations

import collections
import hashlib

# bytes of a frame in 16-bit words, by frmsizecod, for fscod 0 (48 kHz), 1 (44.1 kHz), 2 (32 kHz)
_AC3_WORDS = [(64, 69, 96), (64, 70, 96), (80, 87, 120), (80, 88, 120), (96, 104, 144), (96, 105, 144),
              (112, 121, 168), (112, 122, 168), (128, 139, 192), (128, 140, 192), (160, 174, 240), (160, 175, 240),
              (192, 208, 288), (192, 209, 288), (224, 243, 336), (224, 244, 336), (256, 278, 384), (256, 279, 384),
              (320, 348, 480), (320, 349, 480), (384, 417, 576), (384, 418, 576), (448, 487, 672), (448, 488, 672),
              (512, 557, 768), (512, 558, 768), (640, 696, 960), (640, 697, 960), (768, 835, 1152), (768, 836, 1152),
              (896, 975, 1344), (896, 976, 1344), (1024, 1114, 1536), (1024, 1115, 1536), (1152, 1253, 1728),
              (1152, 1254, 1728), (1280, 1393, 1920), (1280, 1394, 1920)]
HASH_BYTES = 8
CODECS = ("A_AC3", "A_EAC3", "A_TRUEHD", "A_DTS")


class UnitError(ValueError):
    """the bytes do not walk as whole units of the codec"""


def _ac3_frame(b, i):
    """(size in bytes, is a dependent substream) of the AC-3 or E-AC-3 syncframe at b[i]"""
    if b[i:i + 2] != b"\x0b\x77" or len(b) < i + 6:
        raise UnitError("no AC-3 sync at %d" % i)
    bsid = b[i + 5] >> 3
    if bsid <= 10:  # AC-3
        fscod, code = b[i + 4] >> 6, b[i + 4] & 0x3F
        if fscod == 3 or code >= len(_AC3_WORDS):
            raise UnitError("bad AC-3 header at %d" % i)
        return _AC3_WORDS[code][fscod] * 2, False
    return (((b[i + 2] & 7) << 8 | b[i + 3]) + 1) * 2, (b[i + 2] >> 6) == 1


def _truehd_au(b, i):
    if len(b) < i + 4:
        raise UnitError("short TrueHD unit at %d" % i)
    n = ((b[i] & 0xF) << 8 | b[i + 1]) * 2
    if n < 4:
        raise UnitError("bad TrueHD length at %d" % i)
    return n


def _dts_frame(b, i):
    """(core frame size, extension substream size following it, or 0)"""
    if b[i:i + 4] != b"\x7f\xfe\x80\x01" or len(b) < i + 10:
        raise UnitError("no DTS core sync at %d" % i)
    n = ((b[i + 5] & 3) << 12 | b[i + 6] << 4 | b[i + 7] >> 4) + 1
    j, ext = i + n, 0
    while b[j + ext:j + ext + 4] == b"\x64\x58\x20\x25" and len(b) >= j + ext + 10:  # DTS-HD extension substreams
        v = int.from_bytes(b[j + ext + 4:j + ext + 10], "big")  # 8 user bits, 2 index, 1 size type, then the sizes
        hb, sb = (12, 20) if v >> 37 & 1 else (8, 16)
        ext += ((v >> (37 - hb - sb)) & ((1 << sb) - 1)) + 1
    return n, ext


def split(codec, b):
    """The units of the bytes b (whole units, from the first one's start) as a list of bytes objects.
    A_AC3 and A_EAC3 give one unit per access unit (an independent frame and its dependent ones)."""
    out, i = [], 0
    while i < len(b):
        if codec in ("A_AC3", "A_EAC3"):
            n, dep = _ac3_frame(b, i)
            if dep and out:
                out[-1] += bytes(b[i:i + n])
            else:
                out.append(bytes(b[i:i + n]))
        elif codec == "A_TRUEHD":
            n = _truehd_au(b, i)
            out.append(bytes(b[i:i + n]))
        elif codec == "A_DTS":
            n, ext = _dts_frame(b, i)
            n += ext
            out.append(bytes(b[i:i + n]))
        else:
            raise UnitError("no unit splitter for %s" % codec)
        if i + n > len(b):
            raise UnitError("last unit cut short")
        i += n
    return out


def hashes(units):
    return [hashlib.blake2b(u, digest_size=HASH_BYTES).digest() for u in units]


def group_hashes(units, n, phase=0):
    """one hash for each run of n units, the first run starting at unit `phase` (what an offload records for
    units it punches: 8 bytes per run, so TrueHD's 1200 units a second cost n times less)"""
    return [hashlib.blake2b(b"".join(units[i:i + n]), digest_size=HASH_BYTES).digest()
            for i in range(phase, len(units) - n + 1, n)]


def best_shift(orig, donor):
    """(shift, share): donor[i + shift] == orig[i] for `share` of orig's units at the shift most of them agree on"""
    where = collections.defaultdict(list)
    for j, h in enumerate(donor):
        where[h].append(j)
    votes = collections.Counter(j - i for i, h in enumerate(orig) for j in where.get(h, ()))
    if not votes:
        return 0, 0.0
    shift, n = votes.most_common(1)[0]
    return shift, n / max(1, len(orig))
