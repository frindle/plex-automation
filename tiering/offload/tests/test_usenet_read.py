"""A chunk AltMount keeps serving wrong is checked against the articles themselves.

Seen live: under concurrent range reads AltMount served the same wrong bytes for a chunk
on every quick reread, while the articles (CRC-checked) held L's bytes. That must not be
recorded as a bad copy, and a copy whose articles really differ must still be caught."""
import json
import os
import time
import zlib

import pytest

from fakes_intake import FakeNntp, make_nzb
from tiering.offload import altmount as am
from tiering.offload import qualify as q
from tiering.offload import state as st
from tiering.offload import usenet_read as ur
from test_qualify import IDS, REL, World
from test_runner_contract import Rig

CH = 4096


def yenc(data: bytes, part: int, total: int, begin: int, size: int, line=64) -> list[bytes]:
    """One yEnc part as article body lines. '.' is not escaped, so lines that start
    with one are dot-stuffed on the wire."""
    out, cur = [], bytearray()
    for b in data:
        e = (b + 42) & 0xFF
        if e in (0, 10, 13, 61) or (e in (9, 32) and not cur):
            cur += bytes([61, (e + 64) & 0xFF])
        else:
            cur.append(e)
        if len(cur) >= line:
            out.append(bytes(cur))
            cur = bytearray()
    if cur:
        out.append(bytes(cur))
    return ([f"=ybegin part={part} total={total} line={line} size={size} name=a b.mkv".encode(),
             f"=ypart begin={begin} end={begin + len(data) - 1}".encode()] + out +
            [f"=yend size={len(data)} part={part} pcrc32={zlib.crc32(data):08x}".encode()])


