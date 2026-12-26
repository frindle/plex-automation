"""The DTS core a rebuilt stretch carries (dcaenc, no extension): its header against the original's track, its delay, the
5.1 it folds a 7.1 donor into, and the parser's cut of core plus extension substreams. Audio encodes only (no clips)."""
import array
import math
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))
import pytest  # noqa: E402
from tiering.offload import audunits, stitch  # noqa: E402

FIELDS = [("sync", 32), ("ftype", 1), ("short", 5), ("cpf", 1), ("nblks", 7), ("fsize", 14), ("amode", 6), ("sfreq", 4), ("rate", 5)]
SFREQ = {48000: 13, 44100: 8}  # the core header's sampling frequency codes


def ff(*a):
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *a], capture_output=True)
    if b"Unknown encoder" in r.stderr or b"Encoder (codec dca) not found" in r.stderr:
        pytest.skip("this ffmpeg has no dca encoder")
    assert r.returncode == 0, r.stderr[:300]
    return r.stdout


def header(b):
    n, pos, out = int.from_bytes(b[:12], "big"), 0, {}
    for name, k in FIELDS:
        pos += k
        out[name] = n >> (96 - pos) & ((1 << k) - 1)
    return out


def pcm(path, ch):
    a = array.array("i")
    a.frombytes(ff("-i", str(path), "-f", "s32le", "-"))
    return [a[i::ch] for i in range(ch)]


def encode(tmp, t, ch, secs=2):
    """the track's encode as aux_cmd makes it: tones on each of ch channels at the original's rate, to a raw DTS stream"""
    lay = {6: "5.1", 8: "7.1"}[ch]
    ins = [x for i in range(ch) for x in ("-f", "lavfi", "-i", "sine=f=%d:r=%d:d=%d" % (300 * (i + 1), t["rate"], secs))]
    fc = "".join("[%d:a]" % i for i in range(ch)) + "amerge=inputs=%d,aformat=sample_fmts=s32:channel_layouts=%s" % (ch, lay)
    k = stitch.fixed_kbps(t)
    out = tmp / "o.dts"
    ff(*ins, "-filter_complex", fc, "-c:a", "dca", "-strict", "-2", "-ar", str(stitch.enc_rate(t)), "-ac", str(stitch.enc_ch(t)),
       "-b:a", str(min(k, key=lambda x: abs(x * 1000 - 3843453)) * 1000), "-f", "dts", str(out))
    return out


@pytest.mark.parametrize("ch,rate", [(6, 48000), (6, 96000), (6, 192000), (8, 48000), (8, 96000), (6, 88200), (6, 176400)])
def test_core_is_5_1_at_the_cores_own_rate_with_whole_512_sample_frames(tmp_path, ch, rate):
    t = {"codec": "A_DTS", "ch": ch, "rate": float(rate)}
    p = encode(tmp_path, t, ch)
    b, fr = p.read_bytes(), []
    while len(b) > 12:
        fr.append(header(b))
        b = b[fr[-1]["fsize"] + 1:]
    assert {f["sfreq"] for f in fr} == {SFREQ[48000 if rate % 48000 == 0 else 44100]}  # 88.2 and 176.4 kHz: a 44.1 kHz core
    assert {f["nblks"] for f in fr} == {15} and {f["amode"] for f in fr} == {9}  # 16 blocks of 32 samples; 3/2 channels (+ the LFE flag)
    o = pcm(p, 6)  # the decoder gives 6 channels whatever the original's count
    assert len(o[0]) == 512 * len(fr)


def test_core_decodes_on_through_a_change_of_frame_size(tmp_path):
    """the encode's frames are not the original core's size (its 1509 kbit/s core is 2013 bytes, ours 2048): the decoder takes the join"""
    fr = {}
    for kb in (768, 1536):
        ins = [x for i in range(6) for x in ("-f", "lavfi", "-i", "sine=f=%d:r=48000:d=1" % (300 * (i + 1)))]
        ff(*ins, "-filter_complex", "".join("[%d:a]" % i for i in range(6)) + "amerge=inputs=6,aformat=sample_fmts=s32:channel_layouts=5.1",
           "-c:a", "dca", "-strict", "-2", "-b:a", str(kb * 1000), "-f", "dts", str(tmp_path / ("%d.dts" % kb)))
        b, fr[kb] = (tmp_path / ("%d.dts" % kb)).read_bytes(), []
        while len(b) > 12:
            n = header(b)["fsize"] + 1
            fr[kb].append(b[:n])
            b = b[n:]
    seq = fr[768][2:20] + fr[1536][20:40] + fr[768][40:60] + fr[1536][60:80]
    (tmp_path / "s.dts").write_bytes(b"".join(seq))
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "warning", "-i", str(tmp_path / "s.dts"), "-f", "s32le", "-"], capture_output=True)
    assert r.returncode == 0 and len(r.stdout) // 24 == 512 * len(seq) and b"rror" not in r.stderr


