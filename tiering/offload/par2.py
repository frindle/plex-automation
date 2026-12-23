"""What a release's PAR2 index says its files are: length, MD5, MD5 of the first 16 KiB and
the MD5 of every slice. qualify uses it to prove an upload holds L's bytes without reading
the upload back (``qualify.par2_plan``).

``parse`` is strict: every packet's own MD5 must hold, all packets must carry one recovery
set id, and that id must be the MD5 of the Main packet's body. Anything else raises
Par2Error, and the caller reads the whole upload instead. Nothing is guessed.
"""
from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, field

MAGIC = b"PAR2\0PKT"
T_MAIN = b"PAR 2.0\0Main\0\0\0\0"
T_DESC = b"PAR 2.0\0FileDesc"
T_IFSC = b"PAR 2.0\0IFSC\0\0\0\0"
T_RECV = b"PAR 2.0\0RecvSlic"


class Par2Error(Exception):
    """The index cannot be trusted (or is incomplete): the reason, as a short word."""


@dataclass
class FileDesc:
    md5: bytes
    md16k: bytes
    length: int
    name: bytes
    slices: list = field(default_factory=list)  # MD5 of each slice (the last padded with zeros)


def _packets(data: bytes):
    """Every packet of ``data`` as (recovery set id, type, body); each packet's own MD5 must hold."""
    pos = 0
    while pos < len(data):
        if len(data) - pos < 64 or data[pos:pos + 8] != MAGIC:
            raise Par2Error("bad packet")
        n = struct.unpack_from("<Q", data, pos + 8)[0]
        if n < 64 or n % 4 or pos + n > len(data):
            raise Par2Error("bad packet length")
        if hashlib.md5(data[pos + 32:pos + n]).digest() != data[pos + 16:pos + 32]:
            raise Par2Error("packet md5")
        yield data[pos + 32:pos + 48], data[pos + 48:pos + 64], data[pos + 64:pos + n]
        pos += n


def parse(data: bytes) -> tuple[int, list[FileDesc]]:
    """(slice size, the descriptions of the files the Main packet lists, each with its
    slice MD5s)."""
    descs: dict = {}
    ifsc: dict = {}
    mains = set()
    set_ids = set()
    for set_id, typ, body in _packets(data):
        set_ids.add(set_id)
        if typ == T_MAIN:
            mains.add(body)
        elif typ == T_DESC:
            if len(body) < 56:
                raise Par2Error("short file description")
            fid, md5, md16k = body[:16], body[16:32], body[32:48]
            length, name = struct.unpack_from("<Q", body, 48)[0], body[56:].rstrip(b"\0")
            if hashlib.md5(md16k + body[48:56] + name).digest() != fid:
                raise Par2Error("file id")
            d = FileDesc(md5, md16k, length, name)
            if descs.setdefault(fid, d) != d:  # the id does not cover the full MD5
                raise Par2Error("conflicting packets")
        elif typ == T_IFSC:
            if len(body) < 16 or (len(body) - 16) % 20:
                raise Par2Error("short ifsc")
            sums = [body[i:i + 16] for i in range(16, len(body), 20)]
            if ifsc.setdefault(body[:16], sums) != sums:
                raise Par2Error("conflicting packets")
    if len(mains) != 1 or len(set_ids) != 1:
        raise Par2Error("no single main packet")
    main = next(iter(mains))
    if hashlib.md5(main).digest() != next(iter(set_ids)):
        raise Par2Error("recovery set id")
    if len(main) < 12:
        raise Par2Error("short main packet")
    slice_size, nfiles = struct.unpack_from("<QI", main)
    ids = [main[12 + 16 * i:28 + 16 * i] for i in range(nfiles)]
    if slice_size <= 0 or slice_size % 4 or len(main) < 12 + 16 * nfiles:
        raise Par2Error("main packet")
    out = []
    for fid in ids:
        d = descs.get(fid)
        if d is None or fid not in ifsc:
            raise Par2Error("file without description or slice sums")
        if len(ifsc[fid]) != -(-d.length // slice_size):
            raise Par2Error("slice count")
        d.slices = ifsc[fid]
        out.append(d)
    return slice_size, out


def set_id(data: bytes) -> bytes:
    """The recovery set id of a .par2 file (its first packet's)."""
    for sid, _, _ in _packets(data):
        return sid
    raise Par2Error("empty")


def recovery_blocks(data: bytes, want_set: bytes | None = None) -> list[tuple[int, bytes]]:
    """[(exponent, recovery data)] of one .par2 vol file. Strict like ``parse``: every packet's MD5
    must hold, all packets carry one recovery set id, that id is the MD5 of the file's Main packet
    (so the file must hold one), and every block is exactly one slice long. ``want_set``: the id
    the file must carry (the index's: a vol file of another set is refused)."""
    mains, ids, blocks = set(), set(), []
    for set_id, typ, body in _packets(data):
        ids.add(set_id)
        if typ == T_MAIN:
            mains.add(body)
        elif typ == T_RECV:
            if len(body) < 8:
                raise Par2Error("short recovery packet")
            blocks.append((struct.unpack_from("<I", body)[0], body[4:]))
    if len(mains) != 1 or len(ids) != 1:
        raise Par2Error("no single main packet")
    main = next(iter(mains))
    if hashlib.md5(main).digest() != next(iter(ids)) or len(main) < 8:
        raise Par2Error("recovery set id")
    if want_set is not None and next(iter(ids)) != want_set:
        raise Par2Error("other recovery set")
    slice_size = struct.unpack_from("<Q", main)[0]
    if any(len(b) != slice_size for _, b in blocks):
        raise Par2Error("recovery block size")
    return blocks
