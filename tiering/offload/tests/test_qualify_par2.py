"""qualify proves the upload's bytes by the release's PAR2 and reads back only a few chunks.

The PAR2 files are built here (the format is public), so no par2 binary is needed."""
import hashlib
import os
import struct
import threading
import zlib

import pytest

from test_qualify import REL, World
from test_usenet_read import image_first, nzb_of, old_names, post, rar4_volume, rar_volume, yenc
from tiering.offload import altmount as am
from tiering.offload import par2
from tiering.offload import usenet_read as ur
from tiering.offload import qualify as q

CH = 4096
SLICE = 10_000
SIZE = 120_007  # not a multiple of the slice: the last slice is summed padded
PAR_IDS = ["p0@t"]
VOL_IDS = ["pv0@t", "pv1@t"]  # recovery volume: named in the NZB, never read as the index
PATH = f"/movies/{REL}/{REL}.mkv"


# the public format's literals, not the parser's constants: a wrong constant must fail here
MAGIC, MAIN, DESC, IFSC = b"PAR2\0PKT", b"PAR 2.0\0Main\0\0\0\0", b"PAR 2.0\0FileDesc", b"PAR 2.0\0IFSC\0\0\0\0"
CREATOR = b"PAR 2.0\0Creator\0"


def packet(typ: bytes, body: bytes, set_id: bytes) -> bytes:
    rest = set_id + typ + body
    return MAGIC + struct.pack("<Q", 64 + len(body)) + hashlib.md5(rest).digest() + rest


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
    out = packet(MAIN, main, sid)
    for fid, d in descs:
        out += packet(DESC, fid + d, sid)
    for fid, i in sums:
        out += packet(IFSC, fid + i, sid)
    if bad_md5:
        b = bytearray(out)
        b[20] ^= 1  # the first packet's own MD5
        out = bytes(b)
    return out


IDX = "&quot;x.par2&quot;"


