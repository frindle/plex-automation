"""avaudio: an AVI's audio kept as hashes and rebuilt from another release. Pure Python: ffmpeg is answered by a stub."""
import array
import hashlib
import math
import operator
import os
import struct
import subprocess
import types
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


def make_av(path, vch, keys, auds, split=0, until=None):
    """an AVI: video stream 0, audio streams 1.. (wfx, ssize, scale, rate, payloads), idx1 in file order. split > 0: the
    audio of each stream is re-cut into chunks of that many bytes (frames straddle chunks); until: the video chunk after
    which no audio follows (the sound ends early)"""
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
            while nxt[s] * len(vch) < (i + 1) * len(pl) and (until is None or i < until):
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
    monkeypatch.setattr(aa, "_donor_streams", lambda r: [(0, "mp3", 2, "eng", False)])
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
    monkeypatch.setattr(aa, "_donor_streams", lambda r: [(0, "mp3", 2, "eng", False)])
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
    monkeypatch.setattr(aa, "_donor_streams", lambda r: [(0, "mp3", 2, "eng", False)])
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
    monkeypatch.setattr(aa, "_donor_streams", lambda r: [(0, "pcm_s16le", 2, "", False)])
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


# ---------------------------------------------------------------- every kind with real audio (ffmpeg encodes AUDIO only, never video)

def ff(*args, inp=None):
    r = subprocess.run(["nice", "-n", "19", "ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-threads", "1", *args],
                       input=inp, capture_output=True, timeout=120)
    assert r.returncode == 0, r.stderr[-300:]
    return r.stdout, r.stderr


def tone(path, freq, sr, secs=6):
    """a donor: a sine as a 16-bit WAV file"""
    ff("-f", "lavfi", "-i", "sine=f=%d:r=%d:d=%d" % (freq, sr, secs), "-c:a", "pcm_s16le", "-y", str(path))
    return str(path)


def wav_pcm(codec, ch, sr, secs=6, extra=(), freq=440):
    """(the sample bytes, the WAV header) of a sine encoded by ffmpeg"""
    out, _e = ff("-f", "lavfi", "-i", "sine=f=%d:r=%d:d=%d" % (freq, sr, secs), "-ac", str(ch), "-c:a", codec, *extra, "-f", "wav", "-")
    b = aa._wav_data(out)
    return b, out[:len(out) - len(b)]


def decode(raw, codec, ch, sr, extra=()):
    """the s16le samples ffmpeg decodes from raw bytes of a fixed-block codec (stderr is the decode errors)"""
    inp = b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVE" + FMT[codec](ch, sr, *extra) + b"data" + struct.pack("<I", len(raw)) + raw
    out, err = ff("-i", "-", "-f", "s16le", "-", inp=inp)
    assert not err, err
    return out


