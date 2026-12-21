"""qualify proves the upload's bytes by the release's PAR2 and reads back only a few chunks.

The PAR2 files are built here (the format is public), so no par2 binary is needed."""
import hashlib
import os
import struct
import zlib

import pytest

from test_qualify import REL, World
from test_usenet_read import nzb_of, post, rar_volume
from tiering.offload import altmount as am
from tiering.offload import par2
from tiering.offload import qualify as q

CH = 4096
SLICE = 10_000
SIZE = 120_007  # not a multiple of the slice: the last slice is summed padded
PAR_IDS = ["p0@t"]
VOL_IDS = ["pv0@t", "pv1@t"]  # recovery volume: named in the NZB, never fetched
PATH = f"/movies/{REL}/{REL}.mkv"


def packet(typ: bytes, body: bytes, set_id: bytes) -> bytes:
    rest = set_id + typ + body
    return par2.MAGIC + struct.pack("<Q", 64 + len(body)) + hashlib.md5(rest).digest() + rest


def build_par2(files, slice_size=SLICE, bad_md5=False) -> bytes:
    """A PAR2 index for ``files`` ([(name, bytes)]): Main, a FileDesc and an IFSC each."""
    descs, sums, ids = [], [], []
    for name, data in files:
        nm = name.encode() + b"\0" * (-len(name) % 4)
        m16 = hashlib.md5(data[:16384]).digest()
        fid = hashlib.md5(m16 + struct.pack("<Q", len(data)) + name.encode()).digest()
        ids.append(fid)
        descs.append((fid, hashlib.md5(data).digest() + m16 + struct.pack("<Q", len(data)) + nm))
        ifsc = b""
        for i in range(0, len(data), slice_size):
            s = data[i:i + slice_size].ljust(slice_size, b"\0")
            ifsc += hashlib.md5(s).digest() + struct.pack("<I", zlib.crc32(s))
        sums.append((fid, ifsc))
    main = struct.pack("<QI", slice_size, len(ids)) + b"".join(ids)
    sid = hashlib.md5(main).digest()
    out = packet(par2.T_MAIN, main, sid)
    for fid, d in descs:
        out += packet(par2.T_DESC, fid + d, sid)
    for fid, i in sums:
        out += packet(par2.T_IFSC, fid + i, sid)
    if bad_md5:
        b = bytearray(out)
        b[20] ^= 1  # the first packet's own MD5
        out = bytes(b)
    return out


IDX = "&quot;x.par2&quot;"


