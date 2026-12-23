"""PAR2 recovery: the field math, the RecvSlic parser and Repair, against recovery data made by a
real par2 tool (par2cmdline-turbo 1.4.0, see data/par2/README.md) and against round trips."""
import hashlib
import os
import random
import struct

import pytest

from tiering.offload import par2, par2rec
from tiering.offload.par2 import Par2Error
from tiering.offload.par2rec import RepairError

DATA = os.path.join(os.path.dirname(__file__), "data", "par2")
# (dir, slice size, files, vol file, exponents the tool wrote)
SETS = {
    "a": (4096, ["a1.bin", "a2.bin", "a3.bin"], "set.vol0+4.par2", [0, 1, 2, 3]),
    "b": (65536, ["b1.bin", "b2.bin"], "set.vol3+2.par2", [3, 4]),
}


def load(name):
    """(slice size, [(file bytes)], input slices zero-padded, vol bytes, exponents)."""
    size, files, vol, exps = SETS[name]
    byname = {f.encode(): open(os.path.join(DATA, name, f), "rb").read() for f in files}
    vol = open(os.path.join(DATA, name, vol), "rb").read()
    raw = [byname[d.name] for d in par2.parse(vol)[1]]  # input order: the Main packet's file-id order, not the names'
    slices = [r[i:i + size].ljust(size, b"\0") for r in raw for i in range(0, len(r), size)]
    return size, raw, slices, vol, exps


def repair(name, missing, blocks=None, order=None):
    size, _, slices, vol, _ = load(name)
    r = par2rec.Repair(size, len(slices), missing, blocks or par2.recovery_blocks(vol))
    idx = [i for i in range(len(slices)) if i not in missing]
    for i in order(idx) if order else idx:
        r.feed(i, slices[i])
    return r.result(), slices


# --- field math ---

def test_constants_follow_the_spec():
    # n skips every multiple of 3, 5, 17 and 257; the constant is 2**n in GF(2^16) mod 0x1100B
    assert par2rec.input_logs(10) == [1, 2, 4, 7, 8, 11, 13, 14, 16, 19]
    x, want = 1, []
    for n in range(1, 20):
        x <<= 1
        if x & 0x10000:
            x ^= 0x1100B
        want.append(x)
    assert par2rec.input_constants(10) == [want[n - 1] for n in par2rec.input_logs(10)]
    assert par2rec.input_constants(3) == [2, 4, 16]
    assert par2rec.input_logs(32768)[-1] < 65535
    with pytest.raises(RepairError):
        par2rec.input_logs(32769)


def test_field_laws():
    log, exp = par2rec._tables()
    assert int(exp[16]) == 0x100B and int(exp[65535]) == 1  # 2^16 = x^12+x^3+x+1; order 65535
    assert sorted(set(int(v) for v in exp[:65535])) == list(range(1, 65536))  # 2 generates every nonzero word
    rng = random.Random(1)
    for _ in range(200):
        a, b = rng.randrange(1, 65536), rng.randrange(1, 65536)
        assert par2rec.mul_pow(int(log[a]), 1) == a
        assert int(exp[log[a] + log[b]]) == int(exp[log[b] + log[a]])
        assert int(exp[log[a] + par2rec.ZERO]) == 0  # zero absorbs


# --- the RecvSlic parser ---

@pytest.mark.parametrize("name", SETS)
def test_recovery_blocks_read_every_block(name):
    size, _, _, vol, exps = load(name)
    blocks = par2.recovery_blocks(vol)
    assert [e for e, _ in blocks] == exps
    assert all(len(d) == size for _, d in blocks)
    assert par2.parse(vol)[0] == size  # the strict index parser still reads a real tool's vol file


def pkt(typ, body, set_id):
    rest = set_id + typ + body
    return par2.MAGIC + struct.pack("<Q", 64 + len(body)) + hashlib.md5(rest).digest() + rest


def test_corrupt_recovery_packets_are_refused():
    size, _, _, vol, _ = load("a")
    for _, d in par2.recovery_blocks(vol):  # one byte flipped inside each block's data
        pos = vol.index(d) + 10
        bad = bytearray(vol)
        bad[pos] ^= 1
        with pytest.raises(Par2Error, match="packet md5"):
            par2.recovery_blocks(bytes(bad))
    with pytest.raises(Par2Error):
        par2.recovery_blocks(vol[:-4])  # truncated
    main = struct.pack("<QI", size, 0)
    sid = hashlib.md5(main).digest()
    ok = pkt(par2.T_MAIN, main, sid) + pkt(par2.T_RECV, struct.pack("<I", 0) + b"x" * size, sid)
    assert par2.recovery_blocks(ok) == [(0, b"x" * size)]
    for bad, why in [
        (pkt(par2.T_RECV, struct.pack("<I", 0) + b"x" * size, b"\1" * 16) + ok, "main"),  # other set id, valid md5
        (pkt(par2.T_MAIN, main, sid) + pkt(par2.T_RECV, struct.pack("<I", 0) + b"x" * 8, sid), "size"),
        (pkt(par2.T_RECV, struct.pack("<I", 0) + b"x" * size, sid), "no main"),
        (pkt(par2.T_MAIN, main, b"\2" * 16), "id is not the main's md5"),
    ]:
        with pytest.raises(Par2Error):
            par2.recovery_blocks(bad)


