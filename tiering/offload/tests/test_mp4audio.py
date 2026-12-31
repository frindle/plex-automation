import io
import math
import shutil
import struct
import subprocess
import tempfile
import types

import pytest

from tiering.offload import mp4audio as ma


def _bits(b):
    return "".join(format(x, "08b") for x in b)


def _aac(nbits):
    """a toy raw_data_block: nbits of payload ending in the END element, zero padded"""
    body = ("10" * nbits)[:nbits]
    s = body + "111"
    s += "0" * (-len(s) % 8)
    return bytes(int(s[i:i + 8], 2) for i in range(0, len(s), 8))


def _walk(frame):
    return _bits(frame).rstrip("0")


@pytest.mark.parametrize("nbits", [5, 8, 13, 21, 64, 101])
def test_aac_pad_lands_on_every_size_and_keeps_end_last(nbits):
    f = _aac(nbits)
    for size in range(len(f), len(f) + 700, 1):
        g = ma.pad_aac(f, size)
        assert g is not None and len(g) == size
        e = _walk(g)
        assert e.endswith("111")
        # the original's own bits come first, unchanged
        assert _bits(g).startswith(_bits(f)[:nbits])


def test_aac_pad_reaches_the_biggest_slot_of_a_multichannel_track():
    f = _aac(101)  # a silent frame is this small; a 7.1 slot can be 6144 bytes
    for size in [*range(len(f) + 1630, len(f) + 1660), *range(len(f) + 1660, 6200, 97), 6144, 6145]:
        g = ma.pad_aac(f, size)
        assert g is not None and len(g) == size and _walk(g).endswith("111") and _bits(g).startswith(_bits(f)[:101])
        s, p = _bits(g), 101  # every element up to END is a FIL the decoder skips
        while s[p:p + 3] == "110":
            cnt = int(s[p + 3:p + 7], 2)
            p += 7 + 8 * cnt if cnt < 15 else 15 + 8 * (14 + int(s[p + 7:p + 15], 2))
        assert s[p:p + 3] == "111" and not int(s[p + 3:] or "0", 2)


def test_aac_pad_is_a_fil_element_the_decoder_skips():
    f = _aac(40)
    g = ma.pad_aac(f, len(f) + 3)
    s = _bits(g)
    p = 40
    assert s[p:p + 3] == "110"  # ID_FIL
    cnt = int(s[p + 3:p + 7], 2)
    assert s[p + 7:p + 11] == "0000"  # EXT_FILL, fill nibble 0
    assert s[p + 7 + 8 * cnt:p + 10 + 8 * cnt] == "111"  # END follows the payload
    assert ma.pad_aac(f, len(f) - 1) is None


def test_aac_pad_with_an_escape_count():
    f = _aac(16)
    g = ma.pad_aac(f, len(f) + 100)
    s = _bits(g)
    assert s[16:19] == "110" and s[19:23] == "1111"  # count 15: an escape byte follows
    cnt = 14 + int(s[23:31], 2)
    assert s[31 + 8 * cnt:34 + 8 * cnt] == "111"


def _opus_parse(p):
    toc = p[0]
    assert toc & 3 == 3
    n = p[1]
    assert n & 0x3F == 1 and not n & 0x80
    if not n & 0x40:
        return toc & 0xFC, p[2:], b""
    i, pad = 2, 0
    while p[i] == 255:
        pad += 254
        i += 1
    pad += p[i]
    i += 1
    return toc & 0xFC, p[i:len(p) - pad], p[len(p) - pad:]


@pytest.mark.parametrize("size", [42, 43, 44, 100, 296, 297, 298, 600, 1275])
def test_opus_pad_makes_a_code_3_packet_of_the_size_with_the_same_frame(size):
    pkt = bytes([0xFC]) + bytes(range(40))
    g = ma.pad_opus(pkt, size)
    assert len(g) == size
    toc, frame, pad = _opus_parse(g)
    assert toc == 0xFC and frame == pkt[1:] and not any(pad)


def test_opus_pad_refuses_a_multi_frame_or_too_big_packet():
    assert ma.pad_opus(bytes([0xFD]) + bytes(10), 40) is None
    assert ma.pad_opus(bytes([0xFC]) + bytes(50), 40) is None
    assert ma.pad_opus(b"\xfc\x01", 2) == b"\xfc\x01"


@pytest.mark.parametrize("toc,local,app,look", [(0xF8, False, "lowdelay", 120), (0xF8, True, "lowdelay", 120), (0x78, False, "audio", 312)])
def test_opus_stretch_runs_the_encoder_in_and_keeps_the_originals_mode(monkeypatch, toc, local, app, look):
    """the encode starts OPUS_PRE packets before the stretch, on the grid of its application's look-ahead, and drops them; an
    original whose frame before the stretch is CELT only (0xF8: fullband, 20 ms) gets CELT-only frames, a hybrid one (0x78)
    libopus's own choice. local: that frame is one punch() left local, a hole in the stub"""
    n = 300
    t = dict(key="opus", ch=2, rate=48000, spf=960, sizes=[240] * n, offs=[1000 + 300 * i for i in range(n)],
             dts=[960 * i for i in range(n)], timescale=48000, spf_ticks=960, clk=0.0, lang="eng")
    runs = []
    monkeypatch.setattr(ma, "_ff", lambda args, tool="ffmpeg", read=False: runs.append(args))
    monkeypatch.setattr(ma, "read_packets", lambda path, s, *a: [(k * 0.02, bytes([toc, k]) + bytes(100)) for k in range(60)])
    monkeypatch.setattr(ma, "_level", lambda S, t, ds, rep: None)
    kept = types.SimpleNamespace(hashes={t["offs"][i]: (240, b"") for i in range(100, 140)}, klo=0, khi=10 ** 9 if local else 0,
                                 read=lambda a, b: bytes([toc]) * (b - a))
    S = types.SimpleNamespace(orig=types.SimpleNamespace(atracks={1: t}, _read=lambda o, k: bytes(k) if local else bytes([toc]) * k),
                              kept=kept, rep={}, donor_audio={1: (0, "flac")}, voff_a=0.0, repl="donor")
    out = ma.rebuild(S, 0, 10 ** 9)
    assert len(runs) == 1 and sorted(out) == t["offs"][100:140]
    a = runs[0]
    assert a[a.index("-application") + 1] == app
    assert ma.OPUS_PRE >= 5  # lab open: 5 packets leave 0.3 dB of an 11 dB step
    assert float(a[a.index("-ss") + 1]) == pytest.approx(2.0 + look / 48000 - 0.02 * ma.OPUS_PRE, abs=1e-4)
    for i in range(40):  # the run-in's packets are dropped: the stretch's first frame is packet OPUS_PRE
        g = out[t["offs"][100 + i]]
        assert len(g) == 240 and _opus_parse(g)[:2] == (toc, bytes([ma.OPUS_PRE + i]) + bytes(100))


def test_opus_silence_fits_the_smallest_slot_and_is_celt():
    """a digital silence's slot is 3 bytes; at the low rate for it libopus's own choice was SILK frames of 6: no rebuild at all"""
    for size in (3, 40, 400):
        f = ma.silence("opus", {"ch": 2, "rate": 48000, "spf": 960}, size)
        assert len(f) == size and f[0] >= 0x80


