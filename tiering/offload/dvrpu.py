"""Dolby Vision RPU NAL (HEVC NAL type 62) reader and rewriter: pure bit parsing, no decode.

parse_rpu() reads the header and the base layer mapping far enough to know where the enhancement layer (EL) mapping
sits; drop_el() returns the same RPU without it (profile 8.1 style: disable_residual_flag set, no NLQ), which is what a
base layer alone needs. Layout after ffmpeg's libavcodec/dovi_rpudec.c."""


def unescape(b: bytes) -> bytes:
    """RBSP of a NAL payload: the 00 00 03 emulation prevention bytes taken out"""
    return b.replace(b"\0\0\3", b"\0\0")


def escape(b: bytes) -> bytes:
    out, z = bytearray(), 0
    for x in b:
        if z >= 2 and x <= 3:
            out.append(3)
            z = 0
        out.append(x)
        z = z + 1 if x == 0 else 0
    return bytes(out)


def _crc_table():
    t = []
    for i in range(256):
        c = i << 24
        for _ in range(8):
            c = ((c << 1) ^ 0x04C11DB7) if c & 0x80000000 else c << 1
        t.append(c & 0xFFFFFFFF)
    return t


_CRC = _crc_table()


def crc32_mpeg2(data: bytes) -> int:
    c = 0xFFFFFFFF
    for x in data:
        c = ((c << 8) & 0xFFFFFFFF) ^ _CRC[(c >> 24) ^ x]
    return c


class Bits:
    def __init__(self, b: bytes):
        self.b, self.p, self.n = b, 0, len(b) * 8

    def u(self, k: int) -> int:
        if k == 0:
            return 0
        if self.p + k > self.n:
            raise ValueError("RPU ends early")
        v = int.from_bytes(self.b[self.p >> 3:(self.p + k + 7) >> 3], "big")
        sh = ((self.p + k + 7) & ~7) - (self.p + k)
        self.p += k
        return (v >> sh) & ((1 << k) - 1)

    def ue(self) -> int:
        z = 0
        while self.u(1) == 0:
            z += 1
            if z > 32:
                raise ValueError("bad Exp-Golomb")
        return (1 << z) - 1 + self.u(z)

    def se(self) -> int:
        k = self.ue()
        return (k + 1) >> 1 if k & 1 else -(k >> 1)


def bits_of(b: bytes, lo: int, hi: int) -> str:
    return "".join("{:08b}".format(x) for x in b)[lo:hi]


def parse_rpu(nal: bytes):
    """dict for an HEVC RPU NAL with the header's flags and the bit ranges of its EL mapping, or None when it is not a
    kind this reads (not type 2, a format other than 0, use_prev_vdr_rpu, floating point coefficients, no DM metadata)"""
    if len(nal) < 8 or (nal[0] >> 1) & 0x3F != 62:
        return None
    r = unescape(bytes(nal[2:]))
    if r[0] != 25:
        return None
    r = r[1:]
    g = Bits(r)
    try:
        if g.u(6) != 2:
            return None
        h = {"rpu_format": g.u(11), "profile": g.u(4), "level": g.u(4)}
        if not g.u(1) or h["rpu_format"] & 0x700:  # vdr_seq_info_present
            return None
        g.u(1)
        h["coef_type"] = g.u(2)
        if h["coef_type"] != 0:
            return None
        h["denom"] = g.ue()
        g.u(2), g.u(1)
        h["bl_bits"] = g.ue() + 8
        el = g.ue()
        h["ext_mapping_idc"], h["el_bits"] = el >> 8, (el & 0xFF) + 8
        g.ue()
        g.u(1), g.u(3), g.u(1)
        h["flag_pos"] = g.p
        h["disable_residual"] = g.u(1)
        dm = g.u(1)
        if g.u(1) or not dm:  # use_prev_vdr_rpu
            return None
        use_nlq = not h["disable_residual"]
        g.ue(), g.ue(), g.ue()  # vdr_rpu_id, mapping_color_space, mapping_chroma_format_idc
        npiv = []
        for _ in range(3):
            npiv.append(g.ue() + 2)
            for _ in range(npiv[-1]):
                g.u(h["bl_bits"])
        if use_nlq:
            h["nlq_hdr"] = (g.p, g.p + 3 + 2 * h["bl_bits"])
            h["nlq_method"] = g.u(3)
            g.u(h["bl_bits"]), g.u(h["bl_bits"])
        g.ue(), g.ue()  # num_x_partitions, num_y_partitions
        d = h["denom"]
        for c in range(3):
            for _ in range(npiv[c] - 1):
                idc = g.ue()
                if idc == 0:
                    order = g.ue() + 1
                    if order == 1 and g.u(1):
                        return None  # linear_interp_flag
                    for _ in range(order + 1):
                        g.se(), g.u(d)
                elif idc == 1:
                    o = g.u(2) + 1
                    g.se(), g.u(d)
                    for _ in range(o * 7):
                        g.se(), g.u(d)
                else:
                    return None
        if use_nlq:
            lo = g.p
            nlq = []
            for _ in range(3):
                off = g.u(h["el_bits"])
                vin = (g.ue() << d) | g.u(d)
                if h["nlq_method"] != 0:
                    return None
                sl = (g.ue() << d) | g.u(d)
                th = (g.ue() << d) | g.u(d)
                nlq.append((off, vin, sl, th))
            h["nlq_data"] = (lo, g.p)
            h["nlq"] = nlq
        h["dm_pos"] = g.p
        h["rbsp"] = r
        return h
    except ValueError:
        return None


def is_mel(h) -> bool:
    """minimum enhancement layer: the NLQ residual is all deadzone (no slope), whatever the base picture"""
    return bool(h.get("nlq")) and all(sl == 0 for _o, _v, sl, _t in h["nlq"])


def drop_el(nal: bytes):
    """the RPU NAL without its EL mapping (disable_residual_flag set, the NLQ header and data cut), CRC redone; None when
    this RPU cannot be rewritten (see parse_rpu); one with no EL mapping comes back as it is"""
    h = parse_rpu(nal)
    if h is None:
        return None
    if "nlq_data" not in h:
        return bytes(nal)
    r = h["rbsp"]
    s = bits_of(r, 0, len(r) * 8)
    f, (a, b), (c, d_) = h["flag_pos"], h["nlq_hdr"], h["nlq_data"]
    # the DM section (scene refresh, matrices) is bits, then its extension blocks are byte aligned: find where
    g = Bits(r)
    g.p = h["dm_pos"]
    try:
        g.ue(), g.ue(), g.ue()
        g.p += 9 * 16 + 3 * 32 + 9 * 16 + 3 * 16 + 32 + 5 + 2 + 2 + 2 + 12 + 12 + 10
        g.ue()
    except ValueError:  # it ends inside the DM section
        return None
    tail_from = (g.p + 7) // 8  # first byte after the alignment
    end = len(r) - 5 if r[-1] == 0x80 else None
    if end is None or end < tail_from:
        return None
    body = s[:f] + "1" + s[f + 1:a] + s[b:c] + s[d_:g.p]
    body += "0" * (-len(body) % 8)  # g.p is just after ue(num_ext_blocks); the old bytes follow its alignment
    payload = int(body, 2).to_bytes(len(body) // 8, "big") + r[tail_from:end]
    crc = crc32_mpeg2(payload).to_bytes(4, "big")
    return bytes(nal[:2]) + escape(b"\x19" + payload + crc + b"\x80")
