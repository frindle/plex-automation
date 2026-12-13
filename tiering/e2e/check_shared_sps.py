"""Run inside the tiering image (stdin to `python -I -`): slices libx265 wrote, rewritten by stitch.set_ids to
decode with an original's SPS that has a short-term set (a second PPS and one bit in each slice with a POC,
ids["rps"]), decode in the image's ffmpeg to the same pictures, cleanly; left as they are, they do not.
Exits non-zero when that fails."""
import hashlib
import os
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, "/app")
from offload import stitch as st  # noqa: E402

C = "V_MPEGH/ISO/HEVC"
tmp = tempfile.mkdtemp()


def typ(n):
    return (n[0] >> 1) & 0x3F


def nals(b):
    return [p.rstrip(b"\x00") for p in re.split(rb"\x00\x00\x01", b) if p.rstrip(b"\x00")]


def decode(ns):
    path = os.path.join(tmp, "d.hevc")
    with open(path, "wb") as f:
        f.write(b"".join(b"\x00\x00\x00\x01" + n for n in ns))
    r = subprocess.run(["ffmpeg", "-v", "error", "-f", "hevc", "-i", path, "-f", "rawvideo", "-pix_fmt", "yuv420p",
                        "-"], capture_output=True)
    return r.returncode, hashlib.sha256(r.stdout).hexdigest(), len(r.stdout), r.stderr.decode("utf-8", "replace")[-300:]


def with_one_set(sps):
    """sps with one short-term set (one picture back, used) where libx265 writes none"""
    pos, tail = {}, st._sps_tail

    def spy(r, f):
        pos["i"] = r.i
        return tail(r, f)
    st._sps_tail = spy
    try:
        st.hevc_sps_fields(sps)
    finally:
        st._sps_tail = tail
    rb = st._unesc(sps[2:])
    one = st._splice_bits(rb, pos["i"], pos["i"] + 1, [st._ue(1), st._ue(1), st._ue(0), st._ue(0), (1, 1)])
    return sps[:2] + st._esc(one)


for gop in ("open-gop=1", "open-gop=0"):  # CRA keyframes with leading pictures, then IDR ones
    src = os.path.join(tmp, "x.hevc")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=24:d=4", "-c:v",
                    "libx265", "-preset", "superfast", "-pix_fmt", "yuv420p", "-x265-params",
                    "keyint=24:min-keyint=24:bframes=3:log-level=error:" + gop, "-f", "hevc", src], check=True)
    ours = nals(open(src, "rb").read())
    sps = next(n for n in ours if typ(n) == 33)
    nf = st.hevc_sps_fields(sps)
    assert "stop" not in nf and nf["num_st_rps"] == 0, nf
    sps1 = with_one_set(sps)
    of = st.hevc_sps_fields(sps1)
    assert of["num_st_rps"] == 1 and of["st_rps"] == ((((-1, 1),), ()),), of
    assert st.sps_share_why(of, nf) == [], st.sps_share_why(of, nf)
    want = decode(ours)
    assert want[0] == 0 and want[2] == 96 * 320 * 240 * 3 // 2 and not want[3], want
    ids = {"vps": 1, "sps": of["sps_id"], "pps": 15, "pps2": 7, "share": True, "rps": of["log2_max_poc_lsb"]}
    moved = list(st.split_nals(st.set_ids(C, st.length_prefixed(ours, 4), 4, ids), 4))
    pps_n = sum(typ(n) == 34 for n in ours)  # a raw stream repeats its sets at each keyframe
    assert sorted({typ(n) for n in moved} & {32, 33, 34}) == [34] and sum(typ(n) == 34 for n in moved) == 2 * pps_n
    got = decode([n for n in ours if typ(n) == 32] + [sps1] + moved)
    assert got == want, (gop, got, want)
    bad = decode([n if typ(n) != 33 else sps1 for n in ours])  # the slices as libx265 wrote them
    assert bad != want, (gop, "the unedited slices decoded with the set too: this check proves nothing")
    print("shared SPS with a short-term set ok:", gop, "%d NAL units" % len(moved))