@pytest.mark.parametrize("app", ["audio", "lowdelay"])
def test_opus_stretch_plays_in_place_and_at_the_level_from_its_first_packet(tmp_path, app):
    """real encodes under a real MP4 track of either application: the stretch lands on the sample, and its first 0.1 s are as
    loud as the original's (they were up to 12 dB off without the run-in)"""
    wav, mp4, new = str(tmp_path / "d.wav"), str(tmp_path / "o.mp4"), str(tmp_path / "n.mp4")
    _ffm("-f", "lavfi", "-i", "anoisesrc=d=9:r=48000:a=0.3:seed=3:c=pink,tremolo=f=0.7:d=0.9", "-ac", "2", wav)
    _ffm("-i", wav, "-vn", "-c:a", "libopus", "-b:a", "64k", "-application", app, "-strict", "-2", mp4)
    pk = ma.sx.ffprobe_json(mp4, "-select_streams", "a:0", "-show_entries", "packet=pos,size")["packets"]
    t = dict(key="opus", ch=2, rate=48000, spf=960, sizes=[int(p["size"]) for p in pk], offs=[int(p["pos"]) for p in pk],
             dts=[960 * i for i in range(len(pk))], timescale=48000, spf_ticks=960, lang="und", ordinal=0)
    lo, hi = 200, 300
    t["clk"] = ma.audio_clock(mp4, t, lo)
    data = bytearray(open(mp4, "rb").read())
    S = types.SimpleNamespace(orig=types.SimpleNamespace(atracks={1: t}, _read=lambda o, n: bytes(data[o:o + n])), rep={}, repl=wav, voff_a=0.0,
                              kept=types.SimpleNamespace(hashes={t["offs"][i]: (t["sizes"][i], b"") for i in range(lo, hi)}, klo=0, khi=0),
                              donor_audio={1: (0, "pcm_s16le")})
    out = ma.rebuild(S, 0, 10 ** 9)
    assert sorted(out) == t["offs"][lo:hi] and S.rep["audio"]["1"]["silent"] == 0
    for o, b in out.items():
        data[o:o + len(b)] = b
    open(new, "wb").write(data)
    x, y = _pcm_of(mp4), _pcm_of(new)
    a = round((t["clk"] + t["dts"][lo] / 48000) * 48000)

    def match(lag, p=a + 9600, n=4800):
        return sum(x[i] * y[i + lag] for i in range(p, p + n))
    assert max(range(-400, 401), key=match) == 0  # the look-ahead is 312 samples or 120: the wrong one is 4 ms off
    for i in range(6):
        w = range(a + 960 * i, a + 960 * (i + 1))
        assert abs(10 * math.log10(sum(y[j] ** 2 for j in w) / sum(x[j] ** 2 for j in w))) < 2.5, i


def test_fit_for_ac3_wants_the_exact_size():
    assert ma.fit("ac3", b"x" * 10, 10) == b"x" * 10 and ma.fit("ac3", b"x" * 10, 11) is None


def test_a_silent_ac3_frame_is_made_at_the_slots_own_bit_rate():
    # 384 kb/s at 48 kHz; both frame sizes of 192 kb/s at 44.1 kHz (the encoder takes the nearest AC-3 rate)
    for ch, rate, size in ((6, 48000, 1536), (2, 44100, 834), (2, 44100, 836)):
        assert len(ma.silence("ac3", dict(ch=ch, rate=rate, spf=1536), size)) == size


def test_entry_info_takes_only_what_can_be_made_again():
    asc = bytes([0x11, 0x90])  # AAC-LC (2), 48 kHz, stereo
    esds = bytes(4) + bytes([3, 25, 0, 1, 0, 4, 17, 0x40, 0x15] + [0] * 11 + [5, 2]) + asc
    assert ma.entry_info(b"mp4a", {b"esds": esds}, 2, 48000)["key"] == "aac"
    he = bytes([0x2B, 0x92])  # type 5: SBR
    assert ma.entry_info(b"mp4a", {b"esds": esds[:-2] + he}, 2, 48000) is None
    assert ma.entry_info(b"mp4a", {b"esds": esds}, 2, 24000) is None  # half rate: SBR may hide
    assert ma.entry_info(b"ac-3", {b"dac3": bytes([0x10, 0x3D, 0xC0])}, 6, 48000)["key"] == "ac3"
    assert ma.entry_info(b"ac-3", {b"dac3": bytes([0x20, 0, 0])}, 6, 48000) is None  # bsid 16: E-AC-3 numbering
    # the stream's own channel count: a muxer may write 2 in the entry for any stream, and frames of another count do not decode
    assert ma.entry_info(b"mp4a", {b"esds": _esds(_asc(2, 3, 6))}, 2, 48000)["ch"] == 6
    assert ma.entry_info(b"mp4a", {b"esds": _esds(_asc(2, 3, 1))}, 2, 48000)["ch"] == 1
    assert ma.entry_info(b"mp4a", {b"esds": _esds(_asc(2, 3, 7))}, 2, 48000)["ch"] == 8
    assert ma.entry_info(b"mp4a", {b"esds": _esds(_asc(2, 3, 0))}, 6, 48000)["ch"] == 6  # a layout of its own: the entry's count
    assert ma.entry_info(b"ac-3", {b"dac3": bytes([0x10, 0x3D, 0xC0])}, 2, 48000)["ch"] == 6  # acmod 7 and the LFE
    assert ma.entry_info(b"ac-3", {b"dac3": bytes([0x10, 0x10, 0x00])}, 6, 48000)["ch"] == 2  # acmod 2
    assert ma.entry_info(b"ac-3", {b"dac3": bytes([0x10])}, 6, 48000) is None  # a cut dac3
    joc = bytes([0x03, 0xC0, 0x20, 0x0F, 0x00, 0x01, 0x00])  # 5.1 (acmod 7, lfe), JOC extension
    assert ma.entry_info(b"ec-3", {b"dec3": joc}, 6, 48000) == dict(key="eac3", ch=6, rate=48000, joc=True, dep=False)
    plain = bytes([0x03, 0xC0, 0x20, 0x0F, 0x00])
    assert ma.entry_info(b"ec-3", {b"dec3": plain}, 6, 48000) == dict(key="eac3", ch=6, rate=48000, joc=False, dep=False)
    dep = bytes([0x03, 0xC0, 0x20, 0x0F, 0x02, 0x00])  # one dependent substream: 7.1
    assert ma.entry_info(b"ec-3", {b"dec3": dep}, 8, 48000)["dep"] is True
    assert ma.entry_info(b"ec-3", {b"dec3": bytes([0x03, 0xC1]) + plain[2:]}, 6, 48000) is None  # two independent substreams
    assert ma.entry_info(b"fLaC", {}, 2, 48000) is None