# --- known answer: the real tool's recovery data ---

@pytest.mark.parametrize("name", SETS)
def test_encode_reproduces_the_tools_recovery_data(name):
    _, _, slices, vol, exps = load(name)
    got = par2rec.encode(slices, exps)
    assert got == [d for _, d in par2.recovery_blocks(vol)]


# --- repair ---

# a: files of 3, 5 and 2 slices (the last slice of each is short); b: 2 and 1 slices
@pytest.mark.parametrize("name,missing", [
    ("a", [4]),                # one slice of the second file
    ("a", [2]),                # the zero-padded last slice of the first file
    ("a", [7, 0]),             # two slices, unsorted: the last of file 2 (short) and the first of file 1
    ("a", [9, 3]),             # last slice of the third file, first of the second
    ("a", [1, 2, 7, 9]),       # all four recovery blocks used, last slices of three files
    ("b", [1]), ("b", [2]),    # b's blocks start at exponent 3, and its last slice is the second file's only one
    ("b", [0, 2]),
])
def test_repair_rebuilds_deleted_slices(name, missing):
    got, slices = repair(name, missing)
    assert got == {i: slices[i] for i in missing}


def test_repair_trims_to_the_real_files():
    size, raw, slices, _, _ = load("a")
    ends, first = [], 0
    for r in raw:
        first += -(-len(r) // size)
        ends.append(first - 1)  # the last (short) slice of each file
    got, _ = repair("a", ends + [0])
    # the rebuilt bytes are the file's tail, then zeros
    for r, last in zip(raw, ends):
        tail = len(r) % size
        assert got[last][:tail] == r[-tail:] and not any(got[last][tail:])


def test_feed_order_does_not_matter():
    a, _ = repair("a", [1, 5, 8], order=lambda x: x)
    for seed in range(3):
        b, _ = repair("a", [1, 5, 8], order=lambda x: random.Random(seed).sample(x, len(x)))
        assert b == a


def test_repair_uses_any_blocks_and_ignores_extras():
    _, _, _, vol, _ = load("a")
    blocks = par2.recovery_blocks(vol)
    got, slices = repair("a", [3], blocks=blocks[2:])  # one of the later blocks is enough
    assert got == {3: slices[3]}
    got, slices = repair("a", [3, 4], blocks=blocks[::-1] + blocks)  # duplicates and reverse order
    assert got == {3: slices[3], 4: slices[4]}


def test_nothing_missing():
    got, _ = repair("a", [], blocks=[])
    assert got == {}


def test_round_trip_synthetic():
    rng = random.Random(7)
    size, n = 1024, 60
    slices = [rng.randbytes(size) for _ in range(n - 1)] + [rng.randbytes(300)]  # short last slice
    padded = [s.ljust(size, b"\0") for s in slices]
    exps = [0, 1, 5, 100, 4242, 65534]
    rec = list(zip(exps, par2rec.encode(padded, exps)))
    missing = [59, 0, 17, 18, 30, 44]
    r = par2rec.Repair(size, n, missing, rec)
    for i in rng.sample(range(n), n):
        if i not in missing:
            r.feed(i, slices[i])  # the short slice is fed unpadded
    assert r.result() == {i: padded[i] for i in missing}


def test_errors():
    size, _, slices, vol, _ = load("a")
    blocks = par2.recovery_blocks(vol)
    n = len(slices)
    with pytest.raises(RepairError, match="cannot rebuild 5"):
        par2rec.Repair(size, n, [0, 1, 2, 3, 4], blocks)  # only 4 blocks
    with pytest.raises(RepairError, match="cannot rebuild 2"):
        par2rec.Repair(size, n, [0, 1], blocks[:1] * 3)  # the same exponent three times is one block
    # slices 2 and 3 have constants 2^4 and 2^7; exponent 21845 makes both c^e equal (7-4 = 3, 3*21845 = 65535)
    # and exponent 0 does too: the two equations are the same one
    d = bytes(size)
    with pytest.raises(RepairError, match="singular"):
        par2rec.Repair(size, n, [2, 3], [(0, d), (21845, d)])
    with pytest.raises(RepairError):
        par2rec.Repair(size, n, [2, 2], blocks)
    with pytest.raises(RepairError):
        par2rec.Repair(size, n, [n], blocks)
    with pytest.raises(RepairError):
        par2rec.Repair(size, n, [0], [(0, d[:-4])])
    r = par2rec.Repair(size, n, [0], blocks)
    with pytest.raises(RepairError, match="not a present"):
        r.feed(0, slices[0])
    r.feed(1, slices[1])
    with pytest.raises(RepairError, match="twice"):
        r.feed(1, slices[1])
    with pytest.raises(RepairError, match="longer"):
        r.feed(2, slices[2] + b"\0")
    with pytest.raises(RepairError, match="7 present slices not fed"):
        r.result()
