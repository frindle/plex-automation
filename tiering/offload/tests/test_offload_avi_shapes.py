"""ops.offload of AVI files of the shapes a library holds (no audio, MP3, two audio streams, OpenDML): the first
real offload of a file shape no test had run crashed after the row write. Synthetic bytes, no encoder."""
import hashlib
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pytest  # noqa: E402
from test_avaudio import make_av, mp3_stream, wfx_mp3  # noqa: E402
from test_avistitch import make_odml, vol, vop  # noqa: E402
from test_ops import MTIME_NS, Env, _punch_supported  # noqa: E402
from tiering.offload import state as st  # noqa: E402
from tiering.offload import subkeep  # noqa: E402

pytestmark = pytest.mark.skipif(not _punch_supported(), reason="filesystem does not support FALLOC_FL_PUNCH_HOLE")

N, FRAME = 120, 600_000
WIDE = False  # co64 chunk offsets (an MP4 over 4 GB)


def video():
    """N frames of FRAME bytes, a keyframe every 10, one VOL; time steps of 1/25 s"""
    out = []
    for i in range(N):
        body = b"\xaa" * (FRAME - 64)
        out.append((vol() if i % 10 == 0 else b"") + vop(0 if i % 10 == 0 else 1, i % 25, body, m=i // 25))
    return out, [int(i % 10 == 0) for i in range(N)]


def odd_video():
    """dropped frames (empty chunks, as Xvid writes for a repeated picture) and odd-sized chunks, which RIFF pads"""
    vch, keys = video()
    return [b"" if i % 7 == 3 else v + b"\x01" * (i & 1) for i, v in enumerate(vch)], keys


def offload(tmp_path, build):
    e = Env(tmp_path, size=1 << 20)
    data = build(e.lib)
    os.utime(e.lib, ns=(MTIME_NS, MTIME_NS))
    e.data, e.sha = data, hashlib.sha256(data).hexdigest()
    e.row["sha256"] = e.sha
    st.upsert(e.db, e.row)
    return e, e.offload()


def done(e, r):
    try:
        assert r.ok, r
        row = st.get(e.db, e.row["id"])
        assert row["state"] == "offloaded" and row["punch_lo"] is not None
        side = subkeep.path_for(e.stub, e.row["id"])
        assert subkeep.load(side, row["punch_lo"], row["punch_hi"], e.sha) is not None
        ev = [x for x in st.events(e.db, e.row["id"]) if x["kind"] == "offload_start"]
        return ev[-1]["detail"]["subs_kept"]
    finally:
        e.db.close()


def test_an_avi_without_audio_offloads(tmp_path):
    vch, keys = video()
    e, r = offload(tmp_path, lambda p: make_av(p, vch, keys, []))
    assert done(e, r)["freed"] > 0


def test_an_avi_with_mp3_offloads(tmp_path):
    vch, keys = video()
    e, r = offload(tmp_path, lambda p: make_av(p, vch, keys, [(wfx_mp3(), 0, 1152, 44100, mp3_stream(2000))]))
    assert done(e, r)["freed"] > 0


def test_an_avi_with_two_audio_streams_offloads(tmp_path):
    vch, keys = video()
    a = (wfx_mp3(), 0, 1152, 44100, mp3_stream(2000))
    e, r = offload(tmp_path, lambda p: make_av(p, vch, keys, [a, a]))
    assert done(e, r)["freed"] > 0


def test_an_avi_with_empty_and_odd_chunks_and_mp3_offloads(tmp_path):
    vch, keys = odd_video()
    e, r = offload(tmp_path, lambda p: make_av(p, vch, keys, [(wfx_mp3(), 0, 1152, 44100, mp3_stream(2001))], 777))
    assert done(e, r)["freed"] > 0


def test_an_avi_with_ac3_and_mp3_streams_offloads(tmp_path):
    from test_avaudio import ac3f
    vch, keys = odd_video()
    ac = (struct.pack("<HHIIHHH", 0x2000, 6, 48000, 48000, 1, 0, 0), 0, 1536, 48000, [ac3f(0, 28, i) for i in range(1500)])
    e, r = offload(tmp_path, lambda p: make_av(p, vch, keys, [ac, (wfx_mp3(), 0, 1152, 44100, mp3_stream(2000))]))
    assert done(e, r)["freed"] > 0


def test_an_opendml_avi_offloads(tmp_path):
    vch, keys = video()
    e, r = offload(tmp_path, lambda p: (make_odml(p, vch, keys, 100), open(p, "rb").read())[1])
    assert done(e, r)["freed"] > 0


# ---------------------------------------------------------------- MP4

def box(t, *kids):
    b = b"".join(kids)
    return (len(b) + 8).to_bytes(4, "big") + t + b


def fbox(t, ver, *kids):
    return box(t, ver.to_bytes(4, "big"), *kids)


def u32(*v):
    return b"".join(x.to_bytes(4, "big") for x in v)


def sps():
    s = "".join(format(x, "b").rjust(w, "0") for x, w in [(100, 8), (0, 8), (40, 8)])
    ue = lambda v: format(v + 1, "b").rjust(2 * (v + 1).bit_length() - 1, "0")  # noqa: E731
    s += ue(0) + ue(1) + ue(0) + ue(0) + "0" + "0" + ue(0) + ue(2) + ue(1) + "0" + ue(3) + ue(2) + "1" + "1" + "0" + "0" + "1"
    s += "0" * (-len(s) % 8)
    return b"\x67" + int(s, 2).to_bytes(len(s) // 8, "big")


def ac3(n):
    from test_avaudio import ac3f
    return [ac3f(0, 28, i) for i in range(n)]  # 1536-byte frames


def trak(tid, kind, ts, entry, sizes, offs, tick, sync=None):
    stbl = box(b"stbl", fbox(b"stsd", 0, u32(1), entry), fbox(b"stts", 0, u32(1, len(sizes), tick)),
               fbox(b"stsc", 0, u32(1, 1, 1, 1)), fbox(b"stsz", 0, u32(0, len(sizes)), u32(*sizes)),
               fbox(b"co64", 0, u32(len(offs)), b"".join(o.to_bytes(8, "big") for o in offs)) if WIDE else fbox(b"stco", 0, u32(len(offs)), u32(*offs)),
               fbox(b"stss", 0, u32(len(sync)), u32(*[s + 1 for s in sync])) if sync else b"")
    return box(b"trak", fbox(b"tkhd", 3, u32(0, 0, tid, 0, 0), bytes(60)),
               box(b"mdia", fbox(b"mdhd", 0, u32(0, 0, ts, 0), b"\x55\xc4\x00\x00"), fbox(b"hdlr", 0, u32(0), kind, bytes(13)),
               box(b"minf", stbl)))


def make_mp4(path, naud, kept_codec=False, moov_first=False, rpu=None):
    """H.264 video (an IDR every 10 samples), naud AC-3 tracks; one sample a chunk, in time order, moov at the end"""
    vs = []
    for i in range(N):
        nal = (b"\x65" if i % 10 == 0 else b"\x41") + b"\xaa" * (FRAME - 5)
        vs.append(len(nal).to_bytes(4, "big") + nal + (len(rpu(i)).to_bytes(4, "big") + rpu(i) if rpu else b""))
    nfr = N * 48000 // 25 // 1536
    mdat, vo, ao, pos = b"", [], [[] for _ in range(naud)], 0
    head = box(b"ftyp", b"isom", u32(0), b"isom")
    frames = ac3(nfr)
    j = 0
    for i, v in enumerate(vs):
        while j < nfr and j * 1536 * 25 <= i * 48000:
            for a in range(naud):
                ao[a].append(pos)
                mdat += frames[j]
                pos += 1536
            j += 1
        vo.append(pos)
        mdat += v
        pos += len(v)
    while j < nfr:
        for a in range(naud):
            ao[a].append(pos)
            mdat += frames[j]
            pos += 1536
        j += 1
    avc = box(b"avc1", bytes(6), u32(1)[2:], bytes(16), (64).to_bytes(2, "big"), (48).to_bytes(2, "big"), u32(0x480000, 0x480000, 0),
              (1).to_bytes(2, "big"), bytes(32), (24).to_bytes(2, "big"), b"\xff\xff",
              box(b"avcC", bytes([1, 100, 0, 40, 0xFF, 0xE1]), len(sps()).to_bytes(2, "big"), sps(), b"\x01\x00\x02\x68\xee"))
    ac = box(b"ac-3" if not kept_codec else b"dtsc", bytes(6), u32(1)[2:], bytes(8), (6).to_bytes(2, "big"), (16).to_bytes(2, "big"), bytes(4),
             u32(48000 << 16), box(b"dac3", b"\x10\x3c\x40"))

    def moov(base):
        t = [trak(1, b"vide", 25, avc, [len(v) for v in vs], [base + o for o in vo], 1, [i for i in range(N) if i % 10 == 0])]
        t += [trak(2 + a, b"soun", 48000, ac, [1536] * nfr, [base + o for o in ao[a]], 1536) for a in range(naud)]
        return box(b"moov", fbox(b"mvhd", 0, bytes(96)), *t)
    mdat_box = box(b"mdat", mdat)
    if moov_first:
        m = len(moov(0))
        data = head + moov(len(head) + m + 8) + mdat_box
    else:
        data = head + mdat_box + moov(len(head) + 8)
    with open(path, "wb") as f:
        f.write(data)
    return data


@pytest.mark.parametrize("naud,kept_codec,moov_first", [(0, False, False), (1, False, False), (2, False, False), (1, True, False),
                                                        (1, False, True), (0, False, True)])
def test_an_mp4_offloads(tmp_path, naud, kept_codec, moov_first):
    e, r = offload(tmp_path, lambda p: make_mp4(p, naud, kept_codec, moov_first))
    assert done(e, r)["freed"] > 0


def test_an_mp4_with_64_bit_chunk_offsets_offloads(tmp_path, monkeypatch):
    monkeypatch.setitem(globals(), "WIDE", True)
    e, r = offload(tmp_path, lambda p: make_mp4(p, 2))
    assert done(e, r)["freed"] > 0


def test_an_mp4_video_track_with_a_zero_timescale_is_refused_as_unreadable(tmp_path):
    from tiering.offload import mp4stitch
    p = tmp_path / "z.mp4"
    b = make_mp4(str(p), 0)
    i = b.index(b"mdhd") + 16  # the timescale: after the type, version and flags, creation and modification times
    p.write_bytes(b[:i] + bytes(4) + b[i + 4:])
    with pytest.raises(ValueError, match="timescale"):
        mp4stitch.Mp4Layout(str(p))
    assert mp4stitch.blockers(str(p)).startswith("mp4 stitch cannot read")