def _eac3_bsi(acmod=7, lfe=1, ftype=0, nblkcod=3, mix=None, info=False, addbsi=None, bsid=16):
    """an E-AC-3 frame's start, field by field as ETSI TS 102 366 E.1.2.2 lays it out; mix: the mixdef (0 to 3) of a mixmdate block"""
    f = [(0x0B77, 16), (ftype, 2), (0, 3), (300, 11), (0, 2), (nblkcod, 2), (acmod, 3), (lfe, 1), (bsid, 5)]
    for _ in range(1 if acmod else 2):
        f += [(27, 5), (1, 1), (0x55, 8)]  # dialnorm, compre + compr
    f += [(mix is not None, 1)]
    if mix is not None:
        if acmod > 2:
            f += [(1, 2)] + ([(4, 6)] if acmod & 1 else []) + ([(5, 6)] if acmod & 4 else [])
        f += [(1, 1), (9, 5)] if lfe else []
        f += [(1, 1), (33, 6)] * (1 if acmod else 2) + [(0, 1), (mix, 2)]
        f += [[], [(3, 5)], [(0xABC, 12)], [(1, 5), (0x5A5A5A, 24)]][mix]
        f += [(1, 1), (0x1234, 14)] * (1 if acmod else 2) if acmod < 2 else []
        f += [(1, 1)] + ([(1, 1), (7, 5)] * (1, 2, 3, 6)[nblkcod] if nblkcod else [(7, 5)])
    f += [(info, 1)]
    if info:
        f += [(5, 5)] + ([(3, 4)] if acmod == 2 else []) + ([(1, 2)] if acmod >= 6 else []) + [(1, 1), (0x81, 8)] * (1 if acmod else 2) + [(1, 1)]
    f += [(1, 1)] if nblkcod != 3 else []
    f += [(addbsi is not None, 1)] + ([(0, 6), (addbsi, 8)] if addbsi is not None else [])
    bits = "".join(format(int(v), "0%db" % n) for v, n in f)
    bits += "0" * (64 + -len(bits) % 8)
    return int(bits, 2).to_bytes(len(bits) // 8, "big")


@pytest.mark.parametrize("kw", [dict(), dict(mix=0), dict(mix=1, info=True), dict(mix=2, nblkcod=1), dict(mix=3, info=True),
                                dict(acmod=0, lfe=0, mix=3, info=True, nblkcod=0), dict(acmod=2, lfe=0, mix=1, info=True),
                                dict(acmod=1, lfe=0, mix=2, nblkcod=2)])
def test_the_atmos_flag_is_read_from_an_e_ac_3_frame_past_every_optional_block(kw):
    assert ma.eac3_joc(_eac3_bsi(addbsi=0x01, **kw))
    assert not ma.eac3_joc(_eac3_bsi(addbsi=0xFE, **kw))  # the other addbsi bits are no flag
    assert not ma.eac3_joc(_eac3_bsi(**kw))


def test_a_dependent_frame_an_ac_3_frame_or_noise_is_no_atmos_frame():
    assert not ma.eac3_joc(_eac3_bsi(ftype=1, addbsi=0x01))
    assert not ma.eac3_joc(_eac3_bsi(addbsi=0x01, bsid=8))
    assert not ma.eac3_joc(b"\xaa" * 64) and not ma.eac3_joc(b"\x0b\x77") and not ma.eac3_joc(b"")

def test_a_track_the_donor_lacks_takes_its_first_sound_track_not_silence():
    orig = {1: {"ordinal": 0, "lang": "eng"}, 2: {"ordinal": 1, "lang": "eng"}}  # main + commentary
    donor = [{"codec_type": "video"}, {"codec_type": "audio", "codec_name": "ac3", "tags": {"language": "eng"}}]
    assert ma.donor_streams(orig, donor) == {1: (0, "ac3"), 2: (0, "ac3")}
    assert ma.donor_streams(orig, [{"codec_type": "video"}]) == {}


def test_our_english_track_never_gets_another_language_while_the_donor_has_english():
    snd = lambda *langs: [{"codec_type": "audio", "codec_name": "ac3", "tags": {"language": x}} for x in langs]  # noqa: E731
    ours = lambda *langs: {k: {"ordinal": k, "lang": x} for k, x in enumerate(langs)}  # noqa: E731
    assert ma.donor_streams(ours("por", "eng"), snd("eng", "fra")) == {0: (0, "ac3"), 1: (0, "ac3")}
    assert ma.donor_streams(ours("eng", "eng"), snd("eng", "spa")) == {0: (0, "ac3"), 1: (0, "ac3")}
    assert ma.donor_streams(ours("eng", "eng"), snd("eng", "eng")) == {0: (0, "ac3"), 1: (1, "ac3")}


def test_a_donor_commentary_stands_in_only_for_a_commentary_of_ours():
    snd = lambda lang, title="": {"codec_type": "audio", "codec_name": "ac3", "tags": {"language": lang, "title": title}}  # noqa: E731
    ours = lambda *langs: {k: {"ordinal": k, "lang": x} for k, x in enumerate(langs)}  # noqa: E731
    donor = [{"codec_type": "video"}, snd("eng"), snd("eng", "Commentary")]
    main, comment = (0, "ac3"), (1, "ac3")
    assert ma.donor_streams(ours("eng", "eng"), donor) == {0: main, 1: main}
    assert ma.donor_streams(ours("und", "und"), donor) == {0: main, 1: main}  # nor by its place
    named = [{"codec_type": "video"}, snd("eng"), snd("eng", "Director's commentary")]
    assert ma.donor_streams(ours("eng", "eng"), donor, named) == {0: main, 1: comment}
    assert ma.donor_streams(ours("eng"), donor[2:]) == {0: main}  # nothing else there: sound beats silence


def test_a_language_with_two_codes_is_found_in_the_donor_and_und_matches_nothing():
    snd = lambda *langs: [{"codec_type": "audio", "codec_name": "ac3", "tags": {"language": x}} for x in langs]  # noqa: E731
    ours = lambda *langs: {k: {"ordinal": k, "lang": x} for k, x in enumerate(langs)}  # noqa: E731
    assert ma.donor_streams(ours("eng", "fra"), snd("eng", "spa", "fre")) == {0: (0, "ac3"), 1: (2, "ac3")}
    assert ma.donor_streams(ours("ger", "eng"), snd("eng", "deu")) == {0: (1, "ac3"), 1: (0, "ac3")}
    assert ma.donor_streams(ours("und"), snd("eng", "und")) == {0: (0, "ac3")}


# ---------------------------------------------------------------- E-AC-3 (audio only: no video is encoded here)

def _ffm(*a):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *a], check=True, timeout=120)


@pytest.fixture(scope="module")
def eac3_mka(tmp_path_factory):
    d = tmp_path_factory.mktemp("eac3")
    out = {}
    for name, f in (("a", 440), ("b", 660)):  # two sounds, the same 5.1 layout and 384 kb/s (1536-byte frames)
        out[name] = str(d / (name + ".mka"))
        _ffm("-f", "lavfi", "-i", "sine=f=%d:r=48000" % f, "-t", "4", "-ac", "6", "-c:a", "eac3", "-b:a", "384k", out[name])
    out["flac"] = str(d / "c.mka")
    _ffm("-f", "lavfi", "-i", "sine=f=330:r=48000", "-t", "4", "-ac", "6", "-c:a", "flac", out["flac"])
    return out


def test_packets_read_from_a_seek_keep_the_files_own_times(eac3_mka):
    full = ma.read_packets(eac3_mka["a"], 0)
    part = ma.read_packets(eac3_mka["a"], 0, 2.0, 10)
    assert len(part) == 10 and part[0][0] <= 2.0 + 0.032
    by_time = {round(p, 3): d for p, d in full}
    assert all(by_time.get(round(p, 3)) == d for p, d in part)  # the same packets at the same times as a read from 0


def test_eac3_probe_shows_which_sizes_the_encoder_can_write():
    info = dict(key="eac3", ch=6, rate=48000)
    assert ma.provable(info, [1536] * 100) and ma.provable(dict(info, key="ac3"), [3])
    assert not ma.provable(info, [1537]) and not ma.provable(info, [1536, 1538, 1540, 1542, 1544])  # odd size; too many sizes
    # AC-3 at 44.1 kHz has two frame sizes a bit rate: the encoder's own pattern misses some, so the track stays local
    assert not ma.provable(dict(info, key="ac3"), [1670, 1672, 1672]) and not ma.provable(dict(info, key="ac3"), [])


def test_eac3_make_lands_every_frame_on_the_size_and_decodes(eac3_mka):
    info = dict(key="eac3", ch=6, rate=48000, spf=1536)
    fr = ma.make("eac3", info, eac3_mka["flac"], 0, 0.5, [1536] * 20, {})
    assert [len(f) for f in fr] == [1536] * 20
    raw = eac3_mka["flac"] + ".eac3"
    open(raw, "wb").write(b"".join(fr))
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", raw, "-f", "null", "-"], capture_output=True, timeout=60)
    assert r.returncode == 0 and not r.stderr


def test_eac3_encode_keeps_the_sound_where_it_was(tmp_path):
    src = str(tmp_path / "click.mka")  # a click at 0.5 s, mono
    _ffm("-f", "lavfi", "-i", "aevalsrc=if(eq(n\\,24000)\\,1\\,0):s=48000:d=2", "-c:a", "flac", src)
    fr = ma.make("eac3", dict(key="eac3", ch=1, rate=48000, spf=1536), src, 0, 0.0, [768] * 30, {})  # 192 kb/s mono
    raw = str(tmp_path / "c.eac3")
    open(raw, "wb").write(b"".join(fr))
    pcm = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", raw, "-f", "s16le", "-ac", "1", "-"], capture_output=True, timeout=60).stdout
    v = [int.from_bytes(pcm[i:i + 2], "little", signed=True) for i in range(0, len(pcm) - 1, 2)]
    peak = max(range(len(v)), key=lambda i: abs(v[i]))
    assert abs(peak - 24000) <= 64, peak  # the encoder's 256-sample delay is undone, a coded click only smears


def _track(pk, rate=48000, **kw):
    n = len(pk)
    return dict(dict(key="eac3", ch=6, rate=rate, spf=1536, joc=False, dep=False), **kw, sizes=[len(d) for _p, d in pk], offs=[1000 + 2000 * i for i in range(n)],
                dts=[i * 1536 for i in range(n)], timescale=rate, spf_ticks=1536, clk=pk[0][0], lang="eng")