def burst(i, lfe):
    f, w = (60, 0.04) if lfe else (1000 + 100 * i, 0.006)  # a Hann windowed tone at 0.3 s: its centre of energy is its place in time
    return "if(between(t,0.3,%s),0.5*sin(2*PI*%d*t)*pow(sin(PI*(t-0.3)/%s),2),0)" % (0.3 + w, f, w)


def test_core_is_delayed_by_the_encoders_own_512_samples_on_every_channel(tmp_path):
    ex = "|".join(burst(i, i == 3) for i in range(6)).replace(",", "\\,")
    ff("-f", "lavfi", "-i", "aevalsrc=%s:s=48000:d=1:c=5.1" % ex, "-af", "aformat=sample_fmts=s32", str(tmp_path / "in.wav"))
    ff("-i", str(tmp_path / "in.wav"), "-c:a", "dca", "-strict", "-2", "-b:a", "1536000", str(tmp_path / "o.mka"))

    def centre(x):
        w = [float(v) ** 2 for v in x[14400:24000]]
        return sum((14400 + i) * v for i, v in enumerate(w)) / sum(w)
    a, b = pcm(tmp_path / "in.wav", 6), pcm(tmp_path / "o.mka", 6)
    d = [centre(b[c]) - centre(a[c]) for c in range(6)]
    assert [round(x) for i, x in enumerate(d) if i != 3] == [stitch.ENC_DELAY["dca"]] * 5
    assert abs(d[3] - stitch.ENC_DELAY["dca"]) < 144  # the LFE's own filters: measured 103 samples (2.1 ms) early, a 60 Hz phase of 46 degrees


def test_7_1_donor_folds_into_5_1_channel_by_channel_without_leaks(tmp_path):
    """donor_level's downmix (swresample's, integer): every 7.1 channel lands in its own 5.1 place, the front, centre and LFE alike"""
    gains = []
    for i in range(8):
        ex = "|".join("0.5*sin(2*PI*1000*t)" if j == i else "0" for j in range(8))
        ff("-f", "lavfi", "-i", "aevalsrc=%s:s=48000:d=0.5:c=7.1" % ex, "-af", "aformat=sample_fmts=s32:channel_layouts=5.1", str(tmp_path / "d.wav"))
        gains.append([math.sqrt(sum((v / 2 ** 31) ** 2 for v in c) / len(c)) / 0.35355 for c in pcm(tmp_path / "d.wav", 6)])
    to = [0, 1, 2, 3, 4, 5, 4, 5]  # 7.1 FL FR FC LFE BL BR SL SR -> 5.1 FL FR FC LFE SL SR
    assert all(g[to[i]] > 0.3 and sum(x for k, x in enumerate(g) if k != to[i]) < 1e-3 for i, g in enumerate(gains))
    assert max(g[to[i]] for i, g in enumerate(gains[:4])) == pytest.approx(min(g[to[i]] for i, g in enumerate(gains[:4])), abs=0.01)


def test_enc_rate_of_a_dts_core():
    r = lambda x: stitch.enc_rate({"codec": "A_DTS", "rate": float(x), "ch": 6})  # noqa: E731
    assert [r(x) for x in (44100, 48000, 88200, 96000, 176400, 192000)] == [44100, 48000, 44100, 48000, 44100, 48000]


def core(n, size):
    return audunits.DTS_SYNC + ((size - 1) << 20).to_bytes(6, "big") + bytes([n]) * (size - 10)


def ext(size, size_type=0, idx=0):
    hb, sb = (8, 16) if size_type == 0 else (12, 20)
    v = idx << 38 | size_type << 37 | 12 << (37 - hb) | (size - 1) << (37 - hb - sb)
    return audunits.DTS_EXT_SYNC + v.to_bytes(6, "big") + ((audunits.DTS_SYNC + b"\1") * size)[:size - 10]  # core syncs inside


@pytest.mark.parametrize("units", [
    [core(1, 2013) + ext(9000), core(2, 2013) + ext(12000)],  # an extension several times the core (DTS:X, MA at 24 bit)
    [core(1, 2013) + ext(70000, 1), core(2, 2013) + ext(300, 1)],  # the 12 + 20 bit size fields
    [core(1, 2013) + ext(5000) + ext(3000, idx=1), core(2, 2013) + ext(400)],  # two extension substreams behind one core
    [core(1, 2013) + ext(5000), core(2, 2013), core(3, 1006) + ext(8000)],  # a frame with no extension between, a half rate core
    [core(1, 2013) + ext(5000)[:100] + audunits.DTS_SYNC + audunits.DTS_EXT_SYNC + bytes(4892)],  # sync words inside the payload
])
def test_dts_hd_units_are_cut_whole_at_every_size(units):
    assert audunits.split("A_DTS", b"".join(units)) == units
    assert audunits.split("A_DTS", b"".join(units[:1])) == units[:1]
