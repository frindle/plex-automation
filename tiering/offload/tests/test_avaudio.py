"""avaudio: an AVI's audio kept as hashes and rebuilt from another release. Pure Python: ffmpeg is answered by a stub."""
import hashlib
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))

import pytest  # noqa: E402
from test_avistitch import chunk, gop  # noqa: E402
from tiering.offload import avaudio as aa  # noqa: E402
from tiering.offload import avistitch as av  # noqa: E402
from tiering.offload import stitch as sx  # noqa: E402
from tiering.offload import subkeep  # noqa: E402


def mp3f(k, mdb, pad=0, p23=(300, 300, 300, 300), crc=False):
    """an MPEG-1 layer III 128 kbit/s 44.1 kHz stereo frame (417 or 418 bytes) with the given side information"""
    size = 417 + pad
    h = bytes([0xFF, 0xFA if crc else 0xFB, 0x90 | pad << 1, 0x00])
    bits = format(mdb, "09b") + "000" + "00000000"
    for v in p23:
        bits += format(v, "012b") + "0" * 47
    side = int(bits.ljust(256, "0"), 2).to_bytes(32, "big")
    body = h + (b"\x00\x00" if crc else b"") + side
    return body + bytes((k * 7 + i) & 0xFE for i in range(size - len(body)))


def mp3_stream(n):
    return [mp3f(k, 0 if k % 7 == 0 else 100 + k % 50, pad=int(k % 3 == 0)) for k in range(n)]


def wfx_mp3():
    return struct.pack("<HHIIHHH", 0x55, 2, 44100, 16000, 1, 0, 12) + bytes(12)