def _stretch(src, t, lo, hi, donor):
    pk = ma.read_packets(src, 0)
    keep = {t["offs"][i]: (t["sizes"][i], ma.hash8(pk[i][1])) for i in range(lo, hi)}
    S = types.SimpleNamespace(
        orig=types.SimpleNamespace(atracks={1: t}, _read=lambda o, n: pk[t["offs"].index(o)][1]), kept=types.SimpleNamespace(hashes=keep),
        rep={}, donor_audio={1: (0, "eac3" if donor != "flac" else "flac")}, voff_a=0.0, repl=donor_path[donor])
    return S, pk


donor_path = {}


def test_eac3_rebuild_copies_identical_frames_and_encodes_a_foreign_donor(eac3_mka):
    donor_path.update(eac3_mka)
    t = _track(ma.read_packets(eac3_mka["a"], 0))
    for donor in ("a", "flac"):
        S, pk = _stretch(eac3_mka["a"], t, 20, 60, donor)
        out = ma.rebuild(S, 0, 10 ** 9)
        assert sorted(out) == t["offs"][20:60] and all(len(out[t["offs"][i]]) == 1536 for i in range(20, 60))
        r = S.rep["audio"]["1"]
        assert (r["copied"], r["silent"]) == ((40, 0) if donor == "a" else (0, 0))
        if donor == "a":
            assert all(out[t["offs"][i]] == pk[i][1] for i in range(20, 60))


def test_eac3_rebuild_refuses_without_a_donor_sound_track(eac3_mka):
    donor_path.update(eac3_mka)
    t = _track(ma.read_packets(eac3_mka["a"], 0))
    S, _pk = _stretch(eac3_mka["a"], t, 20, 30, "a")
    S.donor_audio = {}
    with pytest.raises(ma.sx.Refuse):
        ma.rebuild(S, 0, 10 ** 9)


def test_eac3_dependent_track_takes_the_donors_frames_else_the_core_and_says_so(eac3_mka):
    donor_path.update(eac3_mka)
    t = _track(ma.read_packets(eac3_mka["a"], 0), dep=True)
    S, _pk = _stretch(eac3_mka["a"], t, 20, 60, "b")  # another sound of the same layout: no hash matches, the frames are copied
    donor = ma.read_packets(eac3_mka["b"], 0)
    out = ma.rebuild(S, 0, 10 ** 9)
    assert [out[t["offs"][i]] for i in range(20, 60)] == [donor[i][1] for i in range(20, 60)]
    assert S.rep["audio"]["1"]["framed"] == 40 and "loses" not in S.rep["audio"]["1"]
    S, _pk = _stretch(eac3_mka["a"], t, 20, 60, "flac")  # a donor of no layout to copy: the 5.1 core is encoded
    ma.rebuild(S, 0, 10 ** 9)
    r = S.rep["audio"]["1"]
    assert r["cored"] == 40 and "7.1" in r["loses"]


def test_copy_frames_wants_the_size_the_layout_and_the_time():
    def fr(sz):
        w = sz // 2 - 1
        return b"\x0b\x77" + bytes([w >> 8, w & 255, 0x3F]) + bytes(sz - 5)
    pk = [(0.032 * i, fr(100)) for i in range(10)]
    fp = ma._fp(pk[0][1])
    assert ma.copy_frames(pk, [0.1, 0.132], [100, 100], 0.032, fp) == [pk[3][1], pk[4][1]]
    assert ma.copy_frames(pk, [0.1, 0.132], [100, 102], 0.032, fp) is None  # a size that differs
    assert ma.copy_frames(pk, [0.1, 0.2], [100, 100], 0.032, fp) is None  # the second over half a frame off its time
    assert ma.copy_frames(pk, [0.1], [100], 0.032, ma._fp(fr(102))) is None  # another layout
    assert ma.copy_frames(pk, [0.3, 0.332, 0.364], [100] * 3, 0.032, fp) is None  # the donor ends first


# ---------------------------------------------------------------- HE-AAC

