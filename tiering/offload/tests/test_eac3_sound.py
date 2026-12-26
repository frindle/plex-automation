"""E-AC-3 sound of a rebuilt stretch: the encoded frames must be the frames around the gap in everything a decoder or a receiver
sees, the stretch must start with the audio behind it, and the donors of other kinds must come out at the original's level.
The plan's closures need a whole mkv: these tests run the same steps on the same module functions, on synthetic sound."""
import array
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))
import pytest  # noqa: E402

from tiering.offload import stitch  # noqa: E402

T = {"codec": "A_EAC3", "ch": 6, "rate": 48000, "private": b"", "number": 1, "type": 2}
FRAME = 1536


def ff(*a):
    a = list(a)
    if a[-1].endswith(".mkv"):
        a.insert(-1, "-vn")
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "warning", "-y", *a], capture_output=True)
    if r.returncode:
        pytest.skip("ffmpeg cannot do this here: %s" % r.stderr[:200].decode(errors="replace"))
    return r.stdout, r.stderr.decode(errors="replace")


def noise(tmp, secs=6, ch=6, name="src.wav"):
    p = str(tmp / name)
    ins = []
    for i in range(ch):
        ins += ["-f", "lavfi", "-i", "anoisesrc=r=48000:d=%s:a=0.3:c=pink:seed=%d" % (secs, i + 1)]
    ff(*ins, "-filter_complex", "amerge=inputs=%d" % ch, "-c:a", "pcm_f32le", p)
    return p


def eac3(tmp, src, name, kbps, dn=None, codec="eac3"):
    p = str(tmp / name)
    ff("-i", src, "-c:a", codec, "-b:a", "%dk" % kbps, *(["-dialnorm", str(dn)] if dn else []), p)
    return p


def packets(path):
    m, pk = stitch.read_stream(path)
    m.f.close()
    return pk


def fields(f):
    """what a decoder must see unchanged: stream type, substream id, size, rate code, blocks, channel mode, LFE, bsid, dialnorm"""
    return {"strm": f[2] >> 6, "sid": f[2] >> 3 & 7, "size": len(f), "fscod": f[4] >> 6, "blk": f[4] >> 4 & 3, "acmod": f[4] >> 1 & 7,
            "lfe": f[4] & 1, "bsid": f[5] >> 3, "dn": (f[5] & 7) << 2 | f[6] >> 6}


def encode(tmp, donor, ss, dur, data, name="e.mkv", af=None):
    """what aux_cmd and aux_make make of donor audio stream 0: ffmpeg's command with the options the plan adds"""
    m, a = stitch.aux_map(T, 0, af, {})
    out = str(tmp / name)
    cmd = ["-ss", "%.6f" % ss, "-t", "%.6f" % dur, "-i", donor, "-strict", "-2", *m, *(["-af", a] if a else []),
           *stitch.eac3_opts(data), out]
    ff(*cmd)
    return packets(out)


def pcm(path_or_frames, tmp=None):
    if isinstance(path_or_frames, list):
        path = str(tmp / "j.eac3")
        open(path, "wb").write(b"".join(path_or_frames))
    else:
        path = path_or_frames
    out, err = ff("-i", path, "-f", "f32le", "-ac", "6", "-")
    a = array.array("f")
    a.frombytes(out)
    return a, [x for x in err.splitlines() if "Estimating duration" not in x]


@pytest.mark.parametrize("kbps,dn", [(768, -27), (640, None), (448, -24), (1024, -31)])
def test_encoded_frames_are_the_originals_in_everything_a_decoder_sees(tmp_path, kbps, dn):
    src = noise(tmp_path)
    orig = packets(eac3(tmp_path, src, "o.mkv", kbps, dn))
    donor = eac3(tmp_path, src, "d.mkv", 640, -31, "ac3")  # another release's sound: its own rate and dialnorm
    pk = encode(tmp_path, donor, 1.0, 1.0, orig[3][3])
    want = fields(orig[3][3])
    assert want["size"] == kbps * 1000 * FRAME // 48000 // 8 and want["dn"] == -(dn or -31)
    assert len(pk) > 20
    assert all(fields(x[3]) == want for x in pk)


def test_traits_of_the_independent_frame_only(tmp_path):
    f = packets(eac3(tmp_path, noise(tmp_path, 1), "o.mkv", 768, -27))[2][3]
    assert stitch.eac3_traits(f) == (768000, -27)
    assert stitch.eac3_opts(f) == ["-b:a", "768000", "-dialnorm", "-27"]
    dep = bytearray(f)
    dep[2] = dep[2] & 0x3F | 0x40  # a dependent frame leads: no frame that says what the track is
    assert stitch.eac3_traits(bytes(dep)) is None and stitch.eac3_opts(b"") == []


def test_donor_frames_of_another_dialnorm_are_not_copied(tmp_path):
    src = noise(tmp_path, 4)
    per = FRAME / 48000
    pre = [(x[1], 1, x[3], None) for x in packets(eac3(tmp_path, src, "o.mkv", 768, -27))[:40]]

    def donor(dn):
        return [(x[1] + 1.0, 1, x[3], None) for x in packets(eac3(tmp_path, src, "d%d.mkv" % -dn, 768, dn))]

    def tk(s):
        return round(s * 1000)

    lo = pre[-1][0] + per
    out, _e, _p = stitch.frame_copy(pre, donor(-27), 1.0, lo, lo + 0.5, "A_EAC3", tk, lambda x: x / 1000, rate=48000)
    assert out
    with pytest.raises(stitch.ToolError, match="dialnorm -31 dB, the original's -27"):
        stitch.frame_copy(pre, donor(-31), 1.0, lo, lo + 0.5, "A_EAC3", tk, lambda x: x / 1000, rate=48000)


def test_the_gap_gets_exactly_the_lost_frames_and_the_sound_stays_in_place(tmp_path):
    src = noise(tmp_path)
    orig = packets(eac3(tmp_path, src, "o.mkv", 768, -27))
    donor = eac3(tmp_path, src, "d.mkv", 640, -31)
    i0, i1 = 40, 80
    t0, t1 = orig[i0][1], orig[i1][1]
    # the short gap's own call: the encode runs 0.1 s past the gap, the packets after it are the original's
    lead = stitch.enc_lead(T, 0.0) - stitch.enc_pad(T)
    pk = encode(tmp_path, donor, t0 + stitch.enc_lead(T, 0.0), t1 - t0 + 0.1, orig[3][3])
    new = [x[3] for x in orig[:i0]] + [x[3] for x in pk[:i1 - i0]] + [x[3] for x in orig[i1:]]
    assert len(new) == len(orig)
    assert [round(x[1] * 1000) for x in pk[:3]] == [0, 32, 64] and lead != 0
    a, err_a = pcm([x[3] for x in orig], tmp_path)
    b, err_b = pcm(new, tmp_path)
    assert err_a == err_b == [] and len(a) == len(b)

    def err(c, lo, n):  # energy of the difference against the original's own decode, in channel c, from sample lo
        x, y = a[6 * lo + c:6 * (lo + n):6], b[6 * lo + c:6 * (lo + n):6]
        return sum((p - q) ** 2 for p, q in zip(x, y)) / max(sum(p * p for p in x), 1e-12)
    mid = max(err(0, i0 * FRAME + 20000 + 256 * j, 256) for j in range(6))
    # the first block of the stretch has the donor's audio behind it: its overlap with the original's last block cancels
    assert err(0, i0 * FRAME, 256) < 3 * mid + 0.05, (err(0, i0 * FRAME, 256), mid)
    assert err(0, i1 * FRAME - 256, 256) < 3 * mid + 0.05