def wfx_pcm(ch=2, bits=16, sr=8000):
    return struct.pack("<HHIIHH", 1, ch, sr, sr * ch * bits // 8, ch * bits // 8, bits)


def make_av(path, vch, keys, auds, split=0):
    """an AVI: video stream 0, audio streams 1.. (wfx, ssize, scale, rate, payloads), idx1 in file order. split > 0: the
    audio of each stream is re-cut into chunks of that many bytes (frames straddle chunks)"""
    strls = [b"strl" + chunk(b"strh", b"vids" + b"XVID" + struct.pack("<IHHIIIIIIII", 0, 0, 0, 0, 1, 25, 0, len(vch), 0, 0, 0) + b"\x00" * 8)
             + chunk(b"strf", struct.pack("<IiiHH4sIiiII", 40, 64, 48, 1, 24, b"XVID", 0, 0, 0, 0, 0))]
    streams = []
    for wfx, ssize, sc, rt, pl in auds:
        if split:
            raw = b"".join(pl)
            pl = [raw[i:i + split] for i in range(0, len(raw), split)]
        streams.append(pl)
        strls.append(b"strl" + chunk(b"strh", b"auds" + bytes(4) + struct.pack("<IHHIIIIIIII", 0, 0, 0, 0, sc, rt, 0, len(pl), 0, 0, ssize)
                                     + b"\x00" * 8) + chunk(b"strf", wfx))
    hdrl = b"hdrl" + chunk(b"avih", b"\x00" * 56) + b"".join(chunk(b"LIST", s) for s in strls)
    body, ents, pos = b"", [], 4
    nxt = [0] * len(streams)

    def put(cid, data, key):
        nonlocal body, pos
        ents.append((cid, 0x10 if key else 0, pos, len(data)))
        c = chunk(cid, data)
        body += c
        pos += len(c)
    for i, p in enumerate(vch):
        put(b"00dc", p, keys[i])
        for s, pl in enumerate(streams):
            while nxt[s] * len(vch) < (i + 1) * len(pl):
                put(b"%02dwb" % (s + 1), pl[nxt[s]], 1)
                nxt[s] += 1
    idx = b"".join(struct.pack("<4sIII", *e) for e in ents)
    full = b"AVI " + chunk(b"LIST", hdrl) + chunk(b"LIST", b"movi" + body) + chunk(b"idx1", idx)
    data = b"RIFF" + struct.pack("<I", len(full)) + full
    with open(path, "wb") as f:
        f.write(data)
    return data


def video(n=40):
    g = gop()
    return [g[0] if i % 10 == 0 else g[1] for i in range(n)], [int(i % 10 == 0) for i in range(n)]


def run_keep(tmp_path, data, kinds, split=0):
    """(layout, Kept, [video spans], at, to) after an offload of everything between the first and last keyframe"""
    p = tmp_path / "a.avi"
    lay = av.AviLayout(str(p))
    lo, hi = lay.offs[0] - 8, lay.offs[39] + lay.sizes[39] + 1
    cuts = [lay.offs[s] for s in lay.sync]
    tabs, holes = aa.keep_plan(lay, lo, hi, cuts + [lo, hi], kinds)
    vsp = list(zip(lay.offs, lay.sizes))
    tap = subkeep.KeepTap(lo, hi, sorted(vsp + holes), str(tmp_path / "k"), audio=tabs)
    tap.feed(0, data)
    assert "error" not in tap.commit(hashlib.sha256(data).hexdigest())
    kept = subkeep.load(str(tmp_path / "k"), lo, hi)
    return lay, kept, vsp, lay.offs[10], lay.offs[30], holes, tabs


def assemble(data, kept, vsp, at, to, pieces):
    """the original's bytes of [at, to) from what was kept, the video chunks (not under test) and the rebuilt audio"""
    out, p = [], at
    for o, d in sorted(list(vsp) and [(o, data[o:o + z]) for o, z in vsp if at <= o < to] + list(pieces)):
        if o > p:
            out.append(kept.read(p, o))
        out.append(d)
        p = o + len(d)
    if to > p:
        out.append(kept.read(p, to))
    return b"".join(out)


# ---------------------------------------------------------------- units

def test_split_mp3_finds_head_flags_and_rejects_garbage():
    fr = mp3_stream(12)
    junk = bytes(100)  # the end of a frame from before
    head, units, total = aa.split("mp3", junk + b"".join(fr))
    assert head == 100 and total == 100 + sum(map(len, fr))
    assert [u[1] for u in units] == [len(f) for f in fr] and [u[2] for u in units] == [int(k % 7 == 0) for k in range(12)]
    assert units[3][3] == aa.h8(fr[3])
    bad = b"".join(fr[:3]) + b"\x12\x34" + b"".join(fr[3:])
    with pytest.raises(ValueError):
        aa.split("mp3", bad)


def test_split_in_pieces_equals_whole():
    raw = b"".join(mp3_stream(9))
    sp = aa.Splitter("mp3")
    for i in range(0, len(raw), 77):
        sp.add(raw[i:i + 77])
    assert sp.units == aa.split("mp3", raw)[1]


def ac3f(fs, code, n=0):
    words = {0: 2 * aa._AC3_BR[code >> 1], 2: 3 * aa._AC3_BR[code >> 1]}.get(fs) or aa._AC3_BR[code >> 1] * 1536000 // 705600 + (code & 1)
    return b"\x0b\x77\x00\x00" + bytes([fs << 6 | code, 8 << 3]) + bytes([(7 << 5) | 0x10, 0xC0]) + bytes(words * 2 - 8)


def test_ac3_and_dts_sizes():
    assert aa._ac3(ac3f(0, 28), 0) == (1536, 1)  # 384 kbit/s, 48 kHz
    assert aa._ac3(ac3f(1, 28), 0)[0] == 1670 and aa._ac3(ac3f(1, 29), 0)[0] == 1672  # the 44.1 kHz pair
    assert aa._ac3(ac3f(2, 12), 0) == (576, 1)
    assert aa._ac3(b"\x0b\x77\x00\x00\xc0\x40", 0) is None
    d = b"\x7f\xfe\x80\x01" + ((1023 << 4) | 0x10000000).to_bytes(4, "big")
    assert aa._dts(d, 0) == (1024, 1)


def test_gate_keeps_unproven_kinds_on_disk(tmp_path):
    vch, keys = video()
    data = make_av(tmp_path / "a.avi", vch, keys, [(wfx_mp3(), 0, 1152, 44100, mp3_stream(200))])
    lay = av.AviLayout(str(tmp_path / "a.avi"))
    assert aa.keep_plan(lay, 0, len(data), [], frozenset({"ac3"})) == ({}, [])
    assert aa.keep_plan(lay, 0, len(data), [])[1]  # MP3 is proven


# ---------------------------------------------------------------- the offload and rung 1

@pytest.mark.parametrize("split", [0, 300])
def test_keep_then_donor_copy_is_byte_identical(tmp_path, monkeypatch, split):
    vch, keys = video()
    fr = mp3_stream(200)
    data = make_av(tmp_path / "a.avi", vch, keys, [(wfx_mp3(), 0, 1152, 44100, fr)], split)
    lay, kept, vsp, at, to, holes, tabs = run_keep(tmp_path, data, {"mp3"})
    assert set(kept.aud) == {1} and holes
    kb = os.path.getsize(tmp_path / "k")
    assert kb < 0.15 * len(data)  # hashes and the guard bytes only
    with pytest.raises(ValueError):
        kept.read(holes[len(holes) // 2][0], holes[len(holes) // 2][0] + 4)
    donor = {u[3]: b"" for u in aa.split("mp3", b"".join(fr))[1]}
    raw = b"".join(fr)
    donor = {u[3]: raw[u[0]:u[0] + u[1]] for u in aa.split("mp3", raw)[1]}
    monkeypatch.setattr(aa, "_donor_streams", lambda r: [(0, "mp3", 2, "eng")])
    monkeypatch.setattr(aa, "_copy_units", lambda *a: donor)
    rep = {}
    pcs = aa.rebuild(lay, kept, at, to, "donor", 0.0, 0.0, rep)
    assert rep["audio"]["1"]["rung"] == 1 and pcs
    assert assemble(data, kept, vsp, at, to, pcs) == data[at:to]


@pytest.mark.parametrize("split", [300, 1000])
def test_mp3_with_every_frame_reading_back_keeps_only_the_bytes_the_next_frames_read(tmp_path, monkeypatch, split):
    vch, keys = video()
    fr = [mp3f(k, 100 + k % 50, pad=int(k % 3 == 0)) for k in range(200)]
    data = make_av(tmp_path / "a.avi", vch, keys, [(wfx_mp3(), 0, 1152, 44100, fr)], split)
    lay, kept, vsp, at, to, holes, _t = run_keep(tmp_path, data, {"mp3"})
    assert holes and os.path.getsize(tmp_path / "k") < 0.25 * len(data)
    raw = b"".join(fr)
    donor = {u[3]: raw[u[0]:u[0] + u[1]] for u in aa.split("mp3", raw)[1]}
    monkeypatch.setattr(aa, "_donor_streams", lambda r: [(0, "mp3", 2, "eng")])
    monkeypatch.setattr(aa, "_copy_units", lambda *a: donor)
    pcs = aa.rebuild(lay, kept, at, to, "donor", 0.0, 0.0, {})
    assert assemble(data, kept, vsp, at, to, pcs) == data[at:to]


def test_mp3_frame_leaves_the_tail_and_falls_back_to_a_silent_frame():
    enc = mp3f(0, 0, p23=(500, 0, 500, 0))
    f = aa.mp3_frame(enc, 417, 9, 0, 1, 100)
    assert len(f) == 417 and f[-100:] == bytes(100) and aa.mp3_frame(enc, 417, 9, 0, 1, 350) is None
    s = aa.mp3_frame(enc, 417, 9, 0, 1, 350, True)
    assert len(s) == 417 and aa._mpa(s, 0) == (417, 1) and not any(s[4:])


def test_mp3_whose_next_frame_reads_back_past_the_one_before_stays_on_disk(tmp_path):
    vch, keys = video()
    fr = [mp3f(k, 400) for k in range(200)]  # 400 bytes back, where a frame holds 381
    data = make_av(tmp_path / "a.avi", vch, keys, [(wfx_mp3(), 0, 1152, 44100, fr)], 300)
    _lay, _kept, _vsp, _at, _to, holes, tabs = run_keep(tmp_path, data, {"mp3"})
    assert not holes and not tabs


# ---------------------------------------------------------------- rung 2

def fake_mp3_encoder(monkeypatch, log):
    """an encoder without a bit reservoir: 417/418-byte frames whose data takes 13 bytes"""
    def ff(args, secs=300):
        log.append(args)
        br = int(args[args.index("-b:a") + 1][:-1])
        assert "-reservoir" in args and args[args.index("-reservoir") + 1] == "0" and "-vn" in args and "-map" in args
        n = 400
        return b"".join(mp3f(k, 0, pad=int(k % 2), p23=(25, 25, 25, 25)) for k in range(n)) if br == 128 else b""
    monkeypatch.setattr(aa, "_ff", ff)


@pytest.mark.parametrize("split", [0, 300])
def test_mp3_encode_refits_into_the_originals_frames(tmp_path, monkeypatch, split):
    vch, keys = video()
    fr = mp3_stream(200)
    data = make_av(tmp_path / "a.avi", vch, keys, [(wfx_mp3(), 0, 1152, 44100, fr)], split)
    lay, kept, vsp, at, to, _h, _t = run_keep(tmp_path, data, {"mp3"})
    monkeypatch.setattr(aa, "_donor_streams", lambda r: [(0, "mp3", 2, "eng")])
    monkeypatch.setattr(aa, "_copy_units", lambda *a: {})
    log = []
    fake_mp3_encoder(monkeypatch, log)
    rep = {}
    pcs = aa.rebuild(lay, kept, at, to, "donor", 1.5, 0.0, rep)
    assert rep["audio"]["1"]["rung"] == 2 and len(log) == 1
    got = bytearray(data)
    for o, d in pcs:
        got[o:o + len(d)] = d
    assert len(got) == len(data) and got != data
    p = tmp_path / "b.avi"
    p.write_bytes(bytes(got))
    new = av.AviLayout(str(p))
    offs, sizes = new.ach[1]
    raw = b"".join(bytes(got[o:o + z]) for o, z in zip(offs, sizes))
    _h, units, _t = aa.split("mp3", raw)
    assert [u[1] for u in units] == [u[1] for u in aa.split("mp3", b"".join(fr))[1]]  # the original's frame sizes, a clean chain
    assert all(f[:2] == b"\xff\xfb" for f in (raw[u[0]:u[0] + 2] for u in units))


def test_mp3_frame_refit_header_crc_and_fit():
    enc = mp3f(1, 0, pad=0, p23=(25, 25, 25, 25))
    out = aa.mp3_frame(enc, 418, 9, 1, 1)
    assert len(out) == 418 and out[2] == 0x90 | 2 and out[:2] == enc[:2] and out[36:36 + 4] == enc[36:40]
    c = aa.mp3_frame(enc, 418, 9, 1, 0)  # a CRC protected original
    assert len(c) == 418 and c[1] & 1 == 0 and struct.unpack(">H", c[4:6])[0] == aa._crc16(bytes(c[2:4]) + c[6:38])
    big = mp3f(1, 0, p23=(1500, 1500, 1500, 1500))  # 6000 bits = 750 bytes: no 417-byte frame holds it
    assert aa.mp3_frame(big, 417, 9, 0, 1) is None
    with pytest.raises(sx.ToolError):
        aa.mp3_frame(mp3f(1, 5), 417, 9, 0, 1)


def test_ac3_encode_fits_or_refuses(monkeypatch):
    first = ac3f(0, 28)[:16]
    sizes = [1536] * 30
    fr = b"".join(ac3f(0, 28) for _ in range(40))
    monkeypatch.setattr(aa, "_ff", lambda args, secs=300: fr)
    out = aa.encode_framed("ac3", "donor", 0, 10.0, sizes, first, 6)
    assert [len(f) for f in out] == sizes
    with pytest.raises(sx.Unsupported):
        aa.encode_framed("ac3", "donor", 0, 10.0, [1536] * 29 + [1538], first, 6)
    monkeypatch.setattr(aa, "_ff", lambda args, secs=300: fr[:3000])
    with pytest.raises(sx.ToolError):
        aa.encode_framed("ac3", "donor", 0, 10.0, sizes, first, 6)


def test_pcm_is_rebuilt_to_the_byte(tmp_path, monkeypatch):
    vch, keys = video()
    wfx = wfx_pcm()
    pl = [bytes((i * 3 + j) & 0xFF for j in range(800)) for i in range(120)]
    data = make_av(tmp_path / "a.avi", vch, keys, [(wfx, 4, 1, 8000, pl)])
    lay, kept, vsp, at, to, holes, _t = run_keep(tmp_path, data, {"pcm_s16"})
    assert holes and kept.aud[1][:4] == b"AUD1"
    mid = []
    monkeypatch.setattr(aa, "_donor_streams", lambda r: [(0, "pcm_s16le", 2, "")])
    orig = data

    def ff(args, secs=300):
        mid.append(args)
        n = lay.ach[1][1]
        # the donor's audio is the original's: hand back the bytes of the stretch as a WAV
        raw = b"".join(orig[o:o + z] for o, z in zip(*lay.ach[1]) if at <= o < to)
        return b"RIFF\xff\xff\xff\xffWAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 2, 8000, 32000, 4, 16) + b"data\xff\xff\xff\xff" + raw + bytes(len(n))
    monkeypatch.setattr(aa, "_ff", ff)
    pcs = aa.rebuild(lay, kept, at, to, "donor", 0.0, 0.0, {})
    assert assemble(data, kept, vsp, at, to, pcs) == data[at:to]
    assert mid and "-c:a" in mid[0] and "pcm_s16le" in mid[0] and "-vn" in mid[0]


def test_tables_are_small():
    fr = mp3_stream(100)
    head, units, total = aa.split("mp3", b"".join(fr))
    raw = aa._TH.pack(b"AUD1", b"mp3", fr[0][:16], head, total, len(units), 0) + b"".join(aa._TU.pack(u[1], u[2], u[3]) for u in units)
    assert len(raw) == aa._TH.size + 11 * len(units)  # 11 bytes a frame: 1.4 MB for an hour of MP3
    k, first, h, t, back, n0 = aa.read_table(raw)
    assert (k, h, t) == ("mp3", 0, total) and back == units