def _asc(aot, core_i, ch, ext_i=None):
    """AudioSpecificConfig bytes: explicit SBR/PS (aot 5/29: the core's own type 2 follows the extension rate) or plain LC"""
    bits = format(aot, "05b") + format(core_i, "04b") + format(ch, "04b")
    if ext_i is not None:
        bits += format(ext_i, "04b") + format(2, "05b")
    bits += "0" * (-len(bits) % 8)
    return int(bits, 2).to_bytes(len(bits) // 8, "big")


def _esds(asc):
    return bytes(4) + bytes([3, 25, 0, 1, 0, 4, 17, 0x40, 0x15] + [0] * 11 + [5, len(asc)]) + asc


def test_entry_info_detects_he_aac_v1_v2_and_implicit_sbr():
    # indices: 7 = 22050 Hz, 4 = 44100 Hz
    v1 = ma.entry_info(b"mp4a", {b"esds": _esds(_asc(5, 7, 2, 4))}, 2, 44100)
    assert (v1["key"], v1["rate"], v1["core"], v1["ch"]) == ("heaac", 44100, 22050, 2)
    assert ma.entry_info(b"mp4a", {b"esds": _esds(_asc(5, 7, 2, 4))}, 2, 22050)["rate"] == 44100  # the entry may say the core rate
    v2 = ma.entry_info(b"mp4a", {b"esds": _esds(_asc(29, 7, 1, 4))}, 2, 44100)  # PS: a mono core, stereo out
    assert (v2["key"], v2["ch"], v2["core"]) == ("heaac", 2, 22050)
    imp = ma.entry_info(b"mp4a", {b"esds": _esds(_asc(2, 7, 2))}, 2, 44100)  # LC config at half the entry's rate
    assert (imp["key"], imp["rate"], imp["core"]) == ("heaac", 44100, 22050)
    assert ma.entry_info(b"mp4a", {b"esds": _esds(_asc(2, 3, 2))}, 2, 48000)["key"] == "aac"
    assert ma.entry_info(b"mp4a", {b"esds": _esds(_asc(2, 7, 2))}, 2, 22050) is None  # a half-rate LC may still hide SBR
    assert ma.entry_info(b"mp4a", {b"esds": _esds(_asc(5, 7, 2, 4))[:-2]}, 2, 44100) is None  # a cut config
    assert ma.SPF["heaac"] == 2048 and "heaac" in ma.PROVEN and "eac3" in ma.PROVEN  # heaac on: lab 2965


def _he_track(n=400, ch=2, size=200):
    core = 22050
    return dict(key="heaac", ch=ch, rate=44100, core=core, asc=_asc(5, 7, 2, 4), spf=2048, sizes=[size] * n,
                offs=[1000 + 300 * i for i in range(n)], dts=[1024 * i for i in range(n)], timescale=core, spf_ticks=1024, clk=0.0, lang="eng")


def _he_frame(size):
    return _aac(8 * size - 3)  # a toy raw_data_block of exactly `size` bytes


def _he_fake(monkeypatch, over=1.0, seam=0):
    """fdkaac's encode as frames of the bitrate's size (times `over`), two lead frames before time 0; the seam's k"""
    calls = []

    def enc(x, src, ds, ss, dur, bps, d):
        calls.append(bps)
        f = 1024 / 22050
        return [((q - 2) * f, _he_frame(max(8, int(bps * f / 8 * over)))) for q in range(int(dur / f) + 1)]
    monkeypatch.setattr(ma.sx, "fdk_encode", enc)
    monkeypatch.setattr(ma.sx, "fdk_seam", lambda t, e, o, d: (seam, None))
    monkeypatch.setattr(ma.sx, "aac_pcm", lambda t, fr, d: ([], []))  # seam A decodes clean
    return calls


def _he_state(t, lo, hi):
    pk = {t["offs"][i]: _he_frame(t["sizes"][i]) for i in range(len(t["offs"]))}
    S = types.SimpleNamespace(orig=types.SimpleNamespace(atracks={1: t}, _read=lambda o, n: pk[o]),
                              kept=types.SimpleNamespace(hashes={t["offs"][i]: (t["sizes"][i], b"") for i in range(lo, hi)}, klo=0, khi=0),
                              rep={}, donor_audio={1: (0, "flac")}, voff_a=0.0, repl="donor")
    return S, pk


def test_he_aac_rebuild_makes_every_frame_the_exact_size_and_never_silence(monkeypatch):
    t = _he_track()
    t["sizes"][120] = 150  # a smaller one among them
    calls = _he_fake(monkeypatch, over=1.1)  # the encoder runs 10 % over: the first rung (0.95) misses, a lower one fits
    S, _pk = _he_state(t, 100, 160)
    out = ma.rebuild(S, 0, 10 ** 9)
    assert sorted(out) == t["offs"][100:160] and all(len(out[t["offs"][i]]) == t["sizes"][i] for i in range(100, 160))
    assert calls == sorted(calls, reverse=True) and len(calls) == 3  # the 150-byte sample needs the third rung, for the whole run
    r = S.rep["audio"]["1"]
    assert (r["key"], r["silent"], r["copied"]) == ("heaac", 0, 0)


def test_he_aac_last_rung_is_the_floor_rate(monkeypatch):
    t = _he_track(size=500)  # a high-rate original: the ladder's lowest rung is still above the floor's rate
    t["sizes"][120] = 190  # at the floor, above what any ladder rung writes
    calls = _he_fake(monkeypatch)
    S, _pk = _he_state(t, 100, 160)
    out = ma.rebuild(S, 0, 10 ** 9)
    assert calls[-1] == ma.HE_LOW * 2 and len(calls) == len(ma.LADDER) + 1
    assert all(len(out[t["offs"][i]]) == t["sizes"][i] for i in range(100, 160))


def test_he_aac_fdkaac_missing_a_size_is_an_error(monkeypatch):
    t = _he_track()
    _he_fake(monkeypatch, over=10)
    S, _pk = _he_state(t, 100, 160)
    with pytest.raises(ma.sx.ToolError):
        ma.rebuild(S, 0, 10 ** 9)


def test_he_aac_seam_replaces_the_following_frames_only_inside_the_stretch(monkeypatch):
    t = _he_track()
    _he_fake(monkeypatch, seam=3)
    S, pk = _he_state(t, 100, 160)  # frames 160 on are the original's, outside the stretch
    with pytest.raises(ma.sx.ToolError):
        ma.rebuild(S, 0, 10 ** 9)
    # a copied stretch after the run: its first 3 frames are replaced
    run = list(range(100, 150))
    out = {t["offs"][i]: pk[t["offs"][i]] for i in range(150, 160)}
    got = ma.make_he(S, t, 0, run, set(range(100, 160)), out)
    assert sorted(got) == list(range(100, 153)) and all(len(got[i]) == t["sizes"][i] for i in got)


def test_he_aac_seam_a_lengthens_the_lead_until_a_header_frame_starts_the_run(monkeypatch):
    t = _he_track()
    calls = _he_fake(monkeypatch)
    enc, sss = ma.sx.fdk_encode, []
    monkeypatch.setattr(ma.sx, "fdk_encode", lambda x, src, ds, ss, dur, bps, d: sss.append(ss) or enc(x, src, ds, ss, dur, bps, d))
    errs = [["env_facs_q 255 is invalid"], ["env_facs_q 255 is invalid"], [], []]  # lead m, m+1: errors; m+2 parses clean
    heads = []
    monkeypatch.setattr(ma.sx, "aac_pcm", lambda x, fr, d: heads.append(fr[0][0]) or ([], errs.pop(0)))
    S, _pk = _he_state(t, 100, 160)
    got = ma.make_he(S, t, 0, list(range(100, 160)), set(range(100, 160)), {})
    assert sorted(got) == list(range(100, 160)) and all(len(got[i]) == t["sizes"][i] for i in got)
    assert len(calls) == 2 and sss[1] == pytest.approx(sss[0] - 2 * 1024 / 22050)  # one rung, encoded again 2 frames earlier
    assert heads[0] < 100 * 1024 / 22050 and not errs  # the check decodes the original's frames before the run first


def test_he_aac_seam_a_with_no_clean_start_is_an_error(monkeypatch):
    t = _he_track()
    _he_fake(monkeypatch)
    monkeypatch.setattr(ma.sx, "aac_pcm", lambda x, fr, d: ([], ["env_facs_q 255 is invalid"]))
    S, _pk = _he_state(t, 100, 160)
    with pytest.raises(ma.sx.ToolError, match="seam A"):
        ma.make_he(S, t, 0, list(range(100, 160)), set(range(100, 160)), {})


def test_he_aac_seam_reads_the_samples_punch_left_local_from_the_kept_file(monkeypatch):
    t = _he_track()
    _he_fake(monkeypatch)
    seen = []
    monkeypatch.setattr(ma.sx, "fdk_seam", lambda x, e, o, d: seen.append(o) or (0, None))
    S, pk = _he_state(t, 100, 150)  # 150..159 stayed local beside the stub: its own bytes there are the hole
    S.kept.klo, S.kept.khi = t["offs"][100], t["offs"][160]
    S.kept.read = lambda p, q: pk[p]
    S.orig._read = lambda o, n: pk[o] if o >= t["offs"][160] else bytes(n)
    ma.make_he(S, t, 0, list(range(100, 150)), set(range(100, 160)), {})
    assert [d for _s, d in seen[0]] == [pk[t["offs"][i]] for i in range(150, 150 + len(seen[0]))]


def test_he_aac_soundless_donor_refuses(monkeypatch):
    t = _he_track()
    _he_fake(monkeypatch)
    S, _pk = _he_state(t, 100, 110)
    S.donor_audio = {}
    with pytest.raises(ma.sx.Refuse):
        ma.rebuild(S, 0, 10 ** 9)


def test_he_aac_provable_wants_fdkaac(monkeypatch):
    t = _he_track()
    ma._he_floor.cache_clear()
    monkeypatch.setattr(ma.sx, "fdk_info", lambda t_: (None, "no fdkaac"))
    assert not ma.provable(t, t["sizes"])
    ma._he_floor.cache_clear()
    monkeypatch.setattr(ma, "_he_floor", lambda *a: 120)
    assert ma.provable(t, [200, 100])  # a small sample no longer refuses the track: punch() keeps it local


def test_a_probe_that_failed_once_is_asked_again_not_remembered(monkeypatch):
    fail = [True]

    def enc(*a, **k):
        if fail[0]:
            raise ma.sx.ToolError("ffmpeg still running after 900 s")
        return [bytes(1536)] * 3
    monkeypatch.setattr(ma, "encode", enc)
    ma._probe.cache_clear()
    info = dict(key="eac3", ch=6, rate=48000)
    assert not ma.provable(info, [1536])
    fail[0] = False
    assert ma.provable(info, [1536])
    ma._probe.cache_clear()
    t = _he_track()  # HE-AAC's floor too
    ma._he_floor.cache_clear()
    monkeypatch.setattr(ma.sx, "fdk_info", lambda t_: ({"profile": 5}, None))
    monkeypatch.setattr(ma.sx, "fdk_cmd", lambda *a: [])
    monkeypatch.setattr(ma.sx, "_bounded", lambda *a, **k: None)
    monkeypatch.setattr(ma.sx, "adts_frames", lambda b: [(bytes(150), 0)] * 8)
    monkeypatch.setattr(ma, "open", lambda *a, **k: io.BytesIO(), raising=False)
    monkeypatch.setattr(ma.sx, "audio_run", lambda *a, **k: enc())
    fail[0] = True
    assert not ma.provable(t, t["sizes"]) and ma.punch(t, lambda i: b"", 0, 10 ** 9) == []
    fail[0] = False
    assert ma.provable(t, t["sizes"]) and ma._floor(t) == 150
    ma._he_floor.cache_clear()


def test_he_aac_punch_keeps_small_samples_local_and_ends_runs_before_a_clean_frame(monkeypatch):
    t = _he_track()
    t["sizes"][130] = 100  # under the floor
    monkeypatch.setattr(ma, "_he_floor", lambda *a: 120)
    clean = {150, 200}  # the frames that decode clean after any history
    monkeypatch.setattr(ma, "_he_independent", lambda t_, rd, j, h, d: j in clean)
    monkeypatch.setattr(ma, "_he_hist", lambda *a: [b"h"])
    lo, hi = t["offs"][100], t["offs"][155]
    got = ma.punch(t, lambda i: b"", lo, hi)
    # 100..129 ends before the kept sample 130, which is not clean: it steps back to 100..? none clean in it -> dropped;
    # 131..154 ends before 155, not clean either, so it steps back to 131..149 (frame 150 is clean)
    assert got == list(range(131, 150))
    assert ma.punch(dict(t, key="aac"), lambda i: b"", lo, hi) == list(range(100, 155))
    monkeypatch.setattr(ma, "_he_independent", lambda *a: False)
    assert ma.punch(t, lambda i: b"", lo, hi) == []  # no clean frame to end on: it stays local, never silence


def test_he_aac_independent_frame_wants_two_fdkaac_histories_to_agree(monkeypatch):
    t = _he_track(n=600)
    seen = []

    def pcm(x, fr, d):
        seen.append(fr)
        return b"x", []
    monkeypatch.setattr(ma.sx, "aac_pcm", pcm)
    monkeypatch.setattr(ma.sx, "pcm_agrees", lambda a, b, fl, last: True)
    hist = [[b"p"] * 3, [b"q"] * 3]
    assert ma._he_independent(t, lambda i: bytes([i % 256]), 300, hist, "")
    assert len(seen) == 3 and [x[1] for x in seen[0][:3]] == hist[0] and [x[1] for x in seen[1][:3]] == hist[1]
    assert seen[2][0][1] == bytes([(300 - len(seen[2]) + ma.sx.SEAM_WIN) % 256])  # the third: after the original's own frames
    calls = []
    monkeypatch.setattr(ma.sx, "pcm_agrees", lambda a, b, fl, last: calls.append(1) or len(calls) == 1)
    assert not ma._he_independent(t, lambda i: bytes([i % 256]), 300, hist, "")  # the histories agree, not with the original
    assert not ma._he_independent(t, lambda i: b"a", 300, [[b"p"], []], "")  # fdkaac failed: nothing is proved
    monkeypatch.setattr(ma.sx, "pcm_agrees", lambda *a: False)
    assert not ma._he_independent(t, lambda i: b"a", 300, hist, "")
    monkeypatch.setattr(ma.sx, "aac_pcm", lambda x, fr, d: (b"", ["err"]))
    assert not ma._he_independent(t, lambda i: b"a", 300, hist, "")


@pytest.mark.skipif(not shutil.which("fdkaac"), reason="needs fdkaac")
def test_he_aac_real_encode_fits_the_sizes_and_decodes_clean_across_the_seam(tmp_path):
    a, b = str(tmp_path / "a.mka"), str(tmp_path / "b.mka")
    for p, f in ((a, 440), (b, 660)):  # audio only: no video is encoded here
        _ffm("-f", "lavfi", "-i", "sine=f=%d:r=44100" % f, "-t", "16", "-ac", "2", "-c:a", "pcm_s16le", p)
    t = _he_track(n=300, size=0)  # 300 frames of 1024 at the 22050 core: 14 s
    x = ma._sxt(t)
    with tempfile.TemporaryDirectory() as d:
        orig = [fr for _s, fr, _l in ma.sx.fdk_encode(x, a, 0, 0.0, 14.0, 48000, d) if _s >= 0][:300]
    assert len(orig) == 300
    t["sizes"] = [len(fr) for fr in orig]
    pk = {t["offs"][i]: orig[i] for i in range(len(orig))}
    S = types.SimpleNamespace(orig=types.SimpleNamespace(atracks={1: t}, _read=lambda o, n: pk[o]),
                              kept=types.SimpleNamespace(hashes={t["offs"][i]: (t["sizes"][i], b"") for i in range(100, 200)}, klo=0, khi=0),
                              rep={}, donor_audio={1: (0, "pcm")}, voff_a=0.0, repl=b)
    out = ma.rebuild(S, 0, 10 ** 9)
    assert sorted(out) == t["offs"][100:200] and all(len(out[t["offs"][i]]) == t["sizes"][i] for i in range(100, 200))
    fr = [pk[o] if o not in out else out[o] for o in t["offs"]]
    f = 1024 / 22050
    with tempfile.TemporaryDirectory() as d:
        pcm, errs = ma.sx.aac_pcm(x, [(i * f, fr[i]) for i in range(60, 260)], d)
    assert not errs


def test_he_aac_few_frames_after_the_run_skip_the_seam_test_punch_settled_it(monkeypatch):
    t = _he_track(n=130)  # the run ends 5 samples before the file does
    called = []
    _he_fake(monkeypatch)
    monkeypatch.setattr(ma.sx, "fdk_seam", lambda *a: called.append(1) or (None, "x"))
    S, _pk = _he_state(t, 100, 125)
    out = ma.rebuild(S, 0, 10 ** 9)
    assert sorted(out) == t["offs"][100:125] and not called


# ---------------------------------------------------------------- MP3 and MP2 (audio-only encodes)

def _decode_errors(raw, fmt=None):
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *(["-f", fmt] if fmt else []), "-i", raw, "-f", "null", "-"], capture_output=True, timeout=60)
    return r.returncode, r.stderr