def plain_nzb(content, srv, index=None, extra_files=()):
    """The media file, the par2 index and a recovery volume."""
    media = [f"s{i}@t" for i in range(40)]
    # the first part's body only: it places the file (plain_parts); a chunk read still cannot tell
    srv.bodies[media[0]] = yenc(content[:-(-len(content) // 40)], 1, 40, 1, len(content))
    files = [("&quot;x.mkv&quot;", media, len(content) * 21 // 20 // 40 + 1), *extra_files]
    if index is None:
        return nzb_of(*files), media
    post(srv, index, PAR_IDS)
    post(srv, b"v" * 1000, VOL_IDS)  # the biggest file here: its first part is probed for L's size
    files += [(IDX, PAR_IDS, 500), ("&quot;x.vol00+01.par2&quot;", VOL_IDS, 90_000)]
    return nzb_of(*files), media + PAR_IDS + VOL_IDS


def make(tmp_path, monkeypatch, index_of=lambda c: build_par2([("x.mkv", c)]), content=None,
         extra_files=(), nzb=None):
    monkeypatch.setattr(q, "HASH_CHUNK", CH)
    monkeypatch.setattr(q, "PAR2_SAMPLE_CHUNK", CH)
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
        assert r.read_bytes == 0  # no whole upload was read: the night's cap counts the file once, offloaded
    finally:
        w.close()


def test_par2_samples_are_read_in_their_own_smaller_chunks(tmp_path, monkeypatch, remote_bytes):
    w = make(tmp_path, monkeypatch)
    monkeypatch.setattr(q, "PAR2_SAMPLE_CHUNK", 1024)  # smaller than HASH_CHUNK (CH): a sample is one 1 KiB read
    try:
        r = w.run()
        assert r.ok, r.steps
        assert r.steps["hash"]["path"] == "par2"
        assert remote_bytes and max(remote_bytes) <= 1024
        assert sum(remote_bytes) <= (2 + q.PAR2_SAMPLES) * 1024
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
        assert h["path"] == "par2" and h["why"] == "par2 mismatch" and h["struck"]
        # the full read confirms before a listing is struck. It ends at the first chunk that
        # stays wrong, so how much of the rest its other workers read by then is a matter of timing
        assert sum(remote_bytes) > 0 and r.read_bytes == SIZE
    finally:
        w.close()


def test_a_hole_in_l_is_local_damaged_and_strikes_nothing(tmp_path, monkeypatch):
    w = make(tmp_path, monkeypatch)
    post(w.prim, w.content, [f"s{i}@t" for i in range(40)])  # the articles say what L should hold
    monkeypatch.setattr(q, "HOLE_MIN", 1000)  # random bytes are zero here and there: not a whole 4096
    try:
        bad = bytearray(w.content)
        bad[69_632:81_920] = b"\0" * 12_288  # whole chunks  # a lost article zero-filled in L, upload holds data
        w.lib.write_bytes(bytes(bad))
        r = w.run()
        assert not r.ok and r.reasons == ["local_damaged"]
        h = r.steps["hash"]
        assert h["path"] == "par2" and h["why"] == "par2 mismatch" and "struck" not in h
    finally:
        w.close()


def test_creator_and_unknown_packets_are_skipped_and_names_may_be_padded():
    data = os.urandom(30_000)
    raw = build_par2([("a.bin", data)])
    sid = raw[32:48]
    extra = packet(CREATOR, b"par2cmdline\0\0\0\0\0", sid) + packet(b"PAR 2.0\0Unknown\0", b"abcd", sid)
    ss, descs = par2.parse(extra + raw)
    assert ss == SLICE and descs[0].name == b"a.bin"


def test_conflicting_duplicate_packets_are_rejected():
    data = os.urandom(30_000)
    raw = build_par2([("a.bin", data)])
    sid = raw[32:48]
    off, packets = 0, []
    while off < len(raw):
        n = struct.unpack_from("<Q", raw, off + 8)[0]
        packets.append(raw[off:off + n])
        off += n
    desc, ifsc = packets[1], packets[2]
    par2.parse(raw + desc + ifsc)  # identical repeats are fine
    body = bytearray(desc[64:])
    body[16] ^= 1  # another full MD5 under the same file id
    with pytest.raises(par2.Par2Error, match="conflicting"):
        par2.parse(raw + packet(DESC, bytes(body), sid))
    body = bytearray(ifsc[64:])
    body[20] ^= 1
    with pytest.raises(par2.Par2Error, match="conflicting"):
        par2.parse(raw + packet(IFSC, bytes(body), sid))


@pytest.mark.parametrize("v,on", [("0", False), ("false", False), (" No ", False), ("OFF", False),
                                  ("1", True), ("", True), ("yes", True)])
def test_the_kill_switch_forms(monkeypatch, v, on):
    from tiering.offload import wiring
    seen = {}
    monkeypatch.setattr(wiring, "clients", lambda e: type("C", (), {
        "reader": 0, "importer": 0, "indexers": 0, "stat_primary": 0, "stat_secondary": 0,
        "archive": 0})())
    monkeypatch.setattr(wiring, "read_counter", lambda e: None)
    monkeypatch.setattr(q, "qualify", lambda row, **kw: seen.setdefault("par2", kw["par2"]))
    wiring.qualify_from_env({"TIERING_QUALIFY_PAR2": v})({})
    assert seen["par2"] is on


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


@pytest.mark.parametrize("lost", [17, 39])
def test_an_nzb_that_lacks_a_part_of_the_file_is_never_proven_by_par2(tmp_path, monkeypatch, lost):
    """The PAR2 describes the poster's file; the STAT asks only about the articles this NZB
    lists. A part the NZB lacks (a middle one, the last one) must not pass on samples."""
    def nzb(w, content):
        media = [f"s{i}@t" for i in range(40)]
        p = post(w.prim, content, media)
        post(w.prim, build_par2([("x.mkv", content)]), PAR_IDS)
        segs = "".join(f'<segment bytes="{p + 100}" number="{i + 1}">{m}</segment>'
                       for i, m in enumerate(media) if i != lost)
        raw = ('<?xml version="1.0"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">'
               f'<file subject="&quot;x.mkv&quot;"><segments>{segs}</segments></file>'
               f'<file subject="{IDX}"><segments><segment bytes="500" number="1">{PAR_IDS[0]}'
               "</segment></segments></file></nzb>").encode()
        return raw, [m for i, m in enumerate(media) if i != lost] + PAR_IDS
    w = make(tmp_path, monkeypatch, index_of=None, nzb=nzb)
    try:
        u = ur.UsenetFile(w.nzb, w.prim.cfg(), SIZE)
        try:
            with pytest.raises(q.Par2Skip, match="the post cannot be placed"):
                q.par2_plan(u, str(w.lib), SIZE)
        finally:
            u.close()
        r = w.run(full_read=False)
        assert not r.ok and r.reasons == ["par2_unproven"]
        assert "the post cannot be placed" in r.steps["hash"]["why"]
    finally:
        w.close()


def test_a_plain_par2_proof_needs_the_file_posted_as_itself(tmp_path, monkeypatch):
    w = make(tmp_path, monkeypatch)
    try:
        del w.prim.bodies["s0@t"]  # the first part cannot be fetched: the file is not placed
        r = w.run()
        assert r.ok and r.steps["hash"]["path"] == "full"
        assert "the post cannot be placed" in r.steps["hash"]["why"]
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


def rar_world(tmp_path, monkeypatch, bump=None, par=True, pieces=PIECES, junk=b"", volume=rar_volume,
              name_of=lambda j, v: f"x.part{j:02d}.rar", **kw):
    """A stored RAR5 set whose volumes the par2 describes; L is the file inside."""
    cap = {}

    def nzb(w, content):
        vols, at = [], 0
        for j, n in enumerate(pieces, 1):
            vols.append((name_of(j, len(pieces)), volume(j, len(pieces), len(content),
                                                          content[at:at + n], **kw) + junk))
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
        assert sum(remote_bytes) < SIZE // 2 and r.read_bytes == 0
    finally:
        w.close()


@pytest.mark.parametrize("volume,name_of", [
    (rar4_volume, lambda j, v: f"x.part{j:02d}.rar"), (rar4_volume, old_names), (rar_volume, old_names)])
def test_rar4_and_old_named_stored_sets_pass_by_par2_rar(tmp_path, monkeypatch, remote_bytes, volume, name_of):
    w = rar_world(tmp_path, monkeypatch, volume=volume, name_of=name_of)
    try:
        r = w.run()
        assert r.ok, r.steps
        assert r.steps["hash"]["path"] == "par2-rar" and "why" not in r.steps["hash"]
        assert r.read_bytes == 0
    finally:
        w.close()


def test_a_rar4_set_whose_par2_differs_never_passes_by_par2(tmp_path, monkeypatch):
    w = rar_world(tmp_path, monkeypatch, volume=rar4_volume,
                  bump=lambda vol: vol[:-1] + bytes([vol[-1] ^ 1]))
    try:
        r = w.run()
        assert r.steps["hash"]["path"] != "par2-rar"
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


def test_a_rar_volume_with_much_after_the_file_is_not_fetched_for_a_proof(tmp_path, monkeypatch,
                                                                        remote_bytes):
    monkeypatch.setattr(ur, "RAR_TAIL_MAX", 1_000)  # a real set's bound is 1 MiB; the test NZB must stay near L's size
    w = rar_world(tmp_path, monkeypatch, pieces=[SIZE], junk=os.urandom(8_000))
    try:
        r = w.run()
        assert r.ok, r.steps
        h = r.steps["hash"]
        assert h["path"] == "full" and "after the file" in h["why"] and sum(remote_bytes) == SIZE
    finally:
        w.close()


def test_a_failed_rar_probe_leaves_the_full_read_able_to_say_why(tmp_path, monkeypatch):
    w = rar_world(tmp_path, monkeypatch, method=3)
    real = am.WebDavReader.read_range
    seen = []

    def read_range(self, path, off, n):
        b = real(self, path, off, n)
        seen.append(off)
        return b"\0" * len(b) if len(seen) == 1 else b
    monkeypatch.setattr(am.WebDavReader, "read_range", read_range)
    try:
        r = w.run()
        h = r.steps.get("hash", {})
        assert h.get("usenet_why") != "error", h
    finally:
        w.close()


@pytest.mark.parametrize("v,on", [(None, False), ("0", False), ("1", True), (" Yes ", True), ("off", False)])
def test_the_full_read_switch_defaults_off(monkeypatch, v, on):
    from tiering.offload import wiring
    seen = {}
    monkeypatch.setattr(wiring, "clients", lambda e: type("C", (), {
        "reader": 0, "importer": 0, "indexers": 0, "stat_primary": 0, "stat_secondary": 0,
        "archive": 0})())
    monkeypatch.setattr(wiring, "read_counter", lambda e: None)
    monkeypatch.setattr(q, "qualify", lambda row, **kw: seen.setdefault("full", kw["full_read"]))
    wiring.qualify_from_env({} if v is None else {"TIERING_QUALIFY_FULL_READ": v})({})
    assert seen["full"] is on


def test_no_full_read_refuses_a_release_without_par2_and_reads_nothing(tmp_path, monkeypatch, remote_bytes):
    w = make(tmp_path, monkeypatch, index_of=None)
    try:
        r = w.run(full_read=False)
        assert not r.ok and r.reasons == ["par2_unproven"]
        h = r.steps["hash"]
        assert h["path"] == "full" and "no par2" in h["why"] and not h.get("struck")
        assert sum(remote_bytes) == 0 and r.read_bytes == 0  # neither the upload nor L was read
    finally:
        w.close()


def test_no_full_read_refuses_a_mismatch_and_strikes_nothing(tmp_path, monkeypatch, remote_bytes):
    w = make(tmp_path, monkeypatch)
    try:
        bad = bytearray(w.content)
        bad[70_000] ^= 1
        w.lib.write_bytes(bytes(bad))
        r = w.run(full_read=False)
        assert not r.ok and r.reasons == ["par2_unproven"]
        h = r.steps["hash"]
        assert h["path"] == "par2" and h["kind"] == "mismatch" and not h.get("struck")
        assert sum(remote_bytes) == 0 and r.read_bytes == 0  # L was read for the proof, no upload
    finally:
        w.close()


def test_no_full_read_still_passes_a_matching_release_by_samples(tmp_path, monkeypatch, remote_bytes):
    w = make(tmp_path, monkeypatch)
    try:
        r = w.run(full_read=False)
        assert r.ok and r.steps["hash"]["path"] == "par2" and 0 < sum(remote_bytes) < SIZE
    finally:
        w.close()


class Reads:
    """A bgreads.ReadCounter with ``left`` whole-file reads to give."""

    def __init__(self, left):
        self.left, self.asked = left, 0

    def take(self):
        self.asked += 1
        self.left -= 1
        return self.left >= 0


def test_a_par2_proof_takes_no_whole_file_read_and_a_spent_counter_does_not_refuse_it(tmp_path, monkeypatch):
    w = make(tmp_path, monkeypatch)
    try:
        reads = Reads(0)  # the day's promotes spent the counter
        r = w.run(reads=reads)
        assert r.ok and r.steps["hash"]["path"] == "par2", r.steps
        assert reads.asked == 0 and r.read_bytes == 0
    finally:
        w.close()


def test_the_full_read_takes_its_count_right_before_it_and_waits_on_a_spent_counter(tmp_path, monkeypatch,
                                                                                    remote_bytes):
    w = make(tmp_path, monkeypatch, index_of=None)  # no PAR2: only the whole upload can prove it
    try:
        reads = Reads(1)
        r = w.run(reads=reads)
        assert r.ok and (reads.asked, r.read_bytes) == (1, SIZE) and sum(remote_bytes) == SIZE
        del remote_bytes[:]
        r = w.run(reads=reads)  # spent now
        assert not r.ok and r.reasons == ["hash_unsure"] and r.steps["hash"]["kind"] == "read_budget"
        assert sum(remote_bytes) == 0 and r.read_bytes == 0
        r = w.run(reads=reads, full_read=False)  # refused before the counter is asked
        assert r.reasons == ["par2_unproven"] and reads.asked == 2
    finally:
        w.close()


def test_rar_volumes_named_in_swapped_order_still_pass_by_par2_rar(tmp_path, monkeypatch, remote_bytes):
    swap = {2: 3, 3: 2}
    w = rar_world(tmp_path, monkeypatch, name_of=lambda j, v: f"x.part{swap.get(j, j):02d}.rar")
    try:
        r = w.run()
        assert r.ok, r.steps
        assert r.steps["hash"]["path"] == "par2-rar" and "why" not in r.steps["hash"]
    finally:
        w.close()


def test_a_rar_set_with_a_cover_image_first_is_proven(tmp_path, monkeypatch, remote_bytes):
    w = rar_world(tmp_path, monkeypatch, volume=image_first)
    try:
        r = w.run(full_read=False)
        assert r.ok and r.steps["hash"]["path"] == "par2-rar", r.steps
    finally:
        w.close()


@pytest.mark.parametrize("bad_first", [True, False])
def test_the_next_exact_listing_is_tried_when_the_first_cannot_be_proven(tmp_path, monkeypatch, bad_first):
    w = make(tmp_path, monkeypatch)
    try:
        ids = [f"n{i}@t" for i in range(40)]  # the same file posted again, without a PAR2
        post(w.prim, w.content, ids)
        for n in (w.prim, w.sec):
            n.ids.update(ids)
        good = w.nz.releases.pop("exact")
        bare = {"title": REL, "nzb": nzb_of(("&quot;x.mkv&quot;", ids, SIZE * 21 // 20 // 40 + 1))}
        both = [("bare", bare), ("good", good)]
        alt = w.nz.releases.pop("alt")
        w.nz.releases.update(dict(both if bad_first else both[::-1]), alt=alt)
        r = w.run(full_read=False)
        assert r.ok and r.steps["hash"]["path"] == "par2", r.steps
        w.nz.releases.pop("good")  # none left that proves it
        r = w.run(full_read=False)
        assert r.reasons == ["par2_unproven"] and "import" not in r.steps
        assert r.steps["hash"]["why"] == "par2 not fetched: no par2" and r.steps["hash"]["tried"] == 1
    finally:
        w.close()


@pytest.mark.parametrize("says, why, tried", [
    (["par2 not fetched: provider network", "no match: b"], "par2 not fetched: provider network", 1),
    (["no match: a", "no match, not a stored rar set: no provider connection free"],
     "no match, not a stored rar set: no provider connection free", 2),
    (["par2 not fetched: article not on any provider", "no match: b"], "no match: b", 2)])
def test_an_outage_ends_the_tries_and_a_lost_article_does_not_hide_a_no(tmp_path, monkeypatch, says, why, tried):
    w = make(tmp_path, monkeypatch)
    try:
        one, alt = w.nz.releases.pop("exact"), w.nz.releases.pop("alt")
        w.nz.releases.update(a=one, b=dict(one), alt=alt)
        left = list(says)

        def plan(*a):
            raise q.Par2Skip(left.pop(0))
        monkeypatch.setattr(q, "par2_plan", plan)
        r = w.run(full_read=False)
        assert r.reasons == ["par2_unproven"] and "import" not in r.steps
        assert (r.steps["hash"]["why"], r.steps["hash"]["tried"]) == (why, tried)
    finally:
        w.close()


def test_a_volume_that_starts_otherwise_is_refused_before_the_file_is_read(tmp_path, monkeypatch):
    w = rar_world(tmp_path, monkeypatch, bump=lambda vol: vol[:9000] + b"x" + vol[9001:])
    try:
        u = ur.UsenetFile(w.nzb, w.prim.cfg(), SIZE)
        try:
            with pytest.raises(q.Par2Skip, match="not described"):
                q.par2_plan(u, str(w.lib), SIZE)
        finally:
            u.close()
    finally:
        w.close()


@pytest.mark.parametrize("full", [True, False])
def test_every_article_the_import_and_every_sample_of_a_check_come_after_whoever_watches(tmp_path, monkeypatch, full):
    w = make(tmp_path, monkeypatch)
    free, seen = threading.local(), []
    monkeypatch.setattr(q.pacing, "give_way", lambda: setattr(free, "ok", True))

    def after(cls, name, what):
        real = getattr(cls, name)

        def call(*a, **k):
            seen.append((what, getattr(free, "ok", False)))
            free.ok = False  # one wait, one read
            return real(*a, **k)
        monkeypatch.setattr(cls, name, call)
    after(ur.UsenetFile, "_body", "article")
    after(am.ImportClient, "import_nzb", "import")
    after(am.WebDavReader, "read_range", "sample")
    try:
        assert w.run(full_read=full).ok
    finally:
        w.close()
    assert {what for what, _ in seen} == {"article", "import", "sample"} and all(ok for _, ok in seen)
