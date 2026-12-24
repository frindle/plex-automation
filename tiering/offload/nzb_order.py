"""Put the volumes of a RAR set in the order their headers say.

Some NZBs label the volumes of a RAR set wrongly (part16 holds volume 17 and the other
way round) and mix label widths (part01..part09, then part010..). AltMount follows the
labels and fails with "bad volume number". ``fix_rar_order`` reads each volume's real
index from its own header and, only when all of them read cleanly and form exactly
1..N, relabels the subjects and puts the volume ``<file>`` elements in true order.

Anything else (an article that cannot be fetched, an unknown format, a duplicate index)
returns the input bytes unchanged. It never raises on bad data.
"""
from __future__ import annotations

import io
import re
import time
import xml.etree.ElementTree as ET

RAR5_SIG = b"Rar!\x1a\x07\x01\x00"
RAR4_SIG = b"Rar!\x1a\x07\x00"
_VOL = re.compile(r"\.part(\d+)\.rar$", re.I)
_VOL_BARE = re.compile(r"\.part(\d+)\.rar(?=\s|$)", re.I)
_QUOTED = re.compile(r'"([^"]*)"')


class _Bad(Exception):
    pass


def _vint(b: bytes, i: int) -> tuple[int, int]:
    v = shift = 0
    while True:
        if i >= len(b) or shift > 63:
            raise _Bad("vint")
        c = b[i]
        i += 1
        v |= (c & 0x7F) << shift
        if not c & 0x80:
            return v, i
        shift += 7


def _rar5_index(b: bytes) -> int:
    i = len(RAR5_SIG) + 4  # signature, then the header CRC
    _size, i = _vint(b, i)
    typ, i = _vint(b, i)
    if typ != 1:
        raise _Bad("not a main header")
    flags, i = _vint(b, i)
    if flags & 1:
        _, i = _vint(b, i)
    if flags & 2:
        _, i = _vint(b, i)
    aflags, i = _vint(b, i)
    if aflags & 2:
        n, i = _vint(b, i)
        return n + 1
    return 1


def _rar4_index(tail: bytes) -> int:
    tail = tail[-400:]
    for p in range(len(tail) - 7, -1, -1):
        if tail[p + 2] != 0x7B:
            continue
        flags = int.from_bytes(tail[p + 3:p + 5], "little")
        size = int.from_bytes(tail[p + 5:p + 7], "little")
        if not 7 <= size <= 32:
            continue
        if flags & 0x0008:
            q = p + 7 + (4 if flags & 0x0002 else 0)
            if q + 2 > len(tail):
                raise _Bad("short end block")
            return int.from_bytes(tail[q:q + 2], "little") + 1
        return 1
    raise _Bad("no end block")


def _name_span(subject: str):
    """(start, end, digits) of the part number inside the subject's file name, or None."""
    for m in _QUOTED.finditer(subject):
        v = _VOL.search(m.group(1))
        if v:
            return m.start(1) + v.start(1), m.start(1) + v.end(1), v.group(1)
    if '"' not in subject:
        last = None
        for v in _VOL_BARE.finditer(subject):
            last = v
        if last:
            return last.start(1), last.end(1), last.group(1)
    return None


def _first_last(file_el):
    segs = []
    for el in file_el.iter():
        if el.tag.rsplit("}", 1)[-1] == "segment":
            try:
                n = int((el.get("number") or "0"))
            except ValueError:
                continue
            t = (el.text or "").strip()
            if t:
                segs.append((n, t))
    if not segs:
        return None, None
    return min(segs)[1], max(segs)[1]


def _true_index(el, fetch) -> int | None:
    first, last = _first_last(el)
    if not first:
        return None
    try:
        data = fetch(first)
        if not data:
            return None
        if data.startswith(RAR5_SIG):
            return _rar5_index(data)
        if data.startswith(RAR4_SIG):
            tail = data if last == first else fetch(last)
            return _rar4_index(tail) if tail else None
    except Exception:
        return None
    return None


def fix_rar_order(nzb_bytes: bytes, fetch) -> tuple[bytes, dict]:
    """Return (nzb_bytes, info). ``fetch(message_id)`` gives one article's decoded body
    or None. info["changed"] says whether the bytes differ from the input."""
    def same(why):
        return nzb_bytes, {"changed": False, "why": why}

    try:
        root = ET.parse(io.BytesIO(nzb_bytes)).getroot()
    except ET.ParseError:
        return same("unreadable nzb")
    files = [el for el in root if el.tag.rsplit("}", 1)[-1] == "file"]
    vols = []  # (position among root's children, element, span)
    for el in files:
        span = _name_span(el.get("subject") or "")
        if span:
            vols.append((el, span))
    if len(vols) < 2:
        return same("no rar set")
    n = len(vols)
    idx = []
    for el, _ in vols:
        k = _true_index(el, fetch)
        if k is None:
            return same("volume index unknown")
        idx.append(k)
    if sorted(idx) != list(range(1, n + 1)):
        return same("indexes are not 1..N")
    # one label width through the whole set is kept: rewriting it would report a change, and buy a
    # second import of the same articles, for a set whose labels were right
    widths = {len(span[2]) for _, span in vols}
    width = max(len(str(n)), widths.pop()) if len(widths) == 1 else max(2, len(str(n)))
    relabelled = 0
    new_subjects = []
    for (el, (a, b, digits)), k in zip(vols, idx):
        subj = el.get("subject")
        new = subj[:a] + str(k).zfill(width) + subj[b:]
        if new != subj:
            relabelled += 1
        new_subjects.append(new)
    order = sorted(range(n), key=lambda j: idx[j])
    if relabelled == 0 and order == list(range(n)):
        return same("labels already match")
    for (el, _), s in zip(vols, new_subjects):
        el.set("subject", s)
    # Volumes take the slots volumes held; every other child keeps its place.
    kids = list(root)
    slots = [kids.index(el) for el, _ in vols]
    for slot, j in zip(sorted(slots), order):
        kids[slot] = vols[j][0]
    for c in list(root):
        root.remove(c)
    root.extend(kids)
    ns = root.tag[1:].split("}")[0] if root.tag.startswith("{") else ""
    if ns:
        ET.register_namespace("", ns)
    out = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return out, {"changed": True, "relabelled": relabelled, "volumes": n}


def provider_fix(cfg):
    """``fix(raw) -> (raw, info)``: ``fix_rar_order`` reading the volume headers from the provider
    ``cfg`` (a ProviderCfg, or None: the bytes come back unchanged)."""
    def fix(raw):
        if cfg is None:
            return raw, {"changed": False, "why": "no provider"}
        from . import nntp_stat, usenet_read
        # a background link from the shared budget; busy past the provider's timeout is
        # NntpUnavailable, which the restore tolerates
        conn = nntp_stat.take(cfg, deadline=time.monotonic() + cfg.timeout)
        ok = net = False
        fault = []
        try:
            def fetch(mid):
                try:
                    lines = conn.body(mid)
                except nntp_stat.NntpUnavailable as e:
                    fault.append(e)
                    raise
                return None if lines is None else usenet_read.ydecode(lines)[1]

            out = fix_rar_order(raw, fetch)
            if fault:
                # fix_rar_order takes any failed read as "index unknown"; the link that failed is
                # not given back as good, with the rest of an article still on it
                raise fault[0]
            ok = True
            return out
        except nntp_stat.NntpUnavailable as e:
            net = e.kind == "network"
            raise
        finally:
            nntp_stat.give(cfg, conn, ok=ok, priority=False, network=net)
    return fix