@pytest.fixture(scope="module")
def mpa_files(tmp_path_factory):
    """an 'original' of each codec (a sine with some noise: the data the frames carry), and a donor of another sound"""
    d = tmp_path_factory.mktemp("mpa")
    out = {"donor": str(d / "donor.mka"), "wav": str(d / "donor.wav")}
    _ffm("-f", "lavfi", "-i", "sine=f=660:r=44100", "-t", "12", "-ac", "2", "-c:a", "pcm_s16le", out["wav"])  # a WAV seeks to the sample
    _ffm("-f", "lavfi", "-i", "sine=f=660:r=44100", "-t", "12", "-ac", "2", "-c:a", "flac", out["donor"])
    for name, enc, br in (("mp3", "libmp3lame", "128k"), ("mp2", "mp2", "192k")):
        out[name] = str(d / ("o." + name))
        _ffm("-f", "lavfi", "-i", "sine=f=440:r=44100", "-t", "12", "-ac", "2", "-c:a", enc, "-b:a", br, "-write_xing", "0", "-id3v2_version", "0", out[name]) if name == "mp3" \
            else _ffm("-f", "lavfi", "-i", "sine=f=440:r=44100", "-t", "12", "-ac", "2", "-c:a", enc, "-b:a", br, out[name])
    return out


def _mpa_frames(path, kind):
    return ma.av._frames(kind, open(path, "rb").read())


def _heads(frames, n=5):
    return [(len(f), f[:6]) for f in frames[:n]]


def test_entry_info_mp3_and_mp2_read_the_layer_from_a_frame_header(mpa_files):
    f3, f2 = _mpa_frames(mpa_files["mp3"], "mp3"), _mpa_frames(mpa_files["mp2"], "mp2")
    esds = bytes(4) + bytes([3, 19, 0, 1, 0, 4, 17, 0x6B] + [0] * 12 + [6, 1, 2])  # objectTypeIndication 0x6B, no decoder specific info
    for fcc, cfg in ((b"mp4a", {b"esds": esds}), (b".mp3", {})):
        i3 = ma.entry_info(fcc, cfg, 2, 44100, heads=_heads(f3))
        assert (i3["key"], i3["ch"], i3["rate"], i3["first"]) == ("mp3", 2, 44100, f3[0][:4])
        assert ma.entry_info(fcc, cfg, 2, 44100, heads=_heads(f2))["key"] == "mp2"
        assert ma.entry_info(fcc, cfg, 2, 44100, heads=[(len(f3[0]), bytes(6))] + _heads(f3))["key"] == "mp3"  # a punched sample reads as zeros
        assert ma.entry_info(fcc, cfg, 2, 44100, heads=[(len(f3[0]) + 1, f3[0][:6])]) is None  # the size is not the frame's
        assert ma.entry_info(fcc, cfg, 2, 48000, heads=_heads(f3)) is None and ma.entry_info(fcc, cfg, 1, 44100, heads=_heads(f3)) is None
        assert ma.entry_info(fcc, cfg, 2, 44100) is None
    assert ma.entry_info(b"mp4a", {b"esds": esds[:11] + b"\x40" + esds[12:]}, 2, 44100, heads=_heads(f3)) is None  # AAC oti, not MPEG audio


