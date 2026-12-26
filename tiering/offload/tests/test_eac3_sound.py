"""E-AC-3 sound of a rebuilt stretch: the encoded frames must be the frames around the gap in everything a decoder or a receiver
sees, the stretch must start with the audio behind it, and the donors of other kinds must come out at the original's level.
The plan's closures need a whole mkv: these tests run the same steps on the same module functions, on synthetic sound."""
import array
import inspect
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


def test_an_ac3_core_with_a_dependent_frame_gives_no_traits(tmp_path):
    ac3 = packets(eac3(tmp_path, noise(tmp_path), "o.mkv", 640, -27, "ac3"))
    dep = bytearray(packets(eac3(tmp_path, noise(tmp_path, 1), "d.mkv", 640, -27))[2][3])
    dep[2] = dep[2] & 0x3F | 0x40
    assert len(ac3) > 150
    # bytes 2-3 of an AC-3 header are a CRC: read as E-AC-3 fields about one packet in four looked like an independent frame
    assert [stitch.eac3_opts(x[3] + bytes(dep)) for x in ac3] == [[]] * len(ac3)


def test_the_original_values_come_from_after_the_gap_else_from_before_it(tmp_path):
    src = noise(tmp_path, 1)
    a = packets(eac3(tmp_path, src, "a.mkv", 768, -27))[2][3]
    b = packets(eac3(tmp_path, src, "b.mkv", 640, -24))[2][3]
    pre = lambda: [(0.0, 0, b"", None), (1.0, 0, a, None)]  # noqa: E731
    assert stitch.eac3_own(1, (0, 0, 0, [(2, 0, 0, b"")]), pre) == stitch.eac3_opts(a)  # a cluster without this track
    assert stitch.eac3_own(1, None, pre) == stitch.eac3_opts(a) != []  # no cluster after the gap
    assert stitch.eac3_own(1, (0, 0, 0, [(1, 0, 0, b)]), pre) == stitch.eac3_opts(b)
    assert stitch.eac3_own(1, None, lambda: []) == []


def test_the_plan_gives_the_encode_the_originals_own_values():
    # _plan's closures need a whole mkv and a replacement: the line that applies the values is checked in the source
    assert 'own = eac3_own(t["number"], nxt, ' in inspect.getsource(stitch._plan)


def crc_clean(frames, tmp):
    p = str(tmp / "c.eac3")
    open(p, "wb").write(b"".join(frames))
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-err_detect", "crccheck+explode", "-i", p, "-f", "null", "-"],
                          capture_output=True).returncode == 0


def test_donor_frames_of_another_dialnorm_are_copied_with_the_originals(tmp_path):
    src = noise(tmp_path, 4)
    per = FRAME / 48000
    pre = [(x[1], 1, x[3], None) for x in packets(eac3(tmp_path, src, "o.mkv", 768, -27))[:40]]

    def donor(dn):
        return [(x[1] + 1.0, 1, x[3], None) for x in packets(eac3(tmp_path, src, "d%d.mkv" % -dn, 768, dn))]

    def tk(s):
        return round(s * 1000)

    lo = pre[-1][0] + per

    def copy(d):
        return stitch.frame_copy(pre, d, 1.0, lo, lo + 0.5, "A_EAC3", tk, lambda x: x / 1000, rate=48000)[0]
    own = copy(donor(-27))
    assert own and {stitch.eac3_traits(x[1]) for x in own} == {(768000, -27)}
    # frames with the bytes 5838 in their sound data (no container: the length does not fit) are patched like the rest
    dj = [(g, k, x[:100] + b"\x58\x38\xff\xff" + x[104:] if i % 5 == 3 else x, d) for i, (g, k, x, d) in enumerate(donor(-31))]
    out = copy(dj)
    assert len(out) == len(own) and {stitch.eac3_traits(x[1]) for x in out} == {(768000, -27)}
    assert all(fields(x[1]) | {"dn": 0} == fields(y[1]) | {"dn": 0} for x, y in zip(out, own)) and crc_clean([x[1] for x in out], tmp_path)
    # a frame with an EMDF container (Atmos): unknown whether its protection covers the header, so the copy stays as it is
    joc = [(g, k, x[:-60] + b"\x58\x38" + (54).to_bytes(2, "big") + x[-56:] if i % 8 == 5 else x, d) for i, (g, k, x, d) in enumerate(dj)]
    kept = copy(joc)
    assert kept and {x[1] for x in kept} <= {y[2] for y in joc} and {stitch.eac3_traits(x[1]) for x in kept} == {(768000, -31)}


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
