"""Is a candidate NZB a passworded RAR set? One article tells, before AltMount is asked.

``peek(nzb_bytes, cfg)`` finds the first volume of a RAR set in the NZB (the lowest partNN,
else the bare .rar), fetches only its first article with BODY (nntp_stat's connection and
usenet_read's yEnc decoder), and reads the RAR header: RAR4 with encrypted headers (main
flag 0x0080) or an encrypted file (file flag 0x0004); RAR5 with an archive encryption header
(type 4) or a file header whose extra area holds an encryption record (type 0x01).

Answers "encrypted", "clear" or "unknown". It fails open: anything it cannot fetch or parse
is "unknown", and the caller goes on as it would without a peek. Bounded: one article, at
most MAX_BYTES of body, a short connection timeout. Nothing here logs names or hosts.
"""
from __future__ import annotations

import dataclasses
import io
import re
from xml.etree.ElementTree import ParseError, iterparse

from . import nntp_stat
from .nntp_stat import ProviderCfg, _Conn
from .usenet_read import ydecode

MAX_BYTES = 1 << 20  # body bytes of the one article
PEEK_TIMEOUT = 10.0  # seconds, connect and each read

RAR4 = b"Rar!\x1a\x07\x00"
RAR5 = b"Rar!\x1a\x07\x01\x00"
_PART = re.compile(r"\.part0*(\d+)\.rar$", re.I)
_BARE = re.compile(r"\.rar$", re.I)


def first_volume(nzb_bytes: bytes) -> str | None:
    """The message-id of the first article of the set's first volume, or None when the NZB
    holds no RAR set it can name (an obfuscated subject, no .rar file)."""
    parts, bare = [], []
    try:
        subject, ids = "", []
        for ev, el in iterparse(io.BytesIO(nzb_bytes), events=("start", "end")):
            tag = el.tag.rsplit("}", 1)[-1]
            if ev == "start" and tag == "file":
                subject, ids = el.get("subject") or "", []
            elif ev == "end" and tag == "segment":
                try:
                    ids.append((int(el.get("number", "0")), (el.text or "").strip()))
                except ValueError:
                    pass
            elif ev == "end" and tag == "file":
                first = next((m for n, m in sorted(ids) if n == 1 and m), None)
                q = re.search(r'"([^"]+)"', subject)
                name = q.group(1) if q else subject.strip()
                m = _PART.search(name)
                if first and m:
                    parts.append((int(m.group(1)), first))
                elif first and _BARE.search(name):
                    bare.append(first)
                el.clear()
    except ParseError:
        return None
    if parts:
        return min(parts)[1]
    return bare[0] if bare else None


def _vint(b: bytes, i: int):
    """RAR5 variable-length integer at i -> (value, next index); None past the end."""
    v = shift = 0
    while i < len(b) and shift < 70:
        c = b[i]
        v |= (c & 0x7F) << shift
        i += 1
        if not c & 0x80:
            return v, i
        shift += 7
    return None


def _rar4(b: bytes) -> str:
    i = len(RAR4)
    for _ in range(8):  # a few blocks: main header, comments, the first file
        if i + 7 > len(b):
            return "unknown"
        typ, flags, size = b[i + 2], int.from_bytes(b[i + 3:i + 5], "little"), \
            int.from_bytes(b[i + 5:i + 7], "little")
        if typ == 0x73 and flags & 0x0080:
            return "encrypted"  # the headers themselves are encrypted
        if typ == 0x74:
            return "encrypted" if flags & 0x0004 else "clear"
        if size < 7:
            return "unknown"
        add = 0
        if flags & 0x8000 and i + 11 <= len(b):
            add = int.from_bytes(b[i + 7:i + 11], "little")
        i += size + add
    return "unknown"


def _rar5(b: bytes) -> str:
    i = len(RAR5)
    for _ in range(8):
        i += 4  # header crc32
        r = _vint(b, i)
        if r is None:
            return "unknown"
        hsize, i = r
        end = i + hsize
        t = _vint(b, i)
        f = t and _vint(b, t[1])
        if not t or not f:
            return "unknown"
        typ, (flags, j) = t[0], f
        if typ == 4:
            return "encrypted"  # archive encryption header: everything after is encrypted
        extra = data = 0
        if flags & 1:
            r = _vint(b, j)
            if r is None:
                return "unknown"
            extra, j = r
        if flags & 2:
            r = _vint(b, j)
            if r is None:
                return "unknown"
            data, j = r
        if typ == 2:  # file header
            if end > len(b) or extra > hsize:
                return "unknown"
            area = b[end - extra:end]
            k = 0
            while k < len(area):
                s = _vint(area, k)
                if s is None:
                    return "unknown"
                size, k2 = s
                ty = _vint(area, k2)
                if ty is None or size == 0:
                    return "unknown"
                if ty[0] == 0x01:
                    return "encrypted"  # file encryption record
                k = k2 + size
            return "clear"
        i = end + data
    return "unknown"


def classify(head: bytes) -> str:
    """"encrypted", "clear" or "unknown" for the first bytes of a RAR volume."""
    if head.startswith(RAR5):
        return _rar5(head)
    if head.startswith(RAR4):
        return _rar4(head)
    return "unknown"


def peek(nzb_bytes: bytes, cfg: ProviderCfg | None, conn_factory=_Conn) -> str:
    """"encrypted", "clear" or "unknown" for an NZB. Never raises."""
    if cfg is None:
        return "unknown"
    conn = pcfg = None
    ok = False
    try:
        mid = first_volume(nzb_bytes)
        if mid is None:
            return "unknown"
        pcfg = dataclasses.replace(cfg, timeout=min(cfg.timeout, PEEK_TIMEOUT))
        # a link from the shared budget, so parallel peeks never add to a full one (no link: unknown)
        conn = nntp_stat.take(pcfg, factory=conn_factory)
        lines = conn.body(mid)
        ok = True  # the link answered; a missing, long or bad article is not its fault
        if not lines or sum(len(x) + 1 for x in lines) > MAX_BYTES:
            return "unknown"
        _info, data = ydecode(lines)
        return classify(data)
    except Exception:  # fail open, whatever went wrong
        return "unknown"
    finally:
        if conn is not None:
            try:
                if ok and pcfg.timeout < cfg.timeout and getattr(conn, "sock", None):
                    conn.sock.settimeout(cfg.timeout)  # the next taker expects the provider's own
                nntp_stat.give(pcfg, conn, ok=ok, factory=conn_factory)
            except Exception:
                pass