def test_mp3_and_mp2_on_pcm_off_until_enabled_and_the_env_can_turn_them_on():
    assert {"mp3", "mp2"} <= ma.PROVEN and "pcm" not in ma.PROVEN
    r = subprocess.run([__import__("sys").executable, "-c", "from tiering.offload import mp4audio as m; print(sorted(m.PROVEN))"], capture_output=True, text=True,
                       env=dict(__import__("os").environ, TIERING_MP4_AUDIO="mp3,mp2,pcm,aac"))
    assert r.stdout.strip() == "['aac', 'mp2', 'mp3', 'pcm']", r.stderr


def test_mp3_provable_wants_sizes_a_bit_rate_makes_and_mp2_the_encoders_padding(mpa_files):
    f3, f2 = _mpa_frames(mpa_files["mp3"], "mp3"), _mpa_frames(mpa_files["mp2"], "mp2")
    i3 = ma.entry_info(b".mp3", {}, 2, 44100, heads=_heads(f3))
    assert ma.provable(i3, [len(f) for f in f3]) and ma.provable(i3, [417, 418, 626, 627])
    assert not ma.provable(i3, [417, 500]) and not ma.provable(i3, [])
    i2 = ma.entry_info(b".mp3", {}, 2, 44100, heads=_heads(f2))
    sz = [len(f) for f in f2]
    assert ma.provable(i2, sz) and ma.provable(i2, sz[100:200])  # any stretch of the encoder's own padding sequence
    assert not ma.provable(i2, [sz[0]] * 50 + [sz[0] + 1] * 50)  # another encoder's padding: refused at offload, never silence later


def _mpa_state(key, frames, lo, hi, repl):
    t = dict(key=key, ch=2, rate=44100, spf=1152, first=frames[0][:4], sizes=[len(f) for f in frames], offs=[1000 + 2000 * i for i in range(len(frames))],
             dts=[1152 * i for i in range(len(frames))], timescale=44100, spf_ticks=1152, clk=0.0, lang="eng")
    pk = {t["offs"][i]: frames[i] for i in range(len(frames))}
    S = types.SimpleNamespace(orig=types.SimpleNamespace(atracks={1: t}, _read=lambda o, n: pk[o]),
                              kept=types.SimpleNamespace(hashes={t["offs"][i]: (t["sizes"][i], b"") for i in range(lo, hi)}),
                              rep={}, donor_audio={1: (0, "flac")}, voff_a=0.0, repl=repl)
    return S, t


def _pcm_of(raw, fmt=None):
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *(["-f", fmt] if fmt else []), "-i", raw, "-f", "s16le", "-ac", "1", "-"], capture_output=True, timeout=60)
    assert not r.stderr, r.stderr
    return [int.from_bytes(r.stdout[i:i + 2], "little", signed=True) for i in range(0, len(r.stdout) - 1, 2)]


@pytest.mark.parametrize("key", ["mp3", "mp2"])
def test_mp3_and_mp2_rebuild_makes_every_frame_the_exact_size_decodes_clean_and_carries_the_donors_sound(mpa_files, tmp_path, key):
    frames = _mpa_frames(mpa_files[key], key)
    S, t = _mpa_state(key, frames, 100, 180, mpa_files["donor"])
    out = ma.rebuild(S, 0, 10 ** 9)
    assert sorted(out) == t["offs"][100:180] and all(len(out[t["offs"][i]]) == t["sizes"][i] for i in range(100, 180))
    r = S.rep["audio"]["1"]
    assert (r["copied"], r["silent"]) == (0, 0)
    # the original's frames around the stretch with the rebuilt ones in it: no decoder error line, whole file
    new = [out.get(t["offs"][i], frames[i]) for i in range(len(frames))]
    p = str(tmp_path / ("n." + key))
    open(p, "wb").write(b"".join(new))
    assert _decode_errors(p) == (0, b"")
    # the stretch is the 660 Hz donor, not the 440 Hz original: the zero crossings tell
    q = str(tmp_path / ("s." + key))
    open(q, "wb").write(b"".join(out[t["offs"][i]] for i in range(100, 180)))
    v = _pcm_of(q)[2000:-2000]
    cross = sum(1 for a, b in zip(v, v[1:]) if a < 0 <= b)
    assert abs(cross / (len(v) / 44100) - 660) < 15, cross


def test_mp3_rebuild_leaves_the_reservoir_bytes_the_next_frame_takes_back_and_reads_them_from_the_original(mpa_files):
    frames = _mpa_frames(mpa_files["mp3"], "mp3")
    S, t = _mpa_state("mp3", frames, 100, 180, mpa_files["donor"])
    mdb = ma._reservoir(S, t, {}, 180)
    assert 0 <= mdb <= 511 and mdb == (frames[180][4 + 2 * (not frames[180][1] & 1)] << 1 | frames[180][5 + 2 * (not frames[180][1] & 1)] >> 7)
    assert ma._reservoir(S, t, {t["offs"][180]: b"\xff\xfb" + bytes(10)}, 180) == 0 and ma._reservoir(S, t, {}, len(frames)) == 0
    fr = ma.make("mp3", t, mpa_files["donor"], 0, 3.0, [417, 418, 417], {}, tail=200)
    assert [len(f) for f in fr] == [417, 418, 417] and fr[-1][-200:] == bytes(200)


# ---------------------------------------------------------------- PCM

def _box(typ, payload=b""):
    return struct.pack(">I4s", 8 + len(payload), typ) + payload


def _entry(fourcc, ch, bits, rate, ver=0, kids=b"", v2=None):
    """a sound sample entry (header and children) as one box; v2: (rate, ch, bits, flags) of a QuickTime description 2"""
    if v2:
        head = bytes(6) + struct.pack(">H", 1) + struct.pack(">HHI", 2, 0, 0) + struct.pack(">HHhHII", 3, 16, -2, 0, 65536, 72) + struct.pack(">d", v2[0]) \
            + struct.pack(">IIIIII", v2[1], 0x7F000000, v2[2], v2[3], 0, 0)
    else:
        head = bytes(6) + struct.pack(">HHHIHHHHI", 1, ver, 0, 0, ch, bits, 0, 0, rate << 16) + bytes(16 * (ver == 1))
    return _box(fourcc, head + kids)


def _layout(entry, sizes, tick, ts):
    """what Mp4Layout._audio makes of a sound track with this entry and these samples (stts, stsc, stco, stsz boxes beside it)"""
    from tiering.offload import mp4stitch as ms
    n = len(sizes)
    stbl = (_box(b"stsz", struct.pack(">III", 0, 0, n) + struct.pack(">%dI" % n, *sizes)) + _box(b"stsc", struct.pack(">IIIII", 0, 1, 1, n, 1))
            + _box(b"stco", struct.pack(">III", 0, 1, 4096)) + _box(b"stts", struct.pack(">IIII", 0, 1, n, tick)))
    b = entry + stbl + bytes(40)
    fake = types.SimpleNamespace(atracks={}, _read=lambda o, k: bytes(k))
    ms.Mp4Layout._audio(fake, b, 0, len(b), (len(entry), len(entry) + len(stbl)), (b"", 8, len(entry)), 1, ts, 0, (len(entry) + len(stbl), len(b)))
    return fake.atracks.get(1)