def post(srv: FakeNntp, data: bytes, ids: list[str]) -> int:
    """Put ``data`` on ``srv`` as len(ids) parts. Returns the part size."""
    p = -(-len(data) // len(ids))
    for k, mid in enumerate(ids):
        srv.bodies[mid] = yenc(data[k * p:(k + 1) * p], k + 1, len(ids), k * p + 1, len(data))
    return p


def nzb_of(*files) -> bytes:
    """An NZB with several files: ``files`` are (name, ids, bytes per segment)."""
    body = "".join(
        f'<file subject="{n}"><segments>' +
        "".join(f'<segment bytes="{b}" number="{i + 1}">{m}</segment>' for i, m in enumerate(ids)) +
        "</segments></file>" for n, ids, b in files)
    return (f'<?xml version="1.0"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">{body}'
            "</nzb>").encode()


@pytest.fixture
def srv():
    s = FakeNntp([])
    yield s
    s.close()


# ------------------------------------------------------------------ decoding

def test_ydecode_round_trips_every_byte_value():
    data = bytes(range(256)) * 40 + os.urandom(5000)
    info, got = ur.ydecode(yenc(data, 3, 9, 1001, 99999))
    assert got == data and info == {"size": 99999, "begin": 1001, "end": 1000 + len(data)}


def test_ydecode_wrong_crc_cannot_tell():
    lines = yenc(b"hello world" * 50, 1, 1, 1, 550)
    lines[2] = lines[2][:-1] + bytes([(lines[2][-1] + 1) & 0xFF or 1])
    with pytest.raises(ur.CannotTell):
        ur.ydecode(lines)


def test_ydecode_truncated_part_cannot_tell():
    with pytest.raises(ur.CannotTell):
        ur.ydecode(yenc(b"x" * 500, 1, 1, 1, 500)[:-1])


# ------------------------------------------------------------------ reading ranges

def test_ranges_across_parts_come_back_from_the_provider(srv):
    data = os.urandom(50_000)
    ids = [f"m{i}@t" for i in range(7)]
    p = post(srv, data, ids)
    srv.bodies["par@t"] = yenc(b"p" * 300, 1, 1, 1, 300)
    nzb = nzb_of(("x.par2", ["par@t"], 400), ("x.mkv", ids, 9000))
    u = ur.UsenetFile(nzb, srv.cfg(), len(data))
    try:
        for off, n in ((0, 10), (p - 5, 10), (3 * p, p), (len(data) - 7, 7), (0, len(data))):
            assert u.read(off, n) == data[off:off + n], (off, n)
    finally:
        u.close()
    assert 1 <= srv.connections <= ur.FILE_CONNS  # kept open and reused, never more than the file's share


def test_a_read_after_close_opens_no_new_link(srv):
    data = os.urandom(50_000)
    ids = [f"m{i}@t" for i in range(7)]
    post(srv, data, ids)
    srv.bodies["par@t"] = yenc(b"p" * 300, 1, 1, 1, 300)
    u = ur.UsenetFile(nzb_of(("x.par2", ["par@t"], 400), ("x.mkv", ids, 9000)), srv.cfg(), len(data))
    assert u.read(0, 10) == data[:10]
    u.close()  # a straight read still out when the promote ends gets no answer, and leaves no link open
    with pytest.raises(ur.CannotTell):
        u.read(0, 10)
    assert srv.connections == 1


def test_the_right_file_is_found_by_its_yenc_size(srv):
    data, other = os.urandom(20_000), os.urandom(30_000)
    a, b = [f"a{i}@t" for i in range(4)], [f"b{i}@t" for i in range(4)]
    post(srv, data, a)
    post(srv, other, b)
    nzb = nzb_of(("other.mkv", b, 9000), ("x.mkv", a, 5000))  # the bigger one is probed first
    u = ur.UsenetFile(nzb, srv.cfg(), len(data))
    try:
        assert u.read(1000, 9000) == data[1000:10_000]
    finally:
        u.close()


def test_a_packed_upload_cannot_tell_and_is_not_asked_again(srv):
    ids = [f"r{i}@t" for i in range(3)]
    post(srv, os.urandom(9000), ids)  # a volume, not the file itself
    u = ur.UsenetFile(nzb_of(("x.r00", ids, 3000)), srv.cfg(), 50_000)
    with pytest.raises(ur.CannotTell):
        u.read(0, 10)
    served = srv.bodies_served
    with pytest.raises(ur.CannotTell):
        u.read(100, 10)
    assert srv.bodies_served == served
    u.close()


def test_a_missing_article_cannot_tell(srv):
    data = os.urandom(10_000)
    ids = [f"m{i}@t" for i in range(4)]
    post(srv, data, ids)
    del srv.bodies[ids[2]]
    u = ur.UsenetFile(nzb_of(("x.mkv", ids, 3000)), srv.cfg(), len(data))
    try:
        assert u.read(0, 100) == data[:100]
        with pytest.raises(ur.ArticleMissing):
            u.read(5000, 100)  # in the third part
    finally:
        u.close()


def test_a_missing_first_part_is_no_verdict_on_the_range(srv):
    data = os.urandom(10_000)
    ids = [f"m{i}@t" for i in range(4)]
    post(srv, data, ids)
    del srv.bodies[ids[0]]  # the file cannot be found, so nothing is known of the range asked
    u = ur.UsenetFile(nzb_of(("x.mkv", ids, 3000)), srv.cfg(), len(data))
    try:
        with pytest.raises(ur.CannotTell) as e:
            u.read(5000, 100)
        assert not isinstance(e.value, ur.ArticleMissing)
    finally:
        u.close()


# ------------------------------------------------------------------ RAR5 volume sets

def _vint(n: int) -> bytes:
    out = bytearray()
    while True:
        out.append(n & 0x7F | (0x80 if n > 0x7F else 0))
        n >>= 7
        if not n:
            return bytes(out)


def _block(typ, flags, fields=b"", extra=b"", dsize=None) -> bytes:
    body = _vint(typ) + _vint(flags | (1 if extra else 0) | (2 if dsize is not None else 0))
    body += (_vint(len(extra)) if extra else b"") + (_vint(dsize) if dsize is not None else b"")
    body += fields + extra
    head = _vint(len(body)) + body
    return zlib.crc32(head).to_bytes(4, "little") + head


def rar_volume(j, v, usize, piece, method=0, extra=b"", name=b"movie.mkv", dsize=None) -> bytes:
    """Volume j of v, byte for byte as RAR5 writes a stored file split over volumes."""
    main = _block(1, 0, _vint(1 | (2 if j > 1 else 0)) + (_vint(j - 1) if j > 1 else b""))
    ff = (_vint(0) + _vint(usize) + _vint(0) + _vint(method << 7) + _vint(0) +
          _vint(len(name)) + name)
    fh = _block(2, (8 if j > 1 else 0) | (16 if j < v else 0), ff, extra,
                len(piece) if dsize is None else dsize)
    return (ur.RAR5_SIG + main + fh + piece +
            _block(5, 0, _vint(1 if j < v else 0)))


def _r4block(typ, flags, body=b"") -> bytes:
    head = bytes([typ]) + flags.to_bytes(2, "little") + (7 + len(body)).to_bytes(2, "little") + body
    return (zlib.crc32(head) & 0xFFFF).to_bytes(2, "little") + head


def rar4_volume(j, v, usize, piece, method=0x30, name=b"movie.mkv", flags=0) -> bytes:
    """Volume j of v as RAR 3/4 writes a stored file split over volumes."""
    main = _r4block(0x73, 0x0001 | (0x0100 if j == 1 else 0), b"\0" * 6)
    ff = (len(piece).to_bytes(4, "little") + usize.to_bytes(4, "little") + b"\x02" + b"\0" * 8 +
          b"\x1d" + bytes([method]) + len(name).to_bytes(2, "little") + b"\0" * 4 + name)
    fh = _r4block(0x74, 0x8000 | (1 if j > 1 else 0) | (2 if j < v else 0) | flags, ff)
    return ur.RAR4_SIG + main + fh + piece + _r4block(0x7B, 0x4000)


def old_names(j, v) -> str:
    """The old volume naming: x.rar, x.r00, x.r01..."""
    return "x.rar" if j == 1 else f"x.r{j - 2:02d}"


def rar_set(srv, data, pieces, parts=4, subjects=None, volume=rar_volume, **kw) -> bytes:
    """Post ``data`` as RAR volumes holding ``pieces`` sizes; returns the NZB."""
    assert sum(pieces) == len(data)
    files, at = [], 0
    for j, n in enumerate(pieces, 1):
        ids = [f"v{j}p{i}@t" for i in range(parts)]
        vol = volume(j, len(pieces), len(data), data[at:at + n], **kw)
        post(srv, vol, ids)
        subj = (subjects[j - 1] if subjects else
                f"[{j}/9] - &quot;x.part{j:02d}.rar&quot; yEnc (1/{parts})")
        files.append((subj, ids, 1000))
        at += n
    return nzb_of(*files)


def _rar_reader(srv, data, pieces, **kw):
    return ur.UsenetFile(rar_set(srv, data, pieces, **kw), srv.cfg(), len(data))


def image_first(j, v, usize, piece, image=b"i" * 90, **kw) -> bytes:
    """``rar_volume`` whose first volume holds a small whole file before the movie."""
    vol = rar_volume(j, v, usize, piece, **kw)
    if j > 1:
        return vol
    ff = (_vint(0) + _vint(len(image)) + _vint(0) * 3 + _vint(5) + b"a.jpg")
    at = len(ur.RAR5_SIG) + len(_block(1, 0, _vint(1)))
    return vol[:at] + _block(2, 0, ff, b"", len(image)) + image + vol[at:]


RAR_DATA = os.urandom(4500)
RAR_PIECES = [999, 1000, 1000, 1000, 501]


def test_a_stored_rar5_set_reads_across_volumes(srv):
    u = _rar_reader(srv, RAR_DATA, RAR_PIECES)
    try:
        for off, n in ((0, 10), (990, 20), (1500, 100), (3999, 100), (4400, 100),
                       (900, 1300), (500, 3500), (0, 4500)):
            assert u.read(off, n) == RAR_DATA[off:off + n], (off, n)
    finally:
        u.close()


def test_a_stored_rar4_set_reads_across_volumes_in_either_naming(srv):
    for names in (None, [f"&quot;{old_names(j, 5)}&quot;" for j in range(1, 6)]):
        srv.bodies.clear()
        u = _rar_reader(srv, RAR_DATA, RAR_PIECES, volume=rar4_volume, subjects=names)
        try:
            for off, n in ((0, 10), (990, 20), (1500, 100), (3999, 100), (4400, 100), (0, 4500)):
                assert u.read(off, n) == RAR_DATA[off:off + n], (names, off, n)
        finally:
            u.close()


@pytest.mark.parametrize("volume,small", [(rar_volume, 299), (rar4_volume, 300)])
def test_a_set_of_more_than_128_volumes_reads_and_rebuilds(srv, monkeypatch, volume, small):
    """RAR5 volumes are one size: from number 128 on the header is a byte longer, the piece a byte shorter."""
    monkeypatch.setattr(ur, "FIRST_KEEP", 5)
    pieces = [301] + [300] * 127 + [small] * 20 + [177]
    data = os.urandom(sum(pieces))
    raw = rar_set(srv, data, pieces, parts=1, volume=volume)
    u = ur.UsenetFile(raw, srv.cfg(conns=8), len(data))
    try:
        edge = 301 + 127 * 300
        for off, n in ((0, 10), (edge - 400, 800), (edge + 5 * small - 3, 6), (len(data) - 80, 80)):
            assert u.read(off, n) == data[off:off + n], (off, n)
        assert len(u.first) <= 5
        vols = u.rar_volumes()
        assert [(at, ln) for at, ln, _, _ in vols] == [(sum(pieces[:j]), n) for j, n in enumerate(pieces)]
        for j, (at, ln, head, tail) in enumerate(vols, 1):
            assert head + data[at:at + ln] + tail == volume(j, len(pieces), len(data), data[at:at + ln])
    finally:
        u.close()


def test_a_single_volume_set_named_x_rar_reads(srv):
    for volume in (rar_volume, rar4_volume):
        srv.bodies.clear()
        u = _rar_reader(srv, RAR_DATA, [4500], volume=volume, subjects=["&quot;x.rar&quot;"])
        try:
            assert u.read(1900, 400) == RAR_DATA[1900:2300]
        finally:
            u.close()


def _swapped(order):
    """Subjects naming volume j (1-based) as part ``order[j-1]``."""
    return [f"[{j}/9] - &quot;x.part{n:02d}.rar&quot; yEnc (1/4)" for j, n in enumerate(order, 1)]


SWAPS = {
    "middle pair": [1, 3, 2, 4, 5],
    "first two": [2, 1, 3, 4, 5],
    "last two": [1, 2, 3, 5, 4],
    "rotated run": [1, 3, 4, 5, 2],
}


@pytest.mark.parametrize("order", SWAPS.values(), ids=SWAPS.keys())
def test_volumes_named_out_of_order_read_and_prove_in_header_order(srv, order):
    u = _rar_reader(srv, RAR_DATA, RAR_PIECES, subjects=_swapped(order))
    try:
        for off, n in ((0, 10), (990, 20), (1500, 100), (3999, 100), (4400, 100), (900, 1300), (0, 4500)):
            assert u.read(off, n) == RAR_DATA[off:off + n], (off, n)
    finally:
        u.close()
    u = _rar_reader(srv, RAR_DATA, RAR_PIECES, subjects=_swapped(order))  # the proof path, fresh
    try:
        spans = u.rar_volumes()
        assert [(s, ln) for s, ln, *_ in spans] == [(0, 999), (999, 1000), (1999, 1000), (2999, 1000), (3999, 501)]
        assert all(h and t is not None for _, _, h, t in spans)
    finally:
        u.close()


def _fail_once(u, mid):
    """u's fetch of ``mid`` raises NoConnection the first time only."""
    real, hit = u._part, []

    def part(m):
        if m == mid and not hit:
            hit.append(m)
            raise ur.NoConnection("busy")
        return real(m)
    u._part = part


def test_a_busy_fetch_during_a_mid_stream_reorder_is_tried_again(srv):
    u = _rar_reader(srv, RAR_DATA, RAR_PIECES, subjects=_swapped([1, 2, 4, 3, 5]))
    try:
        assert u.read(0, 10) == RAR_DATA[:10]
        _fail_once(u, "v5p0@t")
        with pytest.raises(ur.NoConnection):
            u.read(1999, 100)
        assert u.read(1999, 100) == RAR_DATA[1999:2099]
        assert isinstance(u.read(1999, 100), ur.Checked)
    finally:
        u.close()


def test_a_missing_article_after_a_mid_stream_reorder_is_still_missing(srv):
    u = _rar_reader(srv, RAR_DATA, RAR_PIECES, subjects=_swapped([1, 2, 4, 3, 5]))
    del srv.bodies["v3p2@t"]
    try:
        assert u.read(0, 10) == RAR_DATA[:10]
        with pytest.raises(ur.ArticleMissing):
            u.read(1999, 1000)
        b = u.read(1999, 1000, lenient=True)
        assert b[:10] == RAR_DATA[1999:2009] and not isinstance(b, ur.Checked)  # only a strict read vouches for its bytes
        assert u.read(0, 10) == RAR_DATA[:10]
    finally:
        u.close()


def test_a_busy_fetch_while_finding_a_swapped_set_is_found_again(srv):
    u = _rar_reader(srv, RAR_DATA, RAR_PIECES, subjects=_swapped([2, 1, 3, 4, 5]))
    _fail_once(u, "v4p0@t")
    try:
        with pytest.raises(ur.NoConnection):
            u.read(0, 10)
        assert u.read(0, 10) == RAR_DATA[:10]
        assert len(u.rar_volumes()) == 5
    finally:
        u.close()


def test_a_correctly_named_rar5_set_fetches_no_extra_first_parts(srv):
    u = _rar_reader(srv, RAR_DATA, RAR_PIECES)
    try:
        assert u.read(0, 4500) == RAR_DATA
        assert srv.bodies_served == 20  # the 5 volumes' 4 parts each, as before the reorder existed
    finally:
        u.close()


def test_two_volumes_holding_one_header_number_cannot_tell(srv):
    u = _rar_reader(srv, RAR_DATA, RAR_PIECES, subjects=_swapped([1, 3, 2, 4, 5]))
    # volume 4's data is posted again as volume 3: two files carry the number 3
    dup = rar_volume(4, 5, len(RAR_DATA), RAR_DATA[2999:3999])
    post(srv, dup, ["v3p0@t", "v3p1@t", "v3p2@t", "v3p3@t"])
    try:
        with pytest.raises(ur.CannotTell, match="0..V-1"):
            u.read(0, 10)
    finally:
        u.close()


@pytest.mark.parametrize("kw", [dict(method=0x33), dict(flags=0x0004), dict(flags=0x00E0), dict(name=b"")])
def test_a_compressed_or_encrypted_rar4_set_cannot_tell(srv, kw):
    u = _rar_reader(srv, RAR_DATA, RAR_PIECES, volume=rar4_volume, **kw)
    try:
        with pytest.raises(ur.CannotTell):
            u.read(0, 10)
    finally:
        u.close()


def test_a_rar4_header_with_a_wrong_crc_cannot_tell(srv):
    bad = bytearray(rar4_volume(1, 1, 100, b"x" * 100))
    bad[len(ur.RAR4_SIG) + 13 + 2] ^= 1  # inside the file header
    with pytest.raises(ur.CannotTell):
        ur.rar_head(bytes(bad))


def test_old_volume_names_that_skip_one_cannot_tell(srv):
    names = [f"&quot;{old_names(j, 5)}&quot;" for j in (1, 2, 3, 5, 6)]
    u = _rar_reader(srv, RAR_DATA, RAR_PIECES, volume=rar4_volume, subjects=names)
    with pytest.raises(ur.CannotTell):
        u.read(0, 10)
    u.close()


def test_a_single_volume_and_a_two_volume_set(srv):
    for pieces in ([4500], [2000, 2500]):
        srv.bodies.clear()
        u = _rar_reader(srv, RAR_DATA, pieces)
        try:
            assert u.read(1900, 400) == RAR_DATA[1900:2300]
            assert u.read(0, 4500) == RAR_DATA
        finally:
            u.close()


def test_a_volume_that_differs_from_the_prediction_gives_no_bytes(srv):
    u = _rar_reader(srv, RAR_DATA, [999, 1000, 900, 1000, 601])
    try:
        assert u.read(1500, 10) == RAR_DATA[1500:1510]  # volume 2 is as predicted
        with pytest.raises(ur.CannotTell):
            u.read(2100, 10)
        with pytest.raises(ur.CannotTell):
            u.read(1900, 400)
    finally:
        u.close()


@pytest.mark.parametrize("kw", [
    dict(method=3), dict(extra=_vint(5) + _vint(1) + b"\0" * 4), dict(name=b"")])
def test_a_compressed_or_encrypted_set_cannot_tell(srv, kw):
    u = _rar_reader(srv, RAR_DATA, RAR_PIECES, **kw)
    try:
        with pytest.raises(ur.CannotTell):
            u.read(0, 10)
        served = srv.bodies_served
        with pytest.raises(ur.CannotTell):
            u.read(0, 10)
        assert srv.bodies_served == served  # failure while mapping is remembered
    finally:
        u.close()


def test_a_rar_set_of_another_size_cannot_tell(srv):
    u = ur.UsenetFile(rar_set(srv, RAR_DATA, RAR_PIECES), srv.cfg(), len(RAR_DATA) + 1)
    with pytest.raises(ur.CannotTell):
        u.read(0, 10)
    u.close()


def test_obfuscated_volume_names_cannot_tell(srv):
    subj = [f"&quot;{i:08x}&quot; yEnc" for i in range(5)]
    u = _rar_reader(srv, RAR_DATA, RAR_PIECES, subjects=subj)
    with pytest.raises(ur.CannotTell):
        u.read(0, 10)
    u.close()


def test_volumes_that_are_not_one_to_v_cannot_tell(srv):
    nzb = rar_set(srv, RAR_DATA, RAR_PIECES).replace(b"part03", b"part07")
    u = ur.UsenetFile(nzb, srv.cfg(), len(RAR_DATA))
    with pytest.raises(ur.CannotTell):
        u.read(0, 10)
    u.close()


def test_a_plain_post_asked_for_rar_volumes_is_a_final_no_and_still_reads(srv):
    """PAR2 repair asks for the volumes when no description has the file's length: that there are
    none is a fact of the NZB (not tried again), and the promote's reads of the post go on."""
    data = os.urandom(10_000)
    ids = [f"m{i}@t" for i in range(4)]
    post(srv, data, ids)
    u = ur.UsenetFile(nzb_of(("x.mkv", ids, 3000)), srv.cfg(), len(data))
    try:
        assert u.read(0, 100) == data[:100]
        with pytest.raises(ur.Permanent):
            u.rar_volumes()
        assert u.read(2000, 6000) == data[2000:8000]
    finally:
        u.close()


def test_a_second_rar_beside_the_set_is_left_out(srv):
    """A subtitles RAR in the same NZB is a second volume 1: it stopped every read of the set."""
    extra = (b'<file subject="&quot;x.subs.rar&quot; yEnc (1/1)"><segments>'
             b'<segment bytes="10" number="1">s1@t</segment></segments></file></nzb>')
    nzb = rar_set(srv, RAR_DATA, RAR_PIECES).replace(b"</nzb>", extra)
    u = ur.UsenetFile(nzb, srv.cfg(), len(RAR_DATA))
    try:
        assert u.read(990, 20) == RAR_DATA[990:1010]
    finally:
        u.close()


def test_a_missing_article_of_a_rar_range_is_missing(srv):
    u = _rar_reader(srv, RAR_DATA, RAR_PIECES)
    try:
        assert u.read(0, 10) == RAR_DATA[:10]
        del srv.bodies["v3p2@t"]
        with pytest.raises(ur.ArticleMissing):
            u.read(1999 + 400, 100)  # in volume 3, third part
        assert u.read(0, 10) == RAR_DATA[:10]  # a range failure is not remembered
    finally:
        u.close()


def test_a_lost_first_article_of_a_rar_volume_costs_a_lenient_read_only_that_article(srv):
    u = _rar_reader(srv, RAR_DATA, RAR_PIECES)
    del srv.bodies["v3p0@t"]  # volume 3 holds 1999..2999; its header is in this article
    try:
        assert u.read(2600, 100, lenient=True) == RAR_DATA[2600:2700]
        lost = u.first["v3p1@t"][0]["begin"] - 1 - u.h2  # the article less the volume's header
        assert 0 < lost < 600
        assert u.read(1900, 1200, lenient=True) == RAR_DATA[1900:1999] + bytes(lost) + RAR_DATA[1999 + lost:3100]
        with pytest.raises(ur.ArticleMissing):
            u.read(2600, 100)  # a strict read takes no volume whose own header it has not seen
    finally:
        u.close()


def _articles(monkeypatch, tmp_path, srvs, nzb, size):
    from tiering.offload import nntp_stat
    from tiering.offload import runner as R
    cfgs = {"primary": srvs[0].cfg(), "secondary": srvs[1].cfg() if len(srvs) > 1 else None}
    monkeypatch.setattr(nntp_stat.ProviderCfg, "from_env", classmethod(lambda cls, n, env=None: cfgs[n]))
    f = tmp_path / "x.nzb"
    f.write_bytes(nzb)
    return R._Articles(None, {"/r": str(f)}, size, lambda p: open(p, "rb").read())


def test_articles_come_from_whichever_provider_has_them(srv, monkeypatch, tmp_path):
    data = os.urandom(10_000)
    ids = [f"m{i}@t" for i in range(4)]
    post(srv, data, ids)
    two = FakeNntp([])
    try:
        post(two, data, ids)
        del srv.bodies[ids[2]]
        a = _articles(monkeypatch, tmp_path, [srv, two], nzb_of(("x.mkv", ids, 3000)), len(data))
        assert a.read_articles("/r", 5000, 100) == data[5000:5100]
        del two.bodies[ids[2]]
        a2 = _articles(monkeypatch, tmp_path, [srv, two], nzb_of(("x.mkv", ids, 3000)), len(data))
        assert a2.read_articles("/r", 5000, 100) == bytes(100)  # on no provider: zeros, as AltMount
        assert a2.read_articles("/other", 0, 10) is None  # no NZB for that copy
        a.close()
        a2.close()
    finally:
        two.close()


def test_only_the_gone_article_of_a_range_reads_as_zeros(srv, monkeypatch, tmp_path):
    data = os.urandom(10_000)
    ids = [f"m{i}@t" for i in range(4)]
    post(srv, data, ids)
    del srv.bodies[ids[1]]  # bytes 2500..4999
    a = _articles(monkeypatch, tmp_path, [srv], nzb_of(("x.mkv", ids, 3000)), len(data))
    try:
        assert a.read_articles("/r", 2000, 6000) == data[2000:2500] + bytes(2500) + data[5000:8000]
    finally:
        a.close()


def test_a_damaged_article_is_permanent_not_a_transient_error(srv):
    data = os.urandom(6_000)
    ids = ["m0@t", "m1@t"]
    post(srv, data, ids)
    bad = yenc(b"x" * 3000, 1, 2, 1, len(data))
    srv.bodies[ids[0]] = bad[:-1] + [yenc(data[:3000], 1, 2, 1, len(data))[-1]]
    u = ur.UsenetFile(nzb_of(("x.mkv", ids, 3000)), srv.cfg(), len(data))
    try:
        with pytest.raises(ur.Permanent):
            u.fetch_parts([ids[0]])
    finally:
        u.close()


def _damage(srv, mid, data, k, p=2500, n=4):
    """Part k+1 on ``srv`` keeps its place and CRC line and loses its bytes: only the CRC tells."""
    bad = yenc(b"x" * p, k + 1, n, k * p + 1, len(data))
    bad[-1] = yenc(data[k * p:(k + 1) * p], k + 1, n, k * p + 1, len(data))[-1]
    srv.bodies[mid] = bad


def test_a_lenient_read_zeros_an_article_damaged_on_one_provider_and_gone_on_the_other(srv):
    """PAR2 repair reads the range leniently and rebuilds what is wrong: a damaged article is one
    lost article to it, not a reason to refuse the upload for good."""
    data = os.urandom(10_000)
    ids = [f"m{i}@t" for i in range(4)]
    post(srv, data, ids)
    two = FakeNntp([])
    post(two, data, ids)
    _damage(srv, ids[1], data, 1)
    del two.bodies[ids[1]]
    u = ur.UsenetFile(nzb_of(("x.mkv", ids, 3000)), srv.cfg(), len(data), alts=(two.cfg(),))
    try:
        with pytest.raises(ur.Permanent):
            u.read(2000, 6000)  # the strict read still says so
        assert u.read(2000, 6000, lenient=True) == data[2000:2500] + bytes(2500) + data[5000:8000]
    finally:
        u.close()
        two.close()


def test_a_damaged_article_is_no_verdict_while_the_other_provider_cannot_be_asked(srv):
    """Damaged on the first provider, the second in its hold: it may hold the article whole, so
    the answer is cannot tell (tried again later), never the final one."""
    data = os.urandom(10_000)
    ids = [f"m{i}@t" for i in range(4)]
    post(srv, data, ids)
    two = FakeNntp([])
    post(two, data, ids)
    _damage(srv, ids[1], data, 1)
    u = ur.UsenetFile(nzb_of(("x.mkv", ids, 3000)), srv.cfg(), len(data), alts=(two.cfg(),))
    try:
        assert u.read(0, 100) == data[:100]
        u.down[1] = (time.monotonic() + 60, ur.NntpUnavailable("network", "down"))
        for lenient in (False, True):
            with pytest.raises(ur.CannotTell) as e:
                u.read(2000, 6000, lenient=lenient)
            assert not isinstance(e.value, (ur.Permanent, ur.ArticleMissing)) and not u.failed
        u.down[1] = (0.0, None)
        assert u.read(2000, 6000) == data[2000:8000]  # the second provider had it whole all along
    finally:
        u.close()
        two.close()


def test_each_article_of_a_chunk_comes_from_a_provider_that_holds_it_whole(srv, monkeypatch, tmp_path):
    """The first provider lacks one article of the chunk and holds another damaged (asked first, so its bad CRC
    is met), the second lacks a third: neither can read the chunk alone, and the bytes are still the file's."""
    data = os.urandom(10_000)
    ids = [f"m{i}@t" for i in range(4)]
    post(srv, data, ids)
    two = FakeNntp([])
    try:
        post(two, data, ids)
        del srv.bodies[ids[1]]
        bad = yenc(b"x" * 2500, 3, 4, 5001, len(data))  # right place, wrong bytes, the good bytes' CRC: only the CRC tells
        bad[-1] = yenc(data[5000:7500], 3, 4, 5001, len(data))[-1]
        srv.bodies[ids[2]] = bad
        del two.bodies[ids[0]]
        a = _articles(monkeypatch, tmp_path, [srv, two], nzb_of(("x.mkv", ids, 3000)), len(data))
        assert a.read_articles("/r", 2400, 4000) == data[2400:6400]
        a.close()
    finally:
        two.close()


@pytest.mark.parametrize("crc", [True, False])
def test_a_wrong_crc_is_a_lost_article_and_a_part_without_one_cannot_tell(srv, monkeypatch, tmp_path, crc):
    data = os.urandom(10_000)
    ids = [f"m{i}@t" for i in range(4)]
    post(srv, data, ids)
    if crc:
        _damage(srv, ids[1], data, 1)
    else:
        srv.bodies[ids[1]][-1] = srv.bodies[ids[1]][-1].split(b" pcrc32=")[0]
    a = _articles(monkeypatch, tmp_path, [srv], nzb_of(("x.mkv", ids, 3000)), len(data))
    try:
        assert a.read_articles("/r", 2000, 6000) == (data[2000:2500] + bytes(2500) + data[5000:8000] if crc else None)
    finally:
        a.close()


def test_articles_of_a_packed_upload_cannot_tell(srv, monkeypatch, tmp_path):
    ids = [f"r{i}@t" for i in range(3)]
    post(srv, os.urandom(9000), ids)
    a = _articles(monkeypatch, tmp_path, [srv], nzb_of(("x.r00", ids, 3000)), 50_000)
    assert a.read_articles("/r", 0, 10) is None
    a.close()


def test_a_provider_that_refuses_cannot_tell(srv):
    srv.refuse_auth = True
    u = ur.UsenetFile(make_nzb(["a@t"]), srv.cfg(), 100)
    with pytest.raises(ur.CannotTell):
        u.read(0, 10)
    u.close()


# ------------------------------------------------------------------ compare_remote

class Reader:
    """A remote copy; ``wrong[off]`` is how many reads of that chunk come back zeros."""

    def __init__(self, data, wrong=None):
        self.data, self.wrong, self.calls = data, dict(wrong or {}), []

    def size(self, path):
        return len(self.data)

    def read_range(self, path, off, n):
        self.calls.append(off)
        if self.wrong.get(off, 0) > 0:
            self.wrong[off] -= 1
            return b"\0" * n
        return self.data[off:off + n]


@pytest.fixture
def lib(tmp_path):
    data = os.urandom(10 * CH + 123)
    p = tmp_path / "L.mkv"
    p.write_bytes(data)
    return str(p), data


def cmp(reader, path, usenet, **kw):
    kw.setdefault("workers", 1)
    kw.setdefault("fault_pauses", (30.0, 120.0))  # the default is longer
    naps = []
    r = q.compare_remote(reader, "/r.mkv", path, chunk=CH, sleep=naps.append, usenet=usenet, **kw)
    return r, naps


def test_sticky_wrong_bytes_the_upload_has_right_are_waited_out(lib):
    path, data = lib
    r, naps = cmp(Reader(data, {2 * CH: 4}), path, lambda o, n: data[o:o + n])
    assert r["result"] == "ok" and r["chunks"] == 11
    assert r["read_faults"] == 1 and r["fixed"] == 1
    assert naps[-150:] == [1.0] * 150 and naps.count(1.0) == 150  # right on the read after the long waits


def test_wrong_bytes_that_never_clear_are_a_read_fault_not_a_mismatch(lib):
    path, data = lib
    r, _ = cmp(Reader(data, {3 * CH: 99}), path, lambda o, n: data[o:o + n])
    assert r["result"] == "read_fault" and r["first_bad"] == 3 * CH and r["usenet"] == "same"
    assert r["chunks"] == 3


def test_an_upload_that_differs_is_a_mismatch_even_when_reads_were_unstable(lib):
    path, data = lib

    class Junk(Reader):
        def read_range(self, path, off, n):
            return os.urandom(n) if off == CH else self.data[off:off + n]
    r, naps = cmp(Junk(data), path, lambda o, n: b"\1" * n)
    assert r["result"] == "mismatch" and r["usenet"] == "differ" and r["first_bad"] == CH
    assert 1.0 not in naps  # no long waits for a copy that is not L


def test_cannot_tell_keeps_the_old_verdict(lib):
    path, data = lib

    def no(o, n):
        raise ur.CannotTell("packed")
    r, naps = cmp(Reader(data, {CH: 99}), path, no)
    assert r["result"] == "mismatch" and r["usenet"] is None and 1.0 not in naps
    assert r["usenet_why"] == "packed"


def test_a_broken_arbiter_is_never_a_verdict(lib):
    path, data = lib
    r, _ = cmp(Reader(data, {CH: 99}), path, lambda o, n: 1 / 0)
    assert r["result"] == "mismatch" and r["usenet"] is None and r["usenet_why"] == "error"


def test_only_a_few_chunks_are_waited_out(lib, monkeypatch):
    path, data = lib
    monkeypatch.setattr(q, "HASH_FAULT_MAX", 1)
    r, naps = cmp(Reader(data, {CH: 3, 4 * CH: 3}), path, lambda o, n: data[o:o + n])
    assert r["result"] == "read_fault" and r["first_bad"] == 4 * CH and r["read_faults"] == 1
    assert naps.count(1.0) == 30


def test_a_stop_ends_the_long_wait(lib):
    """The pauses were slept whole: a shutdown waited up to 17 minutes on a chunk being waited out."""
    path, data = lib
    naps = []
    with pytest.raises(q.Stopping):
        q.compare_remote(Reader(data, {CH: 99}), "/r.mkv", path, chunk=CH, workers=1, sleep=naps.append,
                         usenet=lambda o, n: data[o:o + n], fault_pauses=(30.0, 120.0),
                         halt=lambda: naps.count(1.0) >= 3)
    assert naps.count(1.0) == 3


def test_good_reads_never_ask_the_upload(lib):
    path, data = lib
    asked = []
    r, _ = cmp(Reader(data), path, lambda o, n: asked.append(o))
    assert r["result"] == "ok" and not asked


# ------------------------------------------------------------------ qualify and runner

@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(q, "HASH_CHUNK", 8192)
    monkeypatch.setattr(q, "HASH_REREAD_PAUSE", 0.0)
    monkeypatch.setattr(q, "HASH_FAULT_PAUSES", (0.0, 0.0, 0.0))
    w = World(tmp_path)
    yield w
    w.close()


def _zeros_at(monkeypatch, off, times):
    real = am.WebDavReader.read_range
    left = [times]

    def read_range(self, path, o, n):
        b = real(self, path, o, n)
        if o == off and left[0] > 0:
            left[0] -= 1
            return b"\0" * len(b)
        return b
    monkeypatch.setattr(am.WebDavReader, "read_range", read_range)


def test_qualify_read_fault_is_not_tonight_and_not_a_mismatch(world, monkeypatch):
    post(world.prim, world.content, IDS)
    _zeros_at(monkeypatch, 16384, 99)
    r = world.run()
    assert r.reasons == ["hash_unsure"]
    h = r.steps["hash"]
    assert h["kind"] == "read_fault" and h["first_bad"] == 16384 and h["usenet"] == "same"


def test_qualify_passes_when_the_fault_clears(world, monkeypatch):
    post(world.prim, world.content, IDS)
    _zeros_at(monkeypatch, 16384, 5)  # three quick reads and two late ones
    r = world.run()
    assert r.ok, r.steps
    assert r.steps["hash"]["read_faults"] == 1


def test_qualify_upload_that_is_not_l_is_a_mismatch(world, monkeypatch):
    bad = bytearray(world.content)
    bad[20_000:20_010] = b"\0" * 10
    post(world.prim, bytes(bad), IDS)
    world.dav.files[f"/movies/{REL}/{REL}.mkv"] = bytes(bad)
    r = world.run()
    assert r.reasons == ["hash_mismatch"]
    assert r.steps["hash"]["usenet"] == "differ" and r.steps["hash"]["first_bad"] == 16384


def test_runner_alerts_on_a_read_fault(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    try:
        row = {"id": "d" * 16, "state": "whole", "lib_path": str(tmp_path / "f.mkv"),
               "release_name": "X", "size": 5, "sha256": "x"}
        open(row["lib_path"], "w").close()
        st.upsert(rig.db, row)

        class Q:
            ok, reasons, fields = False, ["hash_unsure"], {}
            steps = {"hash": {"ok": False, "kind": "read_fault", "first_bad": 16384}}
        rig.deps.qualify = lambda r: Q
        rig.runner.disk[row["id"]] = row["lib_path"]
        rig.runner.durations[row["id"]] = 2 * 3600 * 1000
        rig.runner._demote_one(rig.db, row["id"], rig.clock())
        alerts = [json.loads(x) for x in open(rig.cfg.alerts)]
        assert [a["kind"] for a in alerts] == ["remote_read_fault"]
        assert alerts[0]["first_bad"] == 16384 and alerts[0]["id"] == row["id"]
        assert not [e for e in st.events(rig.db, row["id"]) if e["kind"] == "qualify_failed"]
    finally:
        rig.close()


# ------------------------------------------------------------------ one provider down
def _two(srv, down_a, down_b=False, n=4):
    """A reader over two providers; ``dials`` counts connection attempts per provider."""
    data = os.urandom(3000 * n)
    ids = [f"m{i}@t" for i in range(n)]
    post(srv, data, ids)
    two = FakeNntp([])
    post(two, data, ids)
    dials = {"a": 0, "b": 0}
    cfg_a, cfg_b = srv.cfg(), two.cfg()

    def factory(cfg):
        c = ur._Conn(cfg)
        name, dead = ("a", down_a) if cfg is cfg_a else ("b", down_b)
        real = c.open

        def op():
            dials[name] += 1
            if dead:
                raise ur.NntpUnavailable("network", "down")
            real()
        c.open = op
        return c
    u = ur.UsenetFile(nzb_of(("x.mkv", ids, 3000)), cfg_a, len(data), conn_factory=factory, alts=(cfg_b,))
    return u, two, data, ids, dials


def test_a_down_provider_is_dialed_once_not_per_article(srv):
    u, two, data, _ids, dials = _two(srv, True)
    try:
        for k in range(4):
            assert u.read(k * 3000, 100) == data[k * 3000:k * 3000 + 100]
        assert dials["a"] == 1
    finally:
        u.close()
        two.close()


def test_one_provider_down_and_an_article_missing_on_the_other_does_not_fail_the_reader(srv):
    u, two, data, ids, _dials = _two(srv, True)
    try:
        del two.bodies[ids[2]]
        with pytest.raises(ur.CannotTell):
            u.read(6000, 100)
        assert not u.failed
        assert u.read(0, 100) == data[:100]
    finally:
        u.close()
        two.close()


def test_every_provider_down_is_held_and_the_reader_answers_again_when_the_hold_ends(srv):
    """One reader serves a whole promote: a short outage of every provider must not end it."""
    u, two, data, _ids, dials = _two(srv, True, True)
    try:
        with pytest.raises(ur.CannotTell):
            u.read(0, 100)
        assert not u.failed and dials == {"a": 1, "b": 1}
        with pytest.raises(ur.CannotTell):
            u.read(0, 100)
        assert dials == {"a": 1, "b": 1}  # held: nothing is dialed
        u.conn_factory = ur._Conn  # the line is back
        u.down = [(0.0, None)] * 2  # and the hold has run out
        assert u.read(0, 100) == data[:100]
    finally:
        u.close()
        two.close()


# ------------------------------------------------------------------ the direct reader (no front end)

def test_the_direct_reader_reads_a_plain_post_and_a_stored_rar_set_by_remote_path(srv, tmp_path):
    import gzip
    from tiering.offload import ops
    ids = [f"d{i}@t" for i in range(5)]
    post(srv, RAR_DATA, ids)
    plain, packed = tmp_path / "a.nzb", tmp_path / "b.nzb.gz"
    plain.write_bytes(nzb_of(("x.mkv", ids, 1000)))
    packed.write_bytes(gzip.compress(rar_set(srv, RAR_DATA, RAR_PIECES)))  # the archive keeps NZBs gzipped
    r = ur.DirectReader({"/r/a.mkv": str(plain), "/r/b.mkv": str(packed), None: None},
                        len(RAR_DATA), ops._read_restore_nzb, [srv.cfg()])
    try:
        for remote in ("/r/a.mkv", "/r/b.mkv"):
            for off, n in ((0, 10), (990, 20), (500, 3500), (0, 4500)):
                assert r.read_range(remote, off, n) == RAR_DATA[off:off + n], (remote, off, n)
        assert r.read_range("/r/a.mkv", 0, 0) == b""
        with pytest.raises(ur.CannotTell):  # never fewer bytes than asked
            r.read_range("/r/a.mkv", 4490, 20)
        for remote in (None, "/r/other.mkv"):  # a copy with no NZB
            with pytest.raises(ur.CannotTell):
                r.read_range(remote, 0, 10)
    finally:
        r.close()
    assert all(f.closed for f in r.files.values()) and len(r.files) == 2


def test_the_direct_reader_cannot_tell_for_a_packed_upload_a_lost_nzb_or_no_provider(srv, tmp_path):
    from tiering.offload import ops
    ids = [f"r{i}@t" for i in range(3)]
    post(srv, os.urandom(9000), ids)  # a volume, not the file itself
    nzb = tmp_path / "p.nzb"
    nzb.write_bytes(nzb_of(("x.r00", ids, 3000)))
    for nzbs, cfgs in (({"/r/p.mkv": str(nzb)}, [srv.cfg()]),
                       ({"/r/p.mkv": str(tmp_path / "gone.nzb")}, [srv.cfg()]),
                       ({"/r/p.mkv": str(nzb)}, [])):
        r = ur.DirectReader(nzbs, 50_000, ops._read_restore_nzb, cfgs)
        with pytest.raises(ur.CannotTell):
            r.read_range("/r/p.mkv", 0, 10)
        r.close()


def test_the_direct_reader_asks_again_once_the_providers_are_back(srv, tmp_path):
    """A UsenetFile that found every provider down stays failed for good; a promote retries for minutes."""
    from tiering.offload import ops
    data, ids, down = os.urandom(9000), [f"o{i}@t" for i in range(3)], [True]
    post(srv, data, ids)
    nzb = tmp_path / "o.nzb"
    nzb.write_bytes(nzb_of(("x.mkv", ids, 3000)))

    def factory(cfg):
        c = ur._Conn(cfg)
        real = c.open

        def op():
            if down[0]:
                raise ur.NntpUnavailable("network", "down")
            real()
        c.open = op
        return c
    r = ur.DirectReader({"/r/o.mkv": str(nzb)}, len(data), ops._read_restore_nzb, [srv.cfg()], factory)
    try:
        with pytest.raises(ur.ProviderDown):
            r.read_range("/r/o.mkv", 0, 100)
        down[0] = False
        assert r.read_range("/r/o.mkv", 0, 9000) == data
    finally:
        r.close()


def test_a_lost_article_reads_as_zeros_from_the_direct_reader_not_as_an_outage(srv, tmp_path):
    from tiering.offload import ops
    ids = [f"z{i}@t" for i in range(5)]
    post(srv, RAR_DATA, ids)
    plain, packed = tmp_path / "a.nzb", tmp_path / "b.nzb"
    plain.write_bytes(nzb_of(("x.mkv", ids, 1000)))
    raw = rar_set(srv, RAR_DATA, RAR_PIECES)
    packed.write_bytes(raw)
    last = sorted(ur.nzb_entries(raw))[-1][1]  # a later volume, its header gone too
    for mid in (ids[3], *last):
        del srv.bodies[mid]
    r = ur.DirectReader({"/r/a.mkv": str(plain), "/r/b.mkv": str(packed)}, len(RAR_DATA),
                        ops._read_restore_nzb, [srv.cfg()])
    try:
        for remote in ("/r/a.mkv", "/r/b.mkv"):
            assert r.read_range(remote, 0, 500) == RAR_DATA[:500]
            got = r.read_range(remote, 0, len(RAR_DATA))  # the chunk list then says: lost
            assert len(got) == len(RAR_DATA) and got != RAR_DATA
    finally:
        r.close()


def test_a_cover_image_packed_before_the_movie_is_stepped_over(srv):
    u = _rar_reader(srv, RAR_DATA, RAR_PIECES, volume=image_first)
    try:
        assert u.read(0, len(RAR_DATA)) == RAR_DATA
        vols = u.rar_volumes()
        assert [n for _, n, _, _ in vols] == RAR_PIECES and b"a.jpg" in vols[0][2]
    finally:
        u.close()


def test_only_a_whole_small_file_is_stepped_over():
    vol = image_first(1, 2, 4500, b"m" * 999)
    assert ur.rar_head(vol, 4500)["usize"] == 4500
    assert ur.rar_head(vol)["usize"] == 90  # nothing asked for: the first file, as before
    cut = vol[:ur.rar_head(vol)["doff"] + 90]  # the next header is not in the bytes at hand
    assert ur.rar_head(cut, 4500)["usize"] == 90
    assert ur.rar_head(vol, 7777)["usize"] == 4500  # a split file is never stepped over
