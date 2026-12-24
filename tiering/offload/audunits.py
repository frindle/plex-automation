"""Codec units of an audio block, and their short hashes.

Muxers group a codec's units (an AC-3 or E-AC-3 syncframe, a DTS frame) differently: one per block, several laced in
one block, an E-AC-3 independent frame with its dependent ones. Two releases of one source carry the same units
yet different blocks, so the offload records, and a rebuild compares, a hash per UNIT. A codec with no framing
here (AAC, Opus, Vorbis, FLAC, ALAC, MP3, MP2: every muxer writes one unit per block) counts the block as the unit.
"""

import hashlib

HASH_LEN = 5  # bytes of sha1 kept per unit: 2^-40 for two different units to collide at the same place

# AC-3 syncframe size in 16-bit words by [fscod][frmsizecod] (A/52 table 4.13)
_AC3_WORDS = (
    (64, 64, 80, 80, 96, 96, 112, 112, 128, 128, 160, 160, 192, 192, 224, 224, 256, 256, 320, 320, 384, 384, 448, 448,
     512, 512, 640, 640, 768, 768, 896, 896, 1024, 1024, 1152, 1152, 1280, 1280),
    (69, 70, 87, 88, 104, 105, 121, 122, 139, 140, 174, 175, 208, 209, 243, 244, 278, 279, 348, 349, 417, 418, 487, 488,
     557, 558, 696, 697, 835, 836, 975, 976, 1114, 1115, 1253, 1254, 1393, 1394),
    (96, 96, 120, 120, 144, 144, 168, 168, 192, 192, 240, 240, 288, 288, 336, 336, 384, 384, 480, 480, 576, 576, 672, 672,
     768, 768, 960, 960, 1152, 1152, 1344, 1344, 1536, 1536, 1728, 1728, 1920, 1920),
)
DTS_SYNC = b"\x7f\xfe\x80\x01"
DTS_EXT_SYNC = b"\x64\x58\x20\x25"  # a DTS-HD extension substream


def unlace(data: bytes, lace: int) -> list:
    """the frames of a laced block's data (lace: the block flags' 0x06 bits)"""
    if not lace:
        return [data]
    n, p = data[0] + 1, 1
    if lace == 0x04:  # fixed size
        k = (len(data) - 1) // n
        return [data[1 + i * k:1 + (i + 1) * k] for i in range(n)]
    sizes = []
    if lace == 0x02:  # Xiph
        for _ in range(n - 1):
            s = 0
            while data[p] == 255:
                s, p = s + 255, p + 1
            sizes.append(s + data[p])
            p += 1
    else:  # EBML: the first size, then signed differences
        for i in range(n - 1):
            ln = 1
            while not data[p] & (0x80 >> (ln - 1)):
                ln += 1
                if ln > 8:  # a zero size byte has no length marker: the loop would never end
                    raise ValueError("bad lace")
            v = int.from_bytes(data[p:p + ln], "big") & ((1 << (7 * ln)) - 1)
            sizes.append(v if i == 0 else sizes[-1] + v - ((1 << (7 * ln - 1)) - 1))
            p += ln
    sizes.append(len(data) - p - sum(sizes))
    out = []
    for s in sizes:
        if s < 0:
            raise ValueError("bad lace")
        out.append(data[p:p + s])
        p += s
    return out


def _frames(data: bytes, size_at) -> list:
    """data cut into syncframes (0B77) of the sizes size_at(pos) gives; the whole of it when they do not tile it"""
    out, p = [], 0
    while p < len(data):
        n = size_at(data, p) if data[p:p + 2] == b"\x0b\x77" and len(data) - p >= 6 else 0
        if not n or p + n > len(data):
            return [data]
        out.append(data[p:p + n])
        p += n
    return out


def _ac3_size(d, p):
    fs, code = d[p + 4] >> 6, d[p + 4] & 63
    return 2 * _AC3_WORDS[fs][code] if fs < 3 and code < 38 else 0


def _eac3_size(d, p):
    return 2 * (((d[p + 2] & 7) << 8 | d[p + 3]) + 1)


def _truehd_aus(data: bytes) -> list:
    """data cut into TrueHD access units (the low 12 bits of the first two bytes: length in 16-bit words); the whole of it when they do not tile it"""
    out, p = [], 0
    while p < len(data):
        n = 2 * ((data[p] & 0xF) << 8 | data[p + 1]) if len(data) - p >= 4 else 0
        if n < 4 or p + n > len(data):
            return [data]
        out.append(data[p:p + n])
        p += n
    return out


def _dts_frames(fr: bytes) -> list:
    """a DTS block's frames: a core frame (its own size) with the DTS-HD extension substreams (sync 64582025, their
    sizes in the header) that follow it; where the sizes do not tile the block, cut at each core sync instead"""
    out, p = [], 0
    while p < len(fr):
        if fr[p:p + 4] != DTS_SYNC or len(fr) - p < 10:
            break
        q = p + ((fr[p + 5] & 3) << 12 | fr[p + 6] << 4 | fr[p + 7] >> 4) + 1
        while fr[q:q + 4] == DTS_EXT_SYNC and len(fr) - q >= 10:
            v = int.from_bytes(fr[q + 4:q + 10], "big")  # 8 user bits, 2 index, 1 size type, then the sizes
            hb, sb = (12, 20) if v >> 37 & 1 else (8, 16)
            q += ((v >> (37 - hb - sb)) & ((1 << sb) - 1)) + 1
        if q > len(fr):
            break
        out.append(fr[p:q])
        p = q
    if p == len(fr) and out:
        return out
    cuts, p = [], 0
    while (p := fr.find(DTS_SYNC, p)) >= 0:
        cuts.append(p)
        p += 4
    return [fr[a:b] for a, b in zip(cuts, cuts[1:] + [len(fr)])]


def split(codec: str, data: bytes, lace: int = 0) -> list:
    """the codec units of one block; the block (each frame of a laced one) when the codec has no framing here"""
    out = []
    for fr in unlace(data, lace):
        if codec == "A_AC3":
            out += _frames(fr, _ac3_size)
        elif codec == "A_EAC3":
            out += _frames(fr, _eac3_size)
        elif codec == "A_TRUEHD":
            out += _truehd_aus(fr)
        elif codec == "A_DTS" and fr[:4] == DTS_SYNC:
            out += _dts_frames(fr)
        else:
            out.append(fr)
    return out


def unit_hashes(codec: str, data: bytes, lace: int = 0) -> bytes:
    """HASH_LEN bytes per unit of the block, in order"""
    return b"".join(hashlib.sha1(u).digest()[:HASH_LEN] for u in split(codec, data, lace))