def test_audio_entries_of_pcm_are_read_for_every_fourcc_and_layout():
    kw = dict(sizes=[4096] * 20, tick=1024, ts=44100)
    t = _layout(_entry(b"sowt", 2, 16, 44100), **kw)
    assert (t["key"], t["kind"], t["be"], t["fb"], t["spf"], t["rate"]) == ("pcm", "pcm_s16", False, 4, 1024, 44100)
    assert _layout(_entry(b"twos", 2, 16, 44100), **kw)["be"] is True
    t = _layout(_entry(b"in24", 2, 24, 44100), sizes=[6144] * 20, tick=1024, ts=44100)
    assert (t["kind"], t["be"], t["fb"]) == ("pcm_s24", True, 6)
    t = _layout(_entry(b"in24", 2, 24, 44100, kids=_box(b"enda", b"\x00\x01")), sizes=[6144] * 20, tick=1024, ts=44100)
    assert t["be"] is False  # enda 1: little endian
    t = _layout(_entry(b"fl32", 2, 32, 44100, ver=1, kids=_box(b"wave", _box(b"frma", b"fl32") + _box(b"enda", b"\x00\x01") + bytes(8))), sizes=[8192] * 20, tick=1024, ts=44100)
    assert (t["kind"], t["be"]) == ("pcm_f32", False)  # QuickTime version 1, enda inside wave
    t = _layout(_entry(b"lpcm", 0, 0, 0, v2=(48000.0, 2, 24, 0x0C | 2)), sizes=[6144] * 20, tick=1024, ts=48000)
    assert (t["kind"], t["be"], t["rate"], t["ch"]) == ("pcm_s24", True, 48000, 2)
    assert _layout(_entry(b"lpcm", 0, 0, 0, v2=(48000.0, 2, 32, 0x09)), sizes=[8192] * 20, tick=1024, ts=48000)["kind"] == "pcm_f32"
    assert _layout(_entry(b"lpcm", 0, 0, 0, v2=(48000.0, 2, 24, 0x04)), sizes=[6144] * 20, tick=1024, ts=48000) is None  # not packed
    t = _layout(_entry(b"ipcm", 2, 16, 48000, kids=_box(b"pcmC", bytes(4) + bytes([1, 16]))), sizes=[4096] * 20, tick=1024, ts=48000)
    assert (t["kind"], t["be"]) == ("pcm_s16", False)  # little endian flag
    t = _layout(_entry(b"fpcm", 2, 64, 48000, kids=_box(b"pcmC", bytes(4) + bytes([0, 64]))), sizes=[16384] * 20, tick=1024, ts=48000)
    assert (t["kind"], t["be"]) == ("pcm_f64", True)
    t = _layout(_entry(b"raw ", 1, 8, 44100), sizes=[1024] * 20, tick=1024, ts=44100)
    assert (t["kind"], t["fb"]) == ("pcm_u8", 1)
    assert _layout(_entry(b"twos", 2, 8, 44100), **kw) is None  # signed 8-bit: no encoder here
    assert _layout(_entry(b"sowt", 6, 16, 44100), sizes=[12288] * 20, tick=1024, ts=44100) is None  # more than stereo


def test_pcm_provable_wants_whole_frames_in_samples_big_enough_for_a_hash():
    info = dict(key="pcm", fb=4)
    assert ma.provable(info, [4096] * 10) and not ma.provable(info, [4098]) and not ma.provable(info, [4] * 10) and not ma.provable(info, [])


@pytest.mark.parametrize("kind,bits,be,ffm", [("pcm_s16", 16, False, "s16le"), ("pcm_s16", 16, True, "s16be"), ("pcm_s24", 24, True, "s24be"),
                                              ("pcm_s24", 24, False, "s24le"), ("pcm_s32", 32, True, "s32be"), ("pcm_f32", 32, True, "f32be"),
                                              ("pcm_f64", 64, False, "f64le"), ("pcm_u8", 8, False, "u8")])
def test_pcm_make_is_the_donors_sound_in_the_originals_format_byte_for_byte(mpa_files, kind, bits, be, ffm):
    ch = 2
    fb = ch * bits // 8
    info = dict(key="pcm", kind=kind, ch=ch, rate=44100, bits=bits, be=be, fb=fb)
    sizes = [1024 * fb, 1024 * fb, 512 * fb, 1024 * fb]
    fr = ma.make("pcm", info, mpa_files["wav"], 0, 2.5, sizes, {})
    assert [len(f) for f in fr] == sizes
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", mpa_files["wav"], "-map", "0:a:0", "-c:a", "pcm_" + ffm, "-f", "data", "-"], capture_output=True, timeout=60)
    assert not r.stderr, r.stderr
    start = 110250 * fb  # 2.5 s of the donor, cut from its whole decode
    want = r.stdout[start:]
    assert b"".join(fr) == want[:sum(sizes)]  # an identical sound would be identical bytes: nothing lost on the way


def test_pcm_rebuild_covers_the_punched_samples_and_never_goes_silent(mpa_files):
    fb, n = 4, 200
    t = dict(key="pcm", kind="pcm_s16", ch=2, rate=44100, bits=16, be=True, fb=fb, spf=1024, sizes=[4096] * n, offs=[1000 + 5000 * i for i in range(n)],
             dts=[1024 * i for i in range(n)], timescale=44100, spf_ticks=1024, clk=0.0, lang="eng")
    S = types.SimpleNamespace(orig=types.SimpleNamespace(atracks={1: t}, _read=None), kept=types.SimpleNamespace(hashes={t["offs"][i]: (4096, b"") for i in range(50, 90)}),
                              rep={}, donor_audio={1: (0, "flac")}, voff_a=0.0, repl=mpa_files["wav"])
    out = ma.rebuild(S, 0, 10 ** 9)
    assert sorted(out) == t["offs"][50:90] and all(len(v) == 4096 for v in out.values())
    assert (S.rep["audio"]["1"]["copied"], S.rep["audio"]["1"]["silent"]) == (0, 0)
    full = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", mpa_files["wav"], "-map", "0:a:0", "-c:a", "pcm_s16be", "-f", "data", "-"],
                          capture_output=True, timeout=60).stdout
    assert b"".join(out[o] for o in t["offs"][50:90]) == full[50 * 4096:90 * 4096]


def test_an_audio_entry_with_no_time_base_or_sample_rate_is_left_on_disk():
    kw = dict(sizes=[4096] * 20, tick=1024)
    assert _layout(_entry(b"sowt", 2, 16, 44100), ts=0, **kw) is None  # the mdhd timescale: a divisor of the frame length
    assert _layout(_entry(b"sowt", 2, 16, 0), ts=44100, **kw) is None  # a sample rate of 0 makes a frame of 0 samples


@pytest.mark.parametrize("t, want", [({"key": "mp2"}, True), ({"key": "pcm", "kind": "pcm_s16"}, True), ({"key": "pcm", "kind": "pcm_f32"}, False),
                                     ({"key": "ac3"}, False), ({"key": "aac"}, False), ({"key": "mp3"}, False)])
def test_level_tells_donor_level_whether_the_encoder_takes_integer_samples(monkeypatch, t, want):
    seen = {}
    monkeypatch.setattr(ma.sx, "ffprobe_json", lambda *a, **k: {"streams": [{"channels": 8}]})
    monkeypatch.setattr(ma.sx, "donor_level", lambda *a, **k: seen.update(k) or (None, None))
    S = types.SimpleNamespace(src="o", repl="d", cA=1.0, cB=2.0, voff_a=0.0)
    ma._level(S, {"ordinal": 0, "ch": 2, **t}, 0, {})
    assert seen["int_enc"] is want


def _mp3_samples(mdbs):
    return [bytes([0xFF, 0xFB, 0x90, 0x00, m >> 1, (m & 1) << 7]) + bytes(411) for m in mdbs]


def test_mp3_punch_ends_before_the_frame_that_reads_the_least_back_from_the_punched_ones():
    t = dict(key="mp3", ch=2, rate=44100, sizes=[417] * 300, offs=[1000 + 500 * i for i in range(300)])
    fr = _mp3_samples([0 if i % 5 == 0 else 100 for i in range(300)])
    # sample 179 reads 100 bytes back from the run's last frame, which the rebuild cannot make as the original had it (the
    # sample after the run would decode to silence): the run ends before 175, the last sample after it that reads nothing back
    assert ma.punch(t, lambda i: fr[i], t["offs"][101], t["offs"][179]) == list(range(101, 175))
    assert ma.punch(t, lambda i: fr[i], t["offs"][101], t["offs"][175]) == list(range(101, 175))
    fr = _mp3_samples([100 + (i * 3) % 7 for i in range(300)])  # none reads nothing: the least (100, at i = 0 mod 7) ends it
    assert ma.punch(t, lambda i: fr[i], t["offs"][101], t["offs"][179]) == list(range(101, 175))


def test_mp3_punch_with_samples_the_file_does_not_hold_raises_nothing():
    t = dict(key="mp3", ch=2, rate=44100, sizes=[417] * 300, offs=[1000 + 500 * i for i in range(300)])
    assert ma.punch(t, lambda i: b"", t["offs"][101], t["offs"][179]) == list(range(101, 179))