def fmt_chunk(tag, ch, sr, bits, align, extra=b""):
    body = struct.pack("<HHIIHHH", tag, ch, sr, sr * ch * bits // 8, align, bits, len(extra)) + extra
    return b"fmt " + struct.pack("<I", len(body)) + body


FMT = {
    "pcm_s16le": lambda ch, sr, *_: fmt_chunk(1, ch, sr, 16, ch * 2),
    "pcm_u8": lambda ch, sr, *_: fmt_chunk(1, ch, sr, 8, ch),
    "pcm_s24le": lambda ch, sr, *_: fmt_chunk(1, ch, sr, 24, ch * 3),
    "pcm_alaw": lambda ch, sr, *_: fmt_chunk(6, ch, sr, 8, ch),
    "pcm_mulaw": lambda ch, sr, *_: fmt_chunk(7, ch, sr, 8, ch),
    "adpcm_ima_wav": lambda ch, sr, al: fmt_chunk(0x11, ch, sr, 4, al, struct.pack("<H", (al - 4 * ch) * 2 // ch + 1)),
    "adpcm_ms": lambda ch, sr, al: fmt_chunk(2, ch, sr, 4, al, struct.pack("<H", (al - 7 * ch) * 2 // ch + 2) + struct.pack("<H", 7) + bytes(28)),
}


def snr_db(a, b):
    x, y = array.array("h"), array.array("h")
    x.frombytes(a[:len(a) // 2 * 2])
    y.frombytes(b[:len(b) // 2 * 2])
    n = min(len(x), len(y))
    sig = sum(v * v for v in x[:n]) or 1
    err = sum((p - q) ** 2 for p, q in zip(x[:n], y[:n])) or 1e-9
    return 10 * math.log10(sig / err)


# (kind, ffmpeg encoder, channels, rate, bits, block align, extra encoder args)
FIXED = [
    ("pcm_u8", "pcm_u8", 2, 8000, 8, 2, ()),
    ("pcm_s16", "pcm_s16le", 2, 8000, 16, 4, ()),
    ("pcm_s24", "pcm_s24le", 1, 8000, 24, 3, ()),
    ("alaw", "pcm_alaw", 1, 8000, 8, 1, ()),
    ("ulaw", "pcm_mulaw", 2, 8000, 8, 2, ()),
    ("ima", "adpcm_ima_wav", 1, 8000, 4, 256, ("-block_size", "256")),
    ("ima", "adpcm_ima_wav", 2, 8000, 4, 1024, ("-block_size", "1024")),
    ("msadpcm", "adpcm_ms", 1, 8000, 4, 512, ("-block_size", "512")),
    ("msadpcm", "adpcm_ms", 2, 8000, 4, 1024, ("-block_size", "1024")),
]


def wfx_of(kind, ch, sr, bits, al):
    if kind in ("ima", "msadpcm"):
        return FMT[{"ima": "adpcm_ima_wav", "msadpcm": "adpcm_ms"}[kind]](ch, sr, al)[8:]
    tag = {"alaw": 6, "ulaw": 7}.get(kind, 1)
    return struct.pack("<HHIIHH", tag, ch, sr, sr * ch * bits // 8 if bits >= 8 else sr * ch // 2, al, bits)


@pytest.mark.parametrize("kind,enc,ch,sr,bits,al,extra", FIXED)
def test_fixed_kind_is_rebuilt_from_another_release_to_the_chunk_sizes(tmp_path, kind, enc, ch, sr, bits, al, extra):
    """rung 2 (a fixed-block codec has no unit hashes): the original is one tone, the donor another release's audio; the
    stretch comes back in the original's chunks, every block decodes, and what lies outside the stretch is untouched"""
    vch, keys = video()
    raw, _h = wav_pcm(enc, ch, sr, 6, extra)
    cz = al * max(1, 400 // al)  # a chunk of whole blocks
    raw = raw[:len(raw) // cz * cz]
    pl = [raw[i:i + cz] for i in range(0, len(raw), cz)]
    spb = {"ima": (al - 4 * ch) * 2 // ch + 1, "msadpcm": (al - 7 * ch) * 2 // ch + 2}.get(kind, 1)
    data = make_av(tmp_path / "a.avi", vch, keys, [(wfx_of(kind, ch, sr, bits, al), al, spb, sr, pl)])
    lay, kept, vsp, at, to, holes, tabs = run_keep(tmp_path, data, {kind})
    assert holes and kept.aud[1][:4] == b"AUD1"
    donor = tone(tmp_path / "donor.wav", 440, sr)  # the same pitch, from another release
    (tmp_path / "orig.avi").write_bytes(data)
    rep = {}
    pcs = aa.rebuild(lay, kept, at, to, donor, 0.0, 0.0, rep, str(tmp_path / "orig.avi"))
    assert rep["audio"]["1"] == {"kind": kind, "rung": 2, "bytes": sum(len(b) for _o, b in pcs)}
    out = assemble(data, kept, vsp, at, to, pcs)
    assert len(out) == to - at and all(len(b) % al == 0 for _o, b in pcs)
    # the rebuilt stream: whole blocks that decode without an error, the original's bytes (and samples) after the stretch
    stream = lambda d: b"".join(d[o:o + z] for o, z in zip(*lay.ach[1]))  # noqa: E731
    new, old = stream(data[:at] + out + data[to:]), stream(data)
    assert len(new) == len(old)
    d_new, d_old = decode(new, enc, ch, sr, (al,)), decode(old, enc, ch, sr, (al,))
    cut = sum(z for o, z in zip(*lay.ach[1]) if o < to)  # the first original block after the stretch starts here
    assert new[cut:] == old[cut:] and len(d_new) == len(d_old)
    k = len(d_old) * cut // len(old)
    assert d_new[k:] == d_old[k:]  # it decodes as before: an ADPCM block starts from its own header
    assert snr_db(d_old, d_new) > (15 if kind in ("ima", "msadpcm") else 30)


def test_seam_reach_is_the_audio_stored_inside_the_stretch_past_each_seam(tmp_path):
    vch, keys = video()
    raw, _h = wav_pcm("pcm_s16le", 2, 8000, 6, ())
    pl = [raw[i:i + 400] for i in range(0, len(raw) // 400 * 400, 400)]
    data = make_av(tmp_path / "a.avi", vch, keys, [(wfx_of("pcm_s16", 2, 8000, 16, 4), 4, 1, 8000, pl)])
    lay, kept, _v, at, to, _h2, _t = run_keep(tmp_path, data, {"pcm_s16"})
    o = aa.Orig(lay, 1, kept.klo, kept.khi)
    t0, t1 = o.time(o.at(at)) + 1.5, o.time(o.at(to)) + 1.5
    ra, rb = aa.seam_reach(lay, kept, at, to, 1.5, t0 + 0.3, t1 - 0.2)
    assert ra == pytest.approx(0.3) and rb == pytest.approx(0.2)


def test_adpcm_and_pcm_the_encoder_cannot_make_stay_local(tmp_path):
    vch, keys = video()
    for kind, ch, al in (("ima", 6, 2048), ("ima", 2, 1000), ("msadpcm", 2, 1000), ("msadpcm", 3, 2048)):
        pl = [bytes(al) * 2] * 60
        wfx = wfx_of(kind, ch, 8000, 4, al)
        data = make_av(tmp_path / "a.avi", vch, keys, [(wfx, al, 1, 8000, pl)])
        lay = av.AviLayout(str(tmp_path / "a.avi"))
        assert aa.keep_plan(lay, 0, len(data), [], {kind}) == ({}, []), (kind, ch, al)
    wfx = wfx_of("ima", 2, 8000, 4, 1024)[:16] + struct.pack("<HH", 2, 999)  # samples per block the block size does not give
    data = make_av(tmp_path / "a.avi", vch, keys, [(wfx, 1024, 1, 8000, [bytes(2048)] * 60)])
    assert aa.keep_plan(av.AviLayout(str(tmp_path / "a.avi")), 0, len(data), [], {"ima"}) == ({}, [])
    wfx = wfx_pcm()  # PCM chunks that split a sample
    data = make_av(tmp_path / "a.avi", vch, keys, [(wfx, 4, 1, 8000, [bytes(802)] * 60)])
    assert aa.keep_plan(av.AviLayout(str(tmp_path / "a.avi")), 0, len(data), [], {"pcm_s16"}) == ({}, [])


def test_fixed_audio_with_no_rate_byte_rate_or_block_size_stays_local(tmp_path):
    vch, keys = video()
    for wfx in (struct.pack("<HHIIHH", 1, 2, 8000, 0, 4, 16), struct.pack("<HHIIHH", 1, 2, 8000, 32000, 0, 16),
                struct.pack("<HHIIHH", 1, 2, 0, 32000, 4, 16)):  # each is a divisor later
        data = make_av(tmp_path / "a.avi", vch, keys, [(wfx, 4, 1, 8000, [bytes(800)] * 60)])
        assert aa.keep_plan(av.AviLayout(str(tmp_path / "a.avi")), 0, len(data), [], {"pcm_s16"}) == ({}, [])


def test_the_lab_turns_kinds_on_by_environment():
    code = "from tiering.offload import avaudio as a; print(sorted(a.PROVEN))"
    env = {k: v for k, v in os.environ.items() if k != "TIERING_AVI_AUDIO"}
    root = os.path.join(HERE, "..", "..", "..")
    run = lambda e: subprocess.run([sys.executable, "-c", code], env=e, cwd=root, capture_output=True, text=True).stdout.strip()  # noqa: E731
    assert run(env) == "['ac3', 'alaw', 'ima', 'mp2', 'mp3', 'msadpcm', 'pcm_s16', 'pcm_s24', 'pcm_u8', 'ulaw']"  # 32-bit and float PCM: no lab yet
    assert run({**env, "TIERING_AVI_AUDIO": "mp3,ac3,mp2,ima,dts,junk"}) == "['ac3', 'ima', 'mp2', 'mp3']"


CHIRP = "aevalsrc=0.5*sin(2*PI*(300*t+100*t*t)):s=%d:d=%d"  # a sweep never repeats, so a timing offset shows as a lag


def chirp_wav(path, sr, secs):
    ff("-f", "lavfi", "-i", CHIRP % (sr, secs), "-c:a", "pcm_s16le", "-y", str(path))
    return str(path)


def best_lag(a, b, ch, reach=1500, win=3000):
    """(lag in samples, SNR in dB there) of the first channel of s16le b against a, over a window in the middle of a"""
    x, y = array.array("h"), array.array("h")
    x.frombytes(a[:len(a) // 2 * 2])
    y.frombytes(b[:len(b) // 2 * 2])
    x, y = x[::ch], y[::ch]
    m = len(x) // 2 - win // 2
    seg = x[m:m + win]
    best = max(range(-reach, reach + 1), key=lambda g: sum(map(operator.mul, seg, y[m + g:m + g + win])))
    return best, snr_db(x[m:m + win].tobytes(), y[m + best:m + best + win].tobytes())


def mp2_frames(sr, ch, br, secs=6, freq=440):
    out, _e = ff("-f", "lavfi", "-i", CHIRP % (sr, secs), "-ac", str(ch), "-c:a", "mp2", "-b:a", "%dk" % br, "-f", "mp2", "-")
    _h, units, _t = aa.split("mp2", out)
    return [out[u[0]:u[0] + u[1]] for u in units]


def wfx_mp2(ch, sr, br):
    return struct.pack("<HHIIHHH", 0x50, ch, sr, br * 125, 1, 0, 22) + bytes(22)


MP2 = [(44100, 2, 128), (48000, 2, 192), (44100, 1, 64), (24000, 1, 32)]


@pytest.mark.parametrize("sr,ch,br", MP2)
@pytest.mark.parametrize("split", [0, 300])
def test_mp2_rung_1_copies_the_donors_identical_frames(tmp_path, sr, ch, br, split):
    vch, keys = video()
    fr = mp2_frames(sr, ch, br)
    data = make_av(tmp_path / "a.avi", vch, keys, [(wfx_mp2(ch, sr, br), 0, 1152, sr, fr)], split)
    lay, kept, vsp, at, to, holes, _t = run_keep(tmp_path, data, {"mp2"}, split)
    assert holes
    donor = tmp_path / "same.mp2"
    donor.write_bytes(b"".join(fr))
    rep = {}
    pcs = aa.rebuild(lay, kept, at, to, str(donor), 0.0, 0.0, rep)
    assert rep["audio"]["1"]["rung"] == 1
    assert assemble(data, kept, vsp, at, to, pcs) == data[at:to]


@pytest.mark.parametrize("sr,ch,br", MP2)
@pytest.mark.parametrize("split", [0, 300])
def test_mp2_rung_2_makes_frames_of_the_originals_sizes_that_decode_in_place(tmp_path, sr, ch, br, split):
    vch, keys = video()
    fr = mp2_frames(sr, ch, br, 8, 440)
    data = make_av(tmp_path / "a.avi", vch, keys, [(wfx_mp2(ch, sr, br), 0, 1152, sr, fr)], split)
    lay, kept, vsp, at, to, holes, _t = run_keep(tmp_path, data, {"mp2"}, split)
    assert holes and kept.aud[1][:4] == b"AUD1"
    donor = chirp_wav(tmp_path / "donor.wav", sr, 9)  # another release: PCM, so no frame is the original's
    rep = {}
    # the offset is the one a line-up of the two decodes finds: the original's decode has the MP2 chain's 481 samples of
    # delay, the PCM donor none (at 0.0 a delay of 0 passed here and every real stretch played 10 ms late)
    pcs = aa.rebuild(lay, kept, at, to, donor, -481 / sr, 0.0, rep)
    assert rep["audio"]["1"]["rung"] == 2
    out = assemble(data, kept, vsp, at, to, pcs)
    assert len(out) == to - at
    full = data[:at] + out + data[to:]
    stream = lambda d: b"".join(d[o:o + z] for o, z in zip(*lay.ach[1]))  # noqa: E731
    new, old = stream(full), stream(data)
    _h, u_new, _t1 = aa.split("mp2", new)
    _h, u_old, _t2 = aa.split("mp2", old)
    bad = [k for k, (x, y) in enumerate(zip(u_new, u_old)) if x[1] != y[1] or x[0] != y[0]][:3]
    assert not bad and len(u_new) == len(u_old), (bad, len(u_new), len(u_old), [(u_new[k], u_old[k]) for k in bad])
    # no decode error anywhere, and the audio is the same tone with the same timing across the stretch
    pcm_new, err = ff("-f", "mp3", "-i", "-", "-f", "s16le", "-", inp=new)
    pcm_old, _e = ff("-f", "mp3", "-i", "-", "-f", "s16le", "-", inp=old)
    assert not err and len(pcm_new) == len(pcm_old)
    # decoded in the middle of the stretch (both are channels interleaved: mono is one) the same sweep, to the sample
    lag, snr = best_lag(pcm_old, pcm_new, ch)
    assert abs(lag) <= 2 and snr > 10, (sr, ch, br, lag, snr)


def test_mp2_with_frame_sizes_no_encoder_makes_stays_local(tmp_path):
    vch, keys = video()
    fr = mp2_frames(44100, 2, 128, 8)
    fr = [f + b"\0" if i % 5 == 0 else f for i, f in enumerate(fr)]  # padding that follows no encoder's pattern
    wfx = wfx_mp2(2, 44100, 128)
    data = make_av(tmp_path / "a.avi", vch, keys, [(wfx, 0, 1152, 44100, [f for f in fr])])
    lay = av.AviLayout(str(tmp_path / "a.avi"))
    assert aa.keep_plan(lay, 0, len(data), [], {"mp2"}) == ({}, [])


@pytest.mark.parametrize("kind,sr,br,fb", [("mp2", 44100, 128, 1500), ("mp2", 22050, 64, 1500), ("mp2", 48000, 192, 1500), ("ac3", 44100, 192, 1500)])
def test_framed_padding_phase_far_into_a_stream_is_found_and_rebuilt(tmp_path, kind, sr, br, fb):
    # a 44.1 kHz mp2 stream's padding pattern repeats only every 16384 frames: a stretch past frame ~1445 has a phase a short encode never shows
    wav = tmp_path / "d.wav"
    ff("-f", "lavfi", "-i", "sine=f=440:r=%d:d=90" % sr, "-ac", "2", str(wav))
    data, _e = ff("-i", str(wav), "-c:a", kind, "-b:a", "%dk" % br, "-f", kind, "-")
    fr = aa._frames(kind, data)
    sizes = [len(f) for f in fr[fb:fb + 60]]
    assert len(fr) > fb + 60
    if kind == "mp2":
        assert aa._mp2_fits(fr[fb][:16], sizes)
    out = aa.encode_framed(kind, str(wav), 0, fb * aa._SPF[kind] / sr, sizes, fr[fb][:16], 2)
    assert [len(f) for f in out] == sizes


def test_phase_finds_the_far_phase_and_none_for_foreign_padding():
    a = aa._pads("mp2", 44100, 128, 24000, None)
    base, pads = a[0], a[1]
    sizes = [base + p for p in pads[17000:19000]]
    j = aa._phase("mp2", 44100, 128, sizes, 4)  # any phase giving the same 2000 sizes will do, not only 17000 % 16384
    assert j is not None and bytes(z - base for z in sizes) == pads[j:j + 2000]
    assert aa._phase("mp2", 44100, 128, [base + (i % 5 == 0) for i in range(100)], 4) is None


@pytest.mark.parametrize("shift", [37, -23])
def test_a_donor_of_the_same_sound_off_by_part_of_a_millisecond_is_lined_up_to_the_byte(tmp_path, shift):
    """the offset is found to 1 ms and a Matroska donor's times are whole ms; the original's samples before the stretch
    put the donor's start on the very sample, so a donor of the same sound gives the stretch back byte for byte"""
    sr, ch = 44100, 2
    raw, _h = wav_pcm("pcm_s16le", ch, sr, 4)
    noise, _e = ff("-f", "lavfi", "-i", "anoisesrc=r=%d:d=4:seed=7:a=0.3" % sr, "-ac", "2", "-c:a", "pcm_s16le", "-f", "s16le", "-")
    raw = bytes(a ^ (b & 0x0F) for a, b in zip(raw, noise))  # a sound with no period the search could slip by
    raw = raw[:len(raw) // 400 * 400]
    vch, keys = video()
    data = make_av(tmp_path / "a.avi", vch, keys, [(wfx_of("pcm_s16", ch, sr, 16, 4), 4, 1, sr, [raw[i:i + 400] for i in range(0, len(raw), 400)])])
    lay, kept, vsp, at, to, holes, _t = run_keep(tmp_path, data, {"pcm_s16"})
    assert holes
    (tmp_path / "orig.avi").write_bytes(data)
    body = noise[:shift * 4] + raw if shift > 0 else raw[-shift * 4:]  # the donor's sound starts `shift` samples late (early)
    donor = tmp_path / "donor.wav"
    donor.write_bytes(b"RIFF" + struct.pack("<I", 36 + len(body)) + b"WAVE" + FMT["pcm_s16le"](ch, sr) + b"data" + struct.pack("<I", len(body)) + body)
    rep = {}
    pcs = aa.rebuild(lay, kept, at, to, str(donor), 0.0, 0.0, rep, str(tmp_path / "orig.avi"))
    assert rep["audio"]["1"]["rung"] == 2
    assert assemble(data, kept, vsp, at, to, pcs) == data[at:to]
    pcs = aa.rebuild(lay, kept, at, to, str(donor), 0.0, 0.0, {})  # without the original's edge the shift stays
    assert assemble(data, kept, vsp, at, to, pcs) != data[at:to]


@pytest.mark.parametrize("kind, want", [("mp2", True), ("pcm_s16", True), ("alaw", True), ("ulaw", True), ("ima", True), ("msadpcm", True),
                                        ("mp3", False), ("ac3", False), ("pcm_f32", False)])
def test_level_tells_donor_level_whether_the_encoder_takes_integer_samples(monkeypatch, kind, want):
    seen = {}
    monkeypatch.setattr(sx, "donor_level", lambda *a, **k: seen.update(k) or (None, None))
    o = types.SimpleNamespace(n=1, lay=types.SimpleNamespace(tracks={1: {"type": 2}}))
    aa._level((1.0, 2.0, 100.0), "o", "d", 0.0, o, 0, 2, [(0, "ac3", 8, "eng")], {}, kind)
    assert seen["int_enc"] is want


# ---------------------------------------------------------------- the sound ends before the stretch does

def test_mp3_that_ends_inside_the_stretch_is_made_as_far_as_it_goes_and_raises_nothing(tmp_path, monkeypatch):
    vch, keys = video()
    fr = mp3_stream(200)
    data = make_av(tmp_path / "a.avi", vch, keys, [(wfx_mp3(), 0, 1152, 44100, fr)], until=20)
    lay, kept, vsp, at, to, holes, _t = run_keep(tmp_path, data, {"mp3"})
    assert holes and lay.ach[1][0][-1] < to
    raw = b"".join(fr)
    donor = {u[3]: raw[u[0]:u[0] + u[1]] for u in aa.split("mp3", raw)[1]}
    monkeypatch.setattr(aa, "_donor_streams", lambda r: [(0, "mp3", 2, "eng", False)])
    monkeypatch.setattr(aa, "_copy_units", lambda *a: donor)
    pcs = aa.rebuild(lay, kept, at, to, "donor", 0.0, 0.0, {})
    assert pcs and assemble(data, kept, vsp, at, to, pcs) == data[at:to]


def test_pcm_whose_sound_ends_before_the_stretch_or_never_reaches_it_raises_nothing(tmp_path, monkeypatch):
    vch, keys = video()
    pl = [bytes((i * 3 + j) & 0xFF for j in range(800)) for i in range(120)]
    monkeypatch.setattr(aa, "_donor_streams", lambda r: [(0, "pcm_s16le", 2, "", False)])
    monkeypatch.setattr(aa, "_ff", lambda args, secs=300: b"RIFF\xff\xff\xff\xffWAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 2, 8000, 32000, 4, 16)
                        + b"data\xff\xff\xff\xff" + bytes(96000))
    for until in (20, 5):  # inside the stretch, and before it
        p = tmp_path / ("u%d" % until)
        p.mkdir()
        data = make_av(p / "a.avi", vch, keys, [(wfx_pcm(), 4, 1, 8000, pl)], until=until)
        lay, kept, vsp, at, to, holes, _t = run_keep(p, data, {"pcm_s16"})
        pcs = aa.rebuild(lay, kept, at, to, "donor", 0.0, 0.0, {})
        assert all(at <= o < to for o, _d in pcs) and bool(pcs) == (until == 20)


def test_the_film_sound_beats_a_commentary_with_our_channel_count(monkeypatch):
    snd = lambda ch, title: {"codec_type": "audio", "codec_name": "ac3", "channels": ch, "tags": {"language": "eng", "title": title}}  # noqa: E731
    donor = [snd(6, "Surround"), snd(2, "Commentary")]
    monkeypatch.setattr(sx, "ffprobe_json", lambda *a: {"streams": donor})
    assert aa._pick(aa._donor_streams("donor"), 2) == 0
    del donor[0]
    assert aa._pick(aa._donor_streams("donor"), 2) == 0  # the only one there: sound beats silence