def plain_nzb(content, srv, index=None, extra_files=()):
    """The media file, the par2 index and a recovery volume (whose articles do not exist)."""
    media = [f"s{i}@t" for i in range(40)]
    files = [("&quot;x.mkv&quot;", media, len(content) * 21 // 20 // 40 + 1), *extra_files]
    if index is None:
        return nzb_of(*files), media
    post(srv, index, PAR_IDS)
    files += [(IDX, PAR_IDS, 500), ("&quot;x.vol00+01.par2&quot;", VOL_IDS, 90_000)]
    return nzb_of(*files), media + PAR_IDS + VOL_IDS


def make(tmp_path, monkeypatch, index_of=lambda c: build_par2([("x.mkv", c)]), content=None,
         extra_files=(), nzb=None):
    monkeypatch.setattr(q, "HASH_CHUNK", CH)
    monkeypatch.setattr(q, "HASH_REREAD_PAUSE", 0.0)
    content = content or os.urandom(SIZE)
    # the NZB is made once the servers exist, for its par2's bodies: a World first, its nzb after
    w = World(tmp_path, content=content)
    index = index_of(content) if index_of else None
    raw, ids = plain_nzb(content, w.prim, index, extra_files) if nzb is None else nzb(w, content)
    for n in (w.prim, w.sec):
        n.ids.update(ids)
    w.nz.releases["exact"]["nzb"] = raw
    w.nzb = raw
    return w


@pytest.fixture
def remote_bytes(monkeypatch):
    got = []
    real = am.WebDavReader.read_range

    def read_range(self, path, off, n):
        b = real(self, path, off, n)
        got.append(len(b))
        return b
    monkeypatch.setattr(am.WebDavReader, "read_range", read_range)
    return got


def test_parse_reads_what_build_wrote():
    data = os.urandom(30_000)
    ss, descs = par2.parse(build_par2([("a.bin", data)]))
    assert ss == SLICE and descs[0].length == 30_000 and descs[0].name == b"a.bin"
    assert descs[0].md5 == hashlib.md5(data).digest() and len(descs[0].slices) == 3


def test_a_matching_release_passes_by_par2_reading_only_samples(tmp_path, monkeypatch, remote_bytes):
    w = make(tmp_path, monkeypatch)
    try:
        r = w.run()
        assert r.ok, r.steps
        h = r.steps["hash"]
        assert h["path"] == "par2" and "why" not in h
        assert r.fields["sha256"] == hashlib.sha256(w.content).hexdigest()
        assert 2 <= h["chunks"] <= 2 + q.PAR2_SAMPLES and sum(remote_bytes) <= (2 + q.PAR2_SAMPLES) * CH
        assert sum(remote_bytes) < SIZE // 2
        assert r.read_bytes == SIZE  # the night's cap counts what it always counted
    finally:
        w.close()


def test_the_samples_are_the_same_for_a_retry_and_include_both_ends():
    a = q.sample_offsets("row1", SIZE, CH)
    assert a == q.sample_offsets("row1", SIZE, CH) and a != q.sample_offsets("row2", SIZE, CH)
    assert a[0] == 0 and a[-1] == (SIZE - 1) // CH * CH and len(a) <= 2 + q.PAR2_SAMPLES
    assert q.sample_offsets("r", 10, CH) == [0]


def test_a_one_byte_difference_in_l_is_hash_mismatch(tmp_path, monkeypatch, remote_bytes):
    w = make(tmp_path, monkeypatch)
    try:
        bad = bytearray(w.content)
        bad[70_000] ^= 1  # past the first 16 KiB, which would only make the par2 skip
        w.lib.write_bytes(bytes(bad))
        r = w.run()
        assert not r.ok and r.reasons == ["hash_mismatch"]
        h = r.steps["hash"]
        assert h["kind"] == "par2" and h["path"] == "par2" and remote_bytes == []
        assert r.read_bytes == SIZE
    finally:
        w.close()


def test_a_corrupt_packet_md5_falls_back_to_the_full_read(tmp_path, monkeypatch, remote_bytes):
    w = make(tmp_path, monkeypatch, index_of=lambda c: build_par2([("x.mkv", c)], bad_md5=True))
    try:
        r = w.run()
        assert r.ok, r.steps
        h = r.steps["hash"]
        assert h["path"] == "full" and h["why"].startswith("par2 unreadable")
        assert sum(remote_bytes) == SIZE
    finally:
        w.close()


def test_no_par2_in_the_nzb_falls_back(tmp_path, monkeypatch, remote_bytes):
    w = make(tmp_path, monkeypatch, index_of=None)
    try:
        r = w.run()
        assert r.ok and r.steps["hash"]["path"] == "full"
        assert "no par2" in r.steps["hash"]["why"] and sum(remote_bytes) == SIZE
    finally:
        w.close()


def test_two_descriptions_of_this_length_fall_back(tmp_path, monkeypatch):
    w = make(tmp_path, monkeypatch,
             index_of=lambda c: build_par2([("x.mkv", c), ("y.mkv", os.urandom(SIZE))]))
    try:
        r = w.run()
        assert r.ok and r.steps["hash"]["path"] == "full"
        assert r.steps["hash"]["why"].startswith("ambiguous")
    finally:
        w.close()


def test_a_par2_of_other_files_falls_back(tmp_path, monkeypatch):
    w = make(tmp_path, monkeypatch, index_of=lambda c: build_par2([("y.mkv", os.urandom(SIZE + 1))]))
    try:
        r = w.run()
        assert r.ok and r.steps["hash"]["path"] == "full"
        assert r.steps["hash"]["why"].startswith("no match")
    finally:
        w.close()


def test_a_missing_article_still_fails_the_stat(tmp_path, monkeypatch):
    w = make(tmp_path, monkeypatch)
    try:
        w.sec.ids.discard("s17@t")
        r = w.run()
        assert not r.ok and r.reasons == ["missing_segments_secondary"]
        assert r.steps["hash"]["path"] == "par2"  # the proof ran, the STAT still decides
    finally:
        w.close()


def test_a_zero_filled_sample_read_is_read_again(tmp_path, monkeypatch):
    w = make(tmp_path, monkeypatch)
    real = am.WebDavReader.read_range
    seen = []

    def read_range(self, path, off, n):
        b = real(self, path, off, n)
        seen.append(off)
        return b"\0" * len(b) if len(seen) == 1 else b
    monkeypatch.setattr(am.WebDavReader, "read_range", read_range)
    try:
        r = w.run()
        assert r.ok, r.steps
        assert r.steps["hash"]["path"] == "par2" and r.steps["hash"]["fixed"] == 1
    finally:
        w.close()


def test_a_sample_that_stays_wrong_is_hash_mismatch(tmp_path, monkeypatch):
    w = make(tmp_path, monkeypatch)
    try:
        bad = bytearray(w.content)
        bad[0] ^= 1  # the first chunk is always a sample
        w.dav.files[PATH] = bytes(bad)
        r = w.run()
        assert not r.ok and r.reasons == ["hash_mismatch"] and r.steps["hash"]["first_bad"] == 0
    finally:
        w.close()


def test_the_kill_switch_reads_everything(tmp_path, monkeypatch, remote_bytes):
    w = make(tmp_path, monkeypatch)
    try:
        r = w.run(par2=False)
        assert r.ok
        assert r.steps["hash"]["path"] == "full" and r.steps["hash"]["why"] == "switched off"
        assert sum(remote_bytes) == SIZE and r.read_bytes == SIZE
    finally:
        w.close()


# ------------------------------------------------------------------ RAR

PIECES = [30_000, 30_000, 30_000, 30_007]


def rar_world(tmp_path, monkeypatch, bump=None, par=True, **kw):
    """A stored RAR5 set whose volumes the par2 describes; L is the file inside."""
    cap = {}

    def nzb(w, content):
        vols, at = [], 0
        for j, n in enumerate(PIECES, 1):
            vols.append((f"x.part{j:02d}.rar", rar_volume(j, len(PIECES), len(content),
                                                          content[at:at + n], **kw)))
            at += n
        files, ids = [], []
        for name, vol in vols:
            vid = [f"v{name}{i}@t" for i in range(4)]
            post(w.prim, vol, vid)
            files.append((f"&quot;{name}&quot;", vid, -(-len(vol) // 4)))
            ids += vid
        if par:
            sets = [(n, bump(v) if bump else v) for n, v in vols]
            post(w.prim, build_par2(sets), PAR_IDS)
            files.append((IDX, PAR_IDS, 500))
            ids += PAR_IDS
        cap["files"] = files
        return nzb_of(*files), ids
    return make(tmp_path, monkeypatch, index_of=None, nzb=nzb)


def test_a_stored_rar_release_passes_by_par2_rar(tmp_path, monkeypatch, remote_bytes):
    w = rar_world(tmp_path, monkeypatch)
    try:
        r = w.run()
        assert r.ok, r.steps
        assert r.steps["hash"]["path"] == "par2-rar" and "why" not in r.steps["hash"]
        assert sum(remote_bytes) < SIZE // 2 and r.read_bytes == SIZE
    finally:
        w.close()


def test_a_rar_volume_the_par2_does_not_describe_falls_back(tmp_path, monkeypatch, remote_bytes):
    def bump(vol):  # the par2 was made from other bytes than the volumes hold
        return vol[:-1] + bytes([vol[-1] ^ 1])
    w = rar_world(tmp_path, monkeypatch, bump=bump)
    try:
        r = w.run()
        assert r.ok and r.steps["hash"]["path"] == "full"
        assert "not described" in r.steps["hash"]["why"] and sum(remote_bytes) == SIZE
    finally:
        w.close()


def test_a_difference_in_l_inside_a_rar_set_never_passes(tmp_path, monkeypatch):
    w = rar_world(tmp_path, monkeypatch)
    try:
        bad = bytearray(w.content)
        bad[45_000] ^= 1
        w.lib.write_bytes(bytes(bad))
        r = w.run()
        assert not r.ok and r.reasons == ["hash_mismatch"]  # the full read says so
        assert r.steps["hash"]["path"] == "full"
    finally:
        w.close()


def test_a_compressed_rar_set_falls_back(tmp_path, monkeypatch, remote_bytes):
    w = rar_world(tmp_path, monkeypatch, par=True, method=3)
    try:
        r = w.run()
        # the nzb is rejected or read in full: never proven by par2
        assert r.steps.get("hash", {}).get("path", "full") == "full"
    finally:
        w.close()
