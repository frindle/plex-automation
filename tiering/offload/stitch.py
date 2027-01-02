"""PROOF TOOL, not wired into the runner: rebuild a byte range of a Matroska file from another upload.

Idea: when the remote copy of an offloaded file dies, the player could keep reading the SAME file if
the missing range [A,B) were filled with bytes rebuilt from a different upload of the same movie,
packed into exactly that range so the original's seek index (Cues) and everything after still line up.
This tool shows offline that this is possible. It writes `stitched.mkv` (original bytes, [A,B) replaced)
plus `report.json`. With `--lost` it never reads [A,B): rates come from the intact minute before A, frame
times from the constant frame grid around the gap, and the other tracks' ranges from the packets stored
next to it. `--synth-lost` proves that: it builds from a copy with [A,B) zeroed and checks against the
real original.

Run (inside the container, cwd /app):
  python3 -m offload.stitch --orig O.mkv --repl R.mkv --t0 600 --len 60 --out DIR
  python3 -m offload.stitch --orig O.mkv --t0 600 --len 60 --out DIR --synth-shift 12 [--synth-copy] [--synth-lost]

Per track the rebuild strategy is `copy` first (the replacement carries the same elementary stream:
its packets are moved over untouched, which keeps Dolby Vision, Atmos, TrueHD, DTS-HD, PGS exactly)
and `encode` as the fallback (re-encode to the original's format into the same byte budget).
`report.json` lists per track what an encode loses. Containers: `MkvLayout` is the container layer
(parse, cue positions, cluster packing with Void). MP4 goes to mp4stitch (`Mp4Layout`)
(per-sample sizes from stsz, filler-NAL padding, frame types matched by a qpfile): "mp4: not in this
phase". Stdlib plus the ffmpeg and ffprobe CLIs only.
"""
from __future__ import annotations

import argparse
import base64
import bisect
import contextlib
import functools
import glob
import hashlib
import json
import logging
import math
import os
import re
import resource
import shutil
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from array import array
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from fractions import Fraction
from itertools import accumulate, islice
from operator import mul
from types import SimpleNamespace

from . import audunits

log = logging.getLogger("tiering.stitch")

NS = 1_000_000_000
SOUND_MIN_FRAC = 0.5  # a first sound track shorter than this share of the picture is damaged: credits and trailing silence end within a few percent
CUE_HOLE_MAX_S = 60      # widest stretch the video cues may skip before a file is held local
END_KEEP_BYTES, END_KEEP_FRAC = 1 << 30, 0.05  # most a file may keep local behind its last cue, when the cues stop early
MIN_CONF = 0.35          # alignment refused below this normalised correlation
MAX_DRIFT_S = 0.040      # audio offset after the gap may differ this much from the one before it
MAX_RETRY = 5            # per-interval lower-bitrate re-encodes
LIVE_RAMP_S = (4.0, 8.0, 12.0, 12.0, 16.0, 16.0, 20.0, 24.0)  # a live 4K hot take starts on short pieces: the viewer waits for whole ones
LIVE_RAMP_MIN_W = 2560
CHUNK_S = 30.0           # video is encoded in chunks of whole cue intervals, each at its own rate
RUN_RATIO = 0.6          # a chunk's encode is split where an interval's room falls under this share of another's in its run
FILL_MIN = 0.95          # an interval whose picture fills less of its room than this gets a richer encode (4K 10-bit lab: SSIM 0.9784 mean / 0.9404 worst second -> 0.9869 / 0.9826)
FILL_TARGET = 0.97       # share of its room a richer encode aims at (same lab)
FILL_PASSES = 5          # most asking rounds of an interval run (refill; same lab)
FILL_STEP = 2.5          # most one round raises the rate (same lab)
LIVE_SIDE = 2              # encodes a live piece runs side by side on the GPU: 4K takes a quarter less time than one by one, three gain no more (lab 4619)
LIVE0_MIN, LIVE0_TARGET, LIVE0_STEP = 0.8, 0.92, 1.8  # a live rebuild's round 0: deploy 71's one pass, which ran at 1.88x realtime live on a 4K row
COPY_MIN_MATCH = 0.95    # share of the original's packets found again in the replacement
COPY_MIN_PKTS = {1: 20, 2: 20, 17: 3}
HASH_WINDOW_S = 60.0
SOUND_MIN_S = 10.0       # the least sound before a gap the audio match takes (find_offset) ...
SEAM_AUDIO_MAX_S = 5.0   # ... and the most seconds beside the gap it is not read in (an MP4's sound stored behind its picture)
BEFORE_GAP_S = SOUND_MIN_S + SEAM_AUDIO_MAX_S  # so a live rebuild needs this much of our own file before a gap (lost_model: 5 s)
ALIGN_S = 90.0           # the audio match's whole window before the gap
QUICK_ALIGN_S = 20.0     # the audio match tries this much before the gap first ...
QUICK_CONF = 0.6         # ... and keeps it only this clear and confirmed after the gap
AUX_BLOCK_S = 900.0      # a longer gap gets the other tracks' packets and each chunk's rate as its pieces are built
AUX_PIECE_S = 300.0      # ... in blocks of whole video chunks, each about this long
AUX_RAMP_S = (4.0, 8.0, 24.0, 60.0, 120.0)  # a live ramp's first blocks are short: the viewer's first piece waits for its block
AUX_KEEP = 2             # blocks kept in memory at once
PRE_ROLL_S = 2.0         # the encode of a block starts this long before it: the encoder has settled by its first packet
# libx265 sizes its thread pool from libnuma, which a container without CAP_SYS_NICE may not ask (Docker's
# default seccomp refuses the NUMA calls): it then builds no pool and encodes on about one thread (live
# test 12-13: 0.25x realtime, 0.99x given pools=16:frame-threads=4). So every libx265 encode names its pool.
# One 1080p encode tops out near 1.1x whatever its pool (22, 44 or 64 threads alike); encodes side by side
# add up (2 of 11 threads: 1.95x, 3 of 8: 2.5x). Four of 11 keep half of the 88-thread host for Plex.
X265_POOL = 11           # threads of one encode's pool (at most the CPUs this process may use)
X265_FRAME_THREADS = 4   # pictures one encode works on at once
X265_JOBS = 4            # cue intervals of a chunk libx265 encodes at once, each on its own (enc_intervals)
ENC_TIMEOUT_S = (300, 10)  # a video encode still running after 300 s + 10 s per media second is hung, not slow (x265 3.5 hung after its last frame on claude-sandbox 12-18): a failed encode, tried again


def cpu_encode() -> bool:
    """TIERING_CPU_ENCODE=1 lets tiering encode video on the CPU. Off by default: parallel libx265 live
    rebuilds took every core and the host reached 105 C, so only Quick Sync (the Intel chip's own video unit)
    may encode video. A separate graphics card is never used: it belongs to other work. Read at call time so a test can switch it."""
    return os.environ.get("TIERING_CPU_ENCODE", "0") == "1"


def is_cpu_enc(enc) -> bool:
    return not str(enc or "").endswith("_qsv")


CPU_OFF = "CPU video encodes are off (TIERING_CPU_ENCODE)"

# EBML element ids
EBML_HDR, SEGMENT, SEEKHEAD, SEEK, SEEKID, SEEKPOS = 0x1A45DFA3, 0x18538067, 0x114D9B74, 0x4DBB, 0x53AB, 0x53AC
INFO, TSCALE, DURATION = 0x1549A966, 0x2AD7B1, 0x4489
TRACKS, TRACKENTRY, TRACKNUMBER, TRACKTYPE, CODECID, CODECPRIVATE = 0x1654AE6B, 0xAE, 0xD7, 0x83, 0x86, 0x63A2
DEFDUR, LANGUAGE, LANGBCP47, VIDEO, PIXW, PIXH = 0x23E383, 0x22B59C, 0x22B59D, 0xE0, 0xB0, 0xBA
AUDIO, SAMPFREQ, CHANNELS, BITDEPTH = 0xE1, 0xB5, 0x9F, 0x6264
BLOCKADDMAP, BLOCKADDTYPE, BLOCKADDEXTRA = 0x41E4, 0x41E7, 0x41ED  # where Matroska keeps the dvcC/dvvC/dvwC record
TAGS, TAG, TARGETS, TAGTRACKUID, SIMPLETAG, TAGNAME, TAGSTRING = 0x1254C367, 0x7373, 0x63C0, 0x63C5, 0x67C8, 0x45A3, 0x4487
TRACKUID = 0x73C5
CONTENTENCS, CONTENTENC = 0x6D80, 0x6240  # a track whose blocks are stored encoded: header stripping, zlib, encryption
CUES, CUEPOINT, CUETIME, CUETRACKPOS, CUETRACK, CUECLUSTERPOS = 0x1C53BB6B, 0xBB, 0xB3, 0xB7, 0xF7, 0xF1
CUERELPOS, CUEBLOCKNUM = 0xF0, 0x5378
CLUSTER, TIMESTAMP, SIMPLEBLOCK, BLOCKGROUP, BLOCK, BLOCKDUR, REFBLOCK = 0x1F43B675, 0xE7, 0xA3, 0xA0, 0xA1, 0x9B, 0xFB
VOID, CRC32 = 0xEC, 0xBF


class Unsupported(Exception):
    pass


class Refuse(Exception):
    pass


class JoinRefuse(Refuse):
    """the original's picture at B cannot be joined (junction_at_b): a later cue may be"""


class OrigRefuse(Refuse):
    """the original's own layout around the stretch cannot take a rebuilt one there: no other
    release or encoder changes that (the live stitch does not try them)"""


class ToolError(Exception):
    pass


class NoOrigAudio(ToolError):
    """the original has no sound to match in a window (its track ended, or it reads as silence): no release changes that"""


# ---------------------------------------------------------------- EBML primitives

def vint_len(b0: int) -> int:
    if b0 == 0:
        raise ValueError("bad vint")
    return 9 - b0.bit_length()


def read_id(buf, pos):
    n = vint_len(buf[pos])
    if n > 4 or pos + n > len(buf):
        raise ValueError("bad element id")
    return int.from_bytes(buf[pos:pos + n], "big"), pos + n


def read_size(buf, pos):
    """(value or None for unknown size, next pos)"""
    n = vint_len(buf[pos])
    if pos + n > len(buf):
        raise ValueError("short vint")
    v = int.from_bytes(buf[pos:pos + n], "big") & ((1 << (7 * n)) - 1)
    return (None if v == (1 << (7 * n)) - 1 else v), pos + n


def enc_size(v: int, minlen: int = 1) -> bytes:
    n = minlen
    while v >= (1 << (7 * n)) - 1:
        n += 1
    if n > 8:
        raise ValueError("size too large")
    return ((1 << (7 * n)) | v).to_bytes(n, "big")


def enc_id(i: int) -> bytes:
    return i.to_bytes((i.bit_length() + 7) // 8, "big")


def uint(n: int, minlen: int = 1) -> bytes:
    return n.to_bytes(max(minlen, (n.bit_length() + 7) // 8), "big")


def element(eid: int, payload: bytes, size_len: int = 1) -> bytes:
    return enc_id(eid) + enc_size(len(payload), size_len) + payload


def void(n: int) -> bytes:
    """An EBML Void element of exactly n bytes (n >= 2; no 1-byte element exists)."""
    if n < 2:
        raise ValueError("a Void is at least 2 bytes")
    for ln in range(1, 9):
        p = n - 1 - ln
        if 0 <= p < (1 << (7 * ln)) - 1:
            return b"\xec" + enc_size(p, ln) + bytes(p)
    raise ValueError("void too large")


class Laced(bytes):
    """A laced block's data: the lace header and its frames, as read. `lace` is the block's lacing
    bits (0x02 Xiph, 0x04 fixed, 0x06 EBML), written back with it: without them a player takes the
    lace header and all the frames for one frame (smoke L: E-AC-3 errors through a copied stretch)."""
    lace = 0


def block_bytes(track: int, rel: int, key: bool, data: bytes, dur: int | None = None) -> bytes:
    if not -32768 <= rel <= 32767:
        # the plan's times are wrong, whichever encoder runs: no retry, no other encoder
        raise OrigRefuse("block time does not fit the cluster (%d ticks)" % rel)
    fl = (0x80 if (key and dur is None) else 0) | getattr(data, "lace", 0)
    hdr = enc_size(track) + struct.pack(">hB", rel, fl)
    if dur is None:
        return element(SIMPLEBLOCK, hdr + data)
    return element(BLOCKGROUP, element(BLOCK, hdr + data) + element(BLOCKDUR, uint(dur)))


def cluster_bytes(ts: int, blocks: list, ts_len: int = 1) -> bytes:
    return element(CLUSTER, element(TIMESTAMP, uint(ts, ts_len)) + b"".join(blocks), 4)


def pack_interval(ts: int, blocks: list, avail: int):
    """Cluster plus Void filling exactly `avail` bytes, or None when the cluster does not fit.
    A remainder of 1 is impossible (a Void is >= 2 bytes), so the timestamp gets one more byte."""
    c = cluster_bytes(ts, blocks)
    rem = avail - len(c)
    if rem < 0:
        return None
    if rem == 1:
        c = cluster_bytes(ts, blocks, len(uint(ts)) + 1)
        rem = 0
    return c + (void(rem) if rem else b"")


def ax_order(z):
    """where an other-track packet (track, ticks, data, dur[, key, stored-at ticks]) goes among the blocks: where it is stored
    (a further video track's packets are in decode order, their times are not)"""
    return z[5] if len(z) > 5 else z[1]


def ax_block(ts, z):
    return block_bytes(z[0], z[1] - ts, z[4] if len(z) > 4 else True, z[2], z[3])


def interval_blob(ts: int, vtn: int, vpk_i: list, aux_i: list, avail: int):
    """(the cue interval packed into exactly `avail` bytes or None, its blocks): the video packets vpk_i
    [(ticks, key, data)] with the other tracks' aux_i [(track, ticks, data, dur)] between them by time"""
    ax = sorted(aux_i, key=ax_order)
    blocks, j = [], 0
    for t_, key, data in vpk_i:
        while j < len(ax) and ax_order(ax[j]) <= t_:
            blocks.append(ax_block(ts, ax[j]))
            j += 1
        blocks.append(block_bytes(vtn, t_ - ts, key, data))
    blocks += [ax_block(ts, x) for x in ax[j:]]
    return pack_interval(ts, blocks, avail), blocks


def copy_overflow(ivs, vtn, vpk, aux_by):
    """None when the copied picture fits every cue interval, else (interval, bytes over): the copy has
    no rate to lower, so one interval over its room means the picture must be encoded instead"""
    for i, iv in enumerate(ivs):
        avail = iv["end_pos"] - iv["pos"]
        blob, blocks = interval_blob(iv["t"], vtn, vpk[i], aux_by[i], avail)
        if blob is None:
            return i, len(cluster_bytes(iv["t"], blocks)) - avail
    return None


def block_index(buf, base):
    """[(cluster_pos, cluster_data_pos, block_element_pos, track, abs_ticks)] of the clusters in buf, with
    absolute positions when buf starts at file offset base"""
    out, lo = [], 0
    while lo < len(buf):
        eid, p = read_id(buf, lo)
        size, p = read_size(buf, p)
        end = len(buf) if size is None else p + size
        if eid == CLUSTER:
            ts, q = 0, p
            while q < end:
                e, a = read_id(buf, q)
                n, a = read_size(buf, a)
                z = a + n
                if e == TIMESTAMP:
                    ts = _u(buf[a:z])
                elif e in (SIMPLEBLOCK, BLOCKGROUP):
                    blk = a if e == SIMPLEBLOCK else next((a2 for e2, a2, _ in children(buf, a, z) if e2 == BLOCK), None)
                    if blk is not None:
                        tr, r = read_size(buf, blk)
                        out.append((base + lo, base + p, base + q, tr, ts + int.from_bytes(buf[r:r + 2], "big", signed=True)))
                q = z
        lo = end
    return out


def lead_voids(buf, base, track, times):
    """byte patches that turn the blocks of track at times (abs ticks) in the clusters of buf (at file offset base) into
    Voids of their own size: the element id (SimpleBlock 0xA3, BlockGroup 0xA0) becomes 0xEC, so every demuxer skips
    them and no byte moves. H.264 has no BLA: the leading pictures of an open-GOP I at B would still be decoded and
    shown next to the rebuilt pictures in their slots (one frame too many). They are non-reference (junction_at_b)."""
    want = set(times)
    hit = [(ep, t) for _cp, _dp, ep, tr, t in block_index(buf, base) if tr == track and t in want]
    if sorted(t for _e, t in hit) != sorted(want):
        raise ToolError("a leading picture after B was not found in its cluster")
    return [(ep, VOID) for ep, _t in hit]


def seam_voids(buf, base, track, first=0, last=0):
    """byte patches that void (as lead_voids) the first `first` and the last `last` blocks of track in the clusters of buf
    (at file offset base). By place in the file, not by tick or bytes: TrueHD units share ms ticks and repeat bytes."""
    hit = [ep for _cp, _dp, ep, tr, _t in block_index(buf, base) if tr == track]
    if first + last > len(hit):
        raise ToolError("a unit at a seam of the track was not found in its cluster")
    return [(ep, VOID) for ep in hit[:first] + hit[len(hit) - last:]]


def _fixed(at, ln, old, new):
    """byte patches that store new in the ln-byte unsigned integer at offset at"""
    if new >= 1 << (8 * ln):
        raise OrigRefuse("a cue entry has no room for its new value (%d bytes)" % ln)
    if new == old:
        return []
    return [(at + i, b) for i, b in enumerate(new.to_bytes(ln, "big"))]


def cue_patches(refs, seg, A, B, index, video=None, keys=None):
    """(byte patches, report) that point every cue whose cluster lies in [A, B) at the rebuilt block of its
    track and time. A cue whose block is not in the rebuilt range (a subtitle the replacement lacks) points at
    the first block of the last rebuilt cluster that starts at or before its time. A cue of the video track
    whose cluster opens with a picture earlier than the cue (the rebuilt keyframe sits at the first leading
    picture's slot) names that keyframe, with its time: a seek lands on the cue, and the demuxer drops every
    block before the cue's time, the keyframe among them. keys: the sorted times of the stretch's key frames where they
    are not at ours (copied.py): a cue of the video track names the last one at or before it in the same way."""
    by, firsts, first_of, first_v = {}, [], {}, {}
    for cp, dp, ep, tr, t in index:
        by.setdefault((tr, t), (cp, dp, ep))
        if tr == video:
            first_v.setdefault(cp, (cp, dp, ep, t))
        if not firsts or firsts[-1][0] != cp:
            firsts.append((cp, dp, ep, t))
            first_of[cp] = (cp, dp, ep)
    patches, rep = [], {"in_gap": 0, "moved": 0, "unmatched": 0, "with_rel": 0, "block_number": 0,
                        "rel_to_first": 0, "to_lead_key": 0}
    first_t = {}  # a file with a cue for every frame: only the first of a cluster's cues can name the cluster's keyframe
    for r in refs:
        if A <= seg + r["pos"] < B:
            k_ = (r["track"], r["pos"])
            first_t[k_] = min(first_t.get(k_, r["t"]), r["t"])
    for r in refs:
        if not A <= seg + r["pos"] < B:
            continue
        rep["in_gap"] += 1
        rep["with_rel"] += r["rel"] is not None
        rep["block_number"] += r["block_num"]
        hit = by.get((r["track"], r["t"]))
        if hit is None:
            rep["unmatched"] += 1
            hit = next((f[:3] for f in reversed(firsts) if f[3] <= r["t"]), firsts[0][:3])
        cp, dp, ep = hit
        one = []
        if keys and r["track"] == video and r["t"] not in keys and r.get("t_at") is not None:
            t_ = keys[max(bisect.bisect_right(keys, r["t"]) - 1, 0)]
            cp, dp, ep = by[(video, t_)]
            one += _fixed(r["t_at"], r["t_len"], r["t"], t_)
            rep["to_lead_key"] += 1
        fv = first_v.get(cp) if r["track"] == video and not keys else None
        if fv and fv[3] < r["t"] and r.get("t_at") is not None and r["t"] == first_t[(r["track"], r["pos"])]:
            cp, dp, ep = fv[:3]
            one += _fixed(r["t_at"], r["t_len"], r["t"], fv[3])
            rep["to_lead_key"] += 1
        if r["rel_at"] is not None and ep - dp >= 1 << (8 * r["rel_len"]):
            # The block sits too deep in its cluster for this cue's offset field (a copied
            # cluster can be bigger than the one it replaced): point at the cluster's first
            # block instead, as for a cue whose block is gone. A player seeks by the cluster.
            cp, dp, ep = first_of[cp]
            rep["rel_to_first"] += 1
        one += _fixed(r["pos_at"], r["pos_len"], r["pos"], cp - seg)
        if r["rel_at"] is not None:
            one += _fixed(r["rel_at"], r["rel_len"], r["rel"], ep - dp)
        rep["moved"] += bool(one)
        patches += one
    return patches, rep


def write_patches(path, patches):
    fd = os.open(path, os.O_WRONLY)
    try:
        for pos, nb in patches:
            os.pwrite(fd, bytes([nb]), pos)
    finally:
        os.close(fd)


def crc_patch(path, crc):
    """byte patches that refresh a level-1 CRC-32 (payload [a, b), covering [b, end)) after other patches"""
    import zlib
    a, b, end = crc
    with open(path, "rb") as f:
        f.seek(b)
        v = zlib.crc32(f.read(end - b))
    return list(zip(range(a, b), v.to_bytes(4, "little")))


def children(buf, lo=0, hi=None):
    """(id, payload_start, payload_end) of the elements in buf[lo:hi]; unknown size runs to hi."""
    hi = len(buf) if hi is None else hi
    while lo < hi:
        eid, p = read_id(buf, lo)
        size, p = read_size(buf, p)
        end = hi if size is None else p + size
        if end > hi:
            raise ValueError("element overruns its parent")
        yield eid, p, end
        lo = end


def _u(b) -> int:
    return int.from_bytes(b, "big")


def _f(b) -> float:
    return struct.unpack(">f" if len(b) == 4 else ">d", b)[0] if len(b) in (4, 8) else 0.0


_LANG = {"en": "eng", "fr": "fra", "fre": "fra", "de": "deu", "ger": "deu", "es": "spa", "it": "ita", "ja": "jpn",
         "pt": "por", "ru": "rus", "zh": "zho", "chi": "zho", "ko": "kor", "nl": "nld", "dut": "nld"}


def lang_key(s) -> str:
    s = (s or "und").lower().split("-")[0]
    return _LANG.get(s, s)


DV_BOXES = (b"dvcC", b"dvvC", b"dvwC")  # Dolby Vision configuration record boxes (and Matroska BlockAddIDType values)
DV_BOXES_INT = {int.from_bytes(x, "big") for x in DV_BOXES}


def dovi_conf(rec: bytes):
    """(dv_profile, dv_bl_signal_compatibility_id) of a DOVIDecoderConfigurationRecord, None when too short"""
    return (rec[2] >> 1, rec[4] >> 4) if len(rec) >= 5 else None


def dv_blocker(codec, dv, colour=None, carry=False):
    """why a file whose video carries this Dolby Vision record cannot have a stretch rebuilt, or None.
    colour: the base layer's (primaries, transfer), which makes a profile 8 with compatibility id 0 an 8.1.
    carry: the rebuild copies each picture's RPU from the donor (Matroska HEVC), which keeps a profile 5"""
    if not dv:
        return None
    # compatibility id 0 is profile 5 (no HDR10 base, its colours come from the RPU) or a profile 8 that did not say
    if dv[1] == 0 and not (dv[0] == 8 and colour == (9, 16)) and not (carry and dv[0] == 5 and codec == "V_MPEGH/ISO/HEVC"):
        return "Dolby Vision profile %d only: a rebuilt stretch's colours would be wrong" % dv[0]
    if codec == "V_AV1" and not carry:  # carry: a Matroska AV1 rebuild copies each picture's RPU OBUs from the donor
        return "Dolby Vision in AV1: its RPU OBUs cannot be carried into a rebuilt stretch"
    return None


def parse_tracks(buf) -> dict:
    out = {}
    for eid, ps, pe in children(buf):
        if eid != TRACKENTRY:
            continue
        t = dict(number=0, type=0, codec="", private=b"", lang="eng", dd=0, w=0, h=0, rate=0.0, ch=1, bits=0, dv=None)
        for e, a, b in children(buf, ps, pe):
            if e == TRACKNUMBER:
                t["number"] = _u(buf[a:b])
            elif e == TRACKTYPE:
                t["type"] = _u(buf[a:b])
            elif e == TRACKUID:
                t["uid"] = _u(buf[a:b])
            elif e == CODECID:
                t["codec"] = bytes(buf[a:b]).decode("ascii", "replace")
            elif e == CODECPRIVATE:
                t["private"] = bytes(buf[a:b])
            elif e == DEFDUR:
                t["dd"] = _u(buf[a:b])
            elif e in (LANGUAGE, LANGBCP47):
                t["lang"] = lang_key(bytes(buf[a:b]).decode("ascii", "replace").strip("\0"))
            elif e == CONTENTENCS:
                t["enc"] = any(e2 == CONTENTENC for e2, _a, _b in children(buf, a, b))
            elif e == BLOCKADDMAP:
                bt = ex = None
                for e2, a2, b2 in children(buf, a, b):
                    if e2 == BLOCKADDTYPE:
                        bt = _u(buf[a2:b2])
                    elif e2 == BLOCKADDEXTRA:
                        ex = bytes(buf[a2:b2])
                if bt in DV_BOXES_INT and ex:
                    t["dv"] = dovi_conf(ex)
            elif e == VIDEO:
                for e2, a2, b2 in children(buf, a, b):
                    if e2 == PIXW:
                        t["w"] = _u(buf[a2:b2])
                    elif e2 == PIXH:
                        t["h"] = _u(buf[a2:b2])
                    elif e2 == 0x55B0:  # Colour: TransferCharacteristics 0x55BA, Primaries 0x55BB (the ISO numbers)
                        c = {e3: _u(buf[a3:b3]) for e3, a3, b3 in children(buf, a2, b2)}
                        if 0x55BA in c and 0x55BB in c:
                            t["colour"] = (c[0x55BB], c[0x55BA])
            elif e == AUDIO:
                for e2, a2, b2 in children(buf, a, b):
                    if e2 == SAMPFREQ:
                        t["rate"] = _f(buf[a2:b2])
                    elif e2 == 0x78B5:  # OutputSamplingFrequency: an SBR track's rate after the upsampling
                        t["orate"] = _f(buf[a2:b2])
                    elif e2 == CHANNELS:
                        t["ch"] = _u(buf[a2:b2])
                    elif e2 == BITDEPTH:
                        t["bits"] = _u(buf[a2:b2])
        out[t["number"]] = t
    return out


def cue_refs(buf, base=0, lenient=False) -> list:
    """every CueTrackPositions as a dict: t, track, pos (cluster position relative to the segment data),
    rel (CueRelativePosition or None), and where their payloads sit (absolute when buf starts at file
    offset base) so they can be rewritten in place. lenient: a damaged or cut-off Cues keeps the cue points
    before the damage (the caller checks what they cover) instead of raising"""
    out = []
    try:
        for eid, ps, pe in children(buf):
            if eid == CUEPOINT:
                out += _cue_point(buf, base, ps, pe, lenient)
    except (ValueError, IndexError):
        if not lenient:
            raise
    return out


def _cue_point(buf, base, ps, pe, lenient):
    try:
        return _cue_point_refs(buf, base, ps, pe)
    except (ValueError, IndexError):
        if not lenient:
            raise
        return []


def _cue_point_refs(buf, base, ps, pe):
    t, t_at, t_len, tps = 0, None, 0, []
    for e, a, b in _els(buf, ps, pe):
        if e == CUETIME:
            t, t_at, t_len = int.from_bytes(buf[a:b], "big"), base + a, b - a
        elif e == CUETRACKPOS:
            r = dict(track=0, pos=None, pos_at=None, pos_len=0, rel=None, rel_at=None, rel_len=0, block_num=False)
            for e2, a2, b2 in _els(buf, a, b):
                if e2 == CUETRACK:
                    r["track"] = int.from_bytes(buf[a2:b2], "big")
                elif e2 == CUECLUSTERPOS:
                    r.update(pos=int.from_bytes(buf[a2:b2], "big"), pos_at=base + a2, pos_len=b2 - a2)
                elif e2 == CUERELPOS:
                    r.update(rel=int.from_bytes(buf[a2:b2], "big"), rel_at=base + a2, rel_len=b2 - a2)
                elif e2 == CUEBLOCKNUM:
                    r["block_num"] = True
            if r["pos"] is not None:
                tps.append(r)
    for r in tps:
        r.update(t=t, t_at=t_at, t_len=t_len)
    return tps


def _els(buf, lo, hi):
    """children() with the one-byte id and size case inlined: Cues hold millions of tiny elements"""
    while lo < hi:
        b, s = buf[lo], buf[lo + 1]
        if b & 0x80 and s & 0x80 and s != 0xFF:
            eid, p = b, lo + 2
            end = p + (s & 0x7F)
        else:
            eid, p = read_id(buf, lo)
            size, p = read_size(buf, p)
            end = hi if size is None else p + size
        if end > hi:
            raise ValueError("element overruns its parent")
        yield eid, p, end
        lo = end


def cue_tuples(buf, lenient=False) -> list:
    """[(t, track, pos)] of every CueTrackPositions with a ClusterPosition, in file order: the same as
    cue_refs(buf, lenient=lenient) without building its dicts (the loader needs no more)"""
    out = []
    try:
        for eid, ps, pe in children(buf):
            if eid != CUEPOINT:
                continue
            try:
                out += _cue_point_tuples(buf, ps, pe)
            except (ValueError, IndexError):
                if not lenient:
                    raise
    except (ValueError, IndexError):
        if not lenient:
            raise
    return out


def _cue_point_tuples(buf, ps, pe):
    t, tps = 0, []
    for e, a, b in _els(buf, ps, pe):
        if e == CUETIME:
            t = int.from_bytes(buf[a:b], "big")
        elif e == CUETRACKPOS:
            track, pos = 0, None
            for e2, a2, b2 in _els(buf, a, b):
                if e2 == CUETRACK:
                    track = int.from_bytes(buf[a2:b2], "big")
                elif e2 == CUECLUSTERPOS:
                    pos = int.from_bytes(buf[a2:b2], "big")
            if pos is not None:
                tps.append((track, pos))
    return [(t, tr, p) for tr, p in tps]


def parse_cues(buf) -> list:
    """[(time_ticks, track, cluster_position_relative_to_segment_data)] sorted by time"""
    return sorted((r["t"], r["track"], r["pos"]) for r in cue_refs(buf))


def parse_cluster(buf):
    """(cluster timestamp, [(track, abs_ticks, key, data, duration_ticks or None)])"""
    ts, out = 0, []

    def blk(a, b, dur, key):
        tr, p = read_size(buf, a)
        rel = int.from_bytes(buf[p:p + 2], "big", signed=True)
        fl = buf[p + 2]
        data = bytes(buf[p + 3:b])
        if fl & 0x06:
            data = Laced(data)
            data.lace = fl & 0x06
        return (tr, ts + rel, bool(fl & 0x80) if key is None else key, data, dur)

    for eid, ps, pe in children(buf):
        if eid == TIMESTAMP:
            ts = _u(buf[ps:pe])
        elif eid == SIMPLEBLOCK:
            out.append(blk(ps, pe, None, None))
        elif eid == BLOCKGROUP:
            b = dur = None
            ref = False
            for e, a, z in children(buf, ps, pe):
                if e == BLOCK:
                    b = (a, z)
                elif e == BLOCKDUR:
                    dur = _u(buf[a:z])
                elif e == REFBLOCK:
                    ref = True
            if b:
                out.append(blk(b[0], b[1], dur, not ref))
    return ts, out


class HttpFile:
    """Read-only, seekable file over HTTP Range requests (the live stitch serves the replacement
    from 127.0.0.1). Reads go through a small cache of 1 MiB blocks: the layout reads many
    small headers."""

    BLOCK = 1 << 20
    KEEP = 8

    def __init__(self, url, timeout=60):
        import urllib.request
        self._url, self._timeout, self._req = url, timeout, urllib.request
        self._pos, self._cache = 0, {}
        self.size = self._total()

    def _get(self, lo, hi):
        rq = self._req.Request(self._url, headers={"Range": "bytes=%d-%d" % (lo, hi - 1)})
        with self._req.urlopen(rq, timeout=self._timeout) as r:
            if r.status != 206:
                raise ToolError("range read answered %d" % r.status)
            return r.read(), r.headers.get("Content-Range", "")

    def _total(self):
        _, cr = self._get(0, 1)
        try:
            return int(cr.rsplit("/", 1)[1])
        except (IndexError, ValueError):
            raise ToolError("range read gave no total size") from None

    def _block(self, k):
        b = self._cache.get(k)
        if b is None:
            lo = k * self.BLOCK
            b, _ = self._get(lo, min(self.size, lo + self.BLOCK))
            if len(self._cache) >= self.KEEP:
                self._cache.pop(next(iter(self._cache)))
            self._cache[k] = b
        return b

    def seek(self, pos, whence=0):
        self._pos = pos if whence == 0 else (self._pos + pos if whence == 1 else self.size + pos)
        return self._pos

    def tell(self):
        return self._pos

    def read(self, n=-1):
        end = self.size if n is None or n < 0 else min(self.size, self._pos + n)
        out = []
        while self._pos < end:
            k, o = divmod(self._pos, self.BLOCK)
            piece = self._block(k)[o:o + end - self._pos]
            if not piece:
                break
            out.append(piece)
            self._pos += len(piece)
        return b"".join(out)

    def close(self):
        self._cache.clear()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class RangeFile(HttpFile):
    """The same over `read(offset, n)`: a release that is still on Usenet only. Every block is a request there."""

    BLOCK = 4 << 20

    def __init__(self, read, size):
        self._pos, self._cache, self._read, self.size = 0, {}, read, size

    def _get(self, lo, hi):
        return self._read(lo, hi - lo), ""

    def close(self):
        pass  # opened again by the next check: its blocks stay


def _open_ro(path):
    """(file object, size) of a local path, an http URL or a RangeFile"""
    if isinstance(path, RangeFile):
        path.seek(0)
        return path, path.size
    if str(path).startswith(("http://", "https://")):
        f = HttpFile(path)
        return f, f.size
    f = open(path, "rb")
    return f, os.fstat(f.fileno()).st_size


class _Punched:
    """a local file read as its stub will read once [lo, hi) is punched: zeros there (lost_blocker)"""

    def __init__(self, f, lo, hi):
        self.f, self.lo, self.hi = f, lo, hi

    def seek(self, pos):
        return self.f.seek(pos)

    def read(self, n=-1):
        at = self.f.tell()
        d = self.f.read(n)
        a, b = max(self.lo - at, 0), min(self.hi - at, len(d))
        return d if b <= a else d[:a] + bytes(b - a) + d[b:]

    def close(self):
        self.f.close()


INDEX_MAX = 256 << 20  # far above any real SeekHead, Info, Tracks or Cues (a cue for every frame of three tracks is about 10 MiB)


class _Walk(list):
    end = None  # the last cluster's Timestamp (ticks): where the file's data really ends


_WALKED = {}  # (device, inode, size, mtime, Cues digest) -> the cues walk_cues found


@contextlib.contextmanager
def _idle_io():
    """this thread's disk reads at idle priority, as audio_cmd runs ffmpeg, then at the default again"""
    ion, tid = shutil.which("ionice"), str(threading.get_native_id())
    try:
        if ion:
            subprocess.run([ion, "-c", "3", "-p", tid], capture_output=True, check=False)
        yield
    finally:
        if ion:
            subprocess.run([ion, "-c", "2", "-n", "4", "-p", tid], capture_output=True, check=False)


def cues_path(path):
    return os.path.join(os.path.dirname(path) or ".", ".cues-" + os.path.splitext(os.path.basename(path))[0])


def _cues_sum(cues):
    return hashlib.sha256(json.dumps(cues).encode()).hexdigest()


def cue_hole(m, end=True):
    """(seconds, start, last cue's time, duration) of the widest stretch the video cues skip, up to the end of the film
    (end=False: not the stretch after the last cue)"""
    ct = [t * m.scale / NS for t, _ in m.vcues()]
    dur = m.duration * m.scale / NS
    if dur > 0 and m.data_end is not None and m.whole:  # a header longer than the data (shortcut: up to 60 s of tail after the last key still passes)
        dur = max(ct[-1], min(dur, m.data_end * m.scale / NS))
    holes = [(ct[0], 0.0)] + [(y - x, x) for x, y in zip(ct, ct[1:])] + ([(dur - ct[-1], ct[-1])] if dur > 0 and end else [])
    return (*max(holes), ct[-1], dur)


def _tail_base():
    from . import ops  # the tail every offload keeps anyway
    return ops.TAIL_BASE


def cue_hole_kept(m):
    """cue_hole, but the stretch after the last cue does not count when the bytes behind that cue, less the tail kept anyway, are few (END_KEEP_*):
    seam_cut ends the punch at the last cue, so what lies behind it stays on disk and no lost stretch can be there"""
    h = cue_hole(m)
    if h[0] <= CUE_HOLE_MAX_S or not m.vcues() or not m.whole or m.size < 2 * _tail_base():  # a cut-off copy or a file too small to cut keeps nothing
        return h
    last = m.vcues()[-1][1]
    if m.size - last - _tail_base() <= min(END_KEEP_BYTES, END_KEEP_FRAC * m.size) and _on_disk(m.path, last, m.size):
        return cue_hole(m, end=False)
    return h


def _on_disk(path, at, size):
    """whether this disk holds every byte of the file from `at` on: not a release still on Usenet, nor the stub made from one (head and tail only)"""
    try:
        with open(path, "rb") as f:
            return os.lseek(f.fileno(), at, os.SEEK_HOLE) >= size
    except (OSError, TypeError):  # a URL, a RangeFile
        return False


def short_index(path):
    """whether the video cues of this Matroska file stop early: only a punch that ends at the last of them may take it"""
    try:
        m = open_layout(path)
    except OSError:
        return True  # cannot tell
    except Exception:  # noqa: BLE001  # not Matroska
        return False
    try:
        return isinstance(m, MkvLayout) and bool(m.vcues()) and cue_hole(m)[0] > CUE_HOLE_MAX_S
    finally:
        m.f.close()


def keep_cues(stub, stop=None):
    """None, or why not: the video cues a whole stub's index lacks are walked and kept beside it (cues_path, fsynced) before
    its middle is punched, so the rebuild finds the clusters around a lost stretch; a hole that is still there is refused"""
    try:
        m = open_layout(stub)
    except OSError as e:
        return "video cues not kept: %s" % type(e).__name__
    except Exception:  # noqa: BLE001  # not Matroska: nothing to keep
        return None
    try:
        if not isinstance(m, MkvLayout) or m.vtrack is None or not m.vcues() or cue_hole_kept(m)[0] <= CUE_HOLE_MAX_S:
            return None
        m.walk_cues(stop)
        if (gap := cue_hole_kept(m)[0]) > CUE_HOLE_MAX_S:
            return f"video cues still skip {gap:.0f} s after the walk"
        cues = [[t, p] for t, _tr, p in m.added]
        tmp = cues_path(stub) + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"size": m.size, "index": m._cue_tag, "cues": cues, "sum": _cues_sum(cues), "end": m.data_end}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, cues_path(stub))
        from . import ops
        ops._fsync_dir(os.path.dirname(stub) or ".")
    except (Unsupported, OSError) as e:
        return "video cues not kept: %s" % type(e).__name__
    finally:
        m.f.close()
    return None


class MkvLayout:
    """Matroska container layer: header, tracks, cues, cluster reading, cluster packing."""

    def __init__(self, path, hole=None):
        self.path = path
        self.f, self.size = _open_ro(path)
        if hole:
            self.f = _Punched(self.f, *hole)
        head = self.f.read(64)
        if head[4:8] in (b"ftyp", b"moov", b"mdat"):
            raise Unsupported("mp4: not Matroska (mp4stitch reads it)")
        try:
            eid, p = read_id(head, 0)
            sz, p = read_size(head, p)
        except (ValueError, IndexError):
            raise Unsupported("not matroska") from None
        if eid != EBML_HDR or sz is None:
            raise Unsupported("not matroska")
        self.f.seek(p + sz)
        h = self.f.read(16)
        sid, q = read_id(h, 0)
        ssz, q = read_size(h, q)
        if sid != SEGMENT:
            raise Unsupported("no segment")
        self.seg = p + sz + q
        self.end = self.size if ssz is None else min(self.size, self.seg + ssz)
        self.scale, self.duration, self.tracks, self.cues, self.first_cluster = 1_000_000, 0.0, {}, [], None
        self._cue_refs, self._cue_src, self.cues_crc = [], None, None
        self.data_end = None
        self.whole = ssz is not None and self.seg + ssz <= self.size  # a cut-off copy keeps its Segment size: its header duration must not be trusted
        self._load()
        vt = sorted(t["number"] for t in self.tracks.values() if t["type"] == 1)
        self.vtrack = vt[0] if vt else None
        self.added = []  # cues beyond the Cues element's own (see _more_cues)
        if self.vtrack is not None and self._cue_src is not None:
            self._cue_tag = hashlib.sha256(self._cue_src[0]).hexdigest()
            self._add_cues(self._more_cues())
        fill_ps(self)

    def first_key(self, before=None, track=None):
        """the first key sample of video track `track` (the first one) of the first cue cluster, or of the last one before
        file position `before`"""
        pos = [p for _t, p in self.vcues() if before is None or p < before]
        for _p, _e, _ts, blocks in self.clusters(pos[-1 if before else 0], self.end, strict=False) if pos else ():
            return next((d for tr, _t, k, d, _du in blocks if tr == (track or self.vtrack) and k), b"")
        return b""

    def _read(self, pos, n):
        self.f.seek(pos)
        return self.f.read(n)

    def _seek_target(self, eid, pos):
        """pos when a SeekHead entry points at an element of that id inside the file, else None: a muxer that
        wrote a wrong entry must not hide the element (it is then found by walking the top level)"""
        if not self.seg <= pos < self.end:
            return None
        try:
            return pos if read_id(self._read(pos, 16), 0)[0] == eid else None
        except (ValueError, IndexError):
            return None

    def level1(self):
        pos = self.seg
        while pos < self.end:
            h = self._read(pos, 16)
            if len(h) < 2:
                return
            eid, p = read_id(h, 0)
            size, p = read_size(h, p)
            if size is None and eid == CLUSTER:  # a live-style cluster runs to the next one
                size = self._find(enc_id(CLUSTER), pos + p, self.end) - pos - p
            yield eid, pos, pos + p, size
            if size is None:
                return
            pos += p + size

    def _fit(self, ps, n):
        """the payload size of an index element that is read whole (SeekHead, Info, Tracks, Cues), never past the
        segment: a damaged or unknown size must not read the rest of the file into memory"""
        n = max(0, self.end - ps if n is None else min(n, self.end - ps))
        if n > INDEX_MAX:
            raise Unsupported("an index element of %d bytes" % n)
        return n

    def _load(self):
        found, seek, damaged = {}, {}, False
        for eid, hs, ps, size in self.level1():
            if eid == SEEKHEAD:
                size = self._fit(ps, size)
                for e, a, b in children(self._read(ps, size)):
                    if e == SEEK:
                        buf = self._read(ps, size)
                        sid = spos = None
                        for e2, a2, b2 in children(buf, a, b):
                            if e2 == SEEKID:
                                sid = _u(buf[a2:b2])
                            elif e2 == SEEKPOS:
                                spos = _u(buf[a2:b2])
                        if sid is not None and spos is not None:
                            seek[sid] = self._seek_target(sid, self.seg + spos)
            elif eid in (INFO, TRACKS, CUES, TAGS):
                found.setdefault(eid, (ps, size))
            elif eid == CLUSTER:
                if self.first_cluster is None:
                    self.first_cluster = hs
                if INFO in found and TRACKS in found and (CUES in found or seek.get(CUES)):
                    break
                if isinstance(self.path, RangeFile):  # looking further reads the release nearly whole; the check below refuses its stub anyway
                    raise Unsupported("index not named in the header")
        for eid in (INFO, TRACKS, CUES, TAGS):
            if eid not in found and seek.get(eid):
                h = self._read(seek[eid], 16)
                _, p = read_id(h, 0)
                size, p = read_size(h, p)
                found[eid] = (seek[eid] + p, size)
        self._tags = found.pop(TAGS, None)  # read on demand by sound_end_s, never sized by _fit: a big Tags must not make the file unreadable
        found = {eid: (ps, self._fit(ps, n)) for eid, (ps, n) in found.items()}
        if INFO in found:
            ps, n = found[INFO]
            buf = self._read(ps, n)
            for e, a, b in children(buf):
                if e == TSCALE:
                    self.scale = _u(buf[a:b]) or 1_000_000  # 0 is invalid: the default, as ffmpeg reads it
                elif e == DURATION:
                    self.duration = _f(buf[a:b])
        if TRACKS in found:
            self.tracks = parse_tracks(self._read(*found[TRACKS]))
        if CUES in found:
            ps, n = found[CUES]
            buf = self._read(ps, n)
            try:
                self.cues, lenient = sorted(cue_tuples(buf)), False
            except (ValueError, IndexError):  # damaged or cut off: the cue points before the damage
                self.cues, lenient, damaged = sorted(cue_tuples(buf, lenient=True)), True, True
            self._cue_src = (buf, ps, lenient)  # the dicts are built on first use: only a rewrite needs them
            first = next(children(buf), None) if not damaged else None
            if first and first[0] == CRC32:
                self.cues_crc = (ps + first[1], ps + first[2], ps + n)  # crc payload, covered range end
        if CUES not in found and CUES in seek:  # the SeekHead announced a Cues that is not there (cut off)
            damaged = True
        vt = min((t["number"] for t in self.tracks.values() if t["type"] == 1), default=None)
        if vt is not None and self.first_cluster is not None and damaged:
            # a damaged or cut-off Cues may miss video keyframes: index them from the block headers
            if isinstance(self.path, RangeFile):
                raise Unsupported("damaged index")  # those headers are all over the file: it would fetch all of it
            have = {p for _t, tr, p in self.cues if tr in (vt, 0)}
            self.cues = sorted(self.cues + [c for c in self._key_cues(vt) if c[2] not in have])

    def _cue_key(self):
        st = os.stat(self.path)
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, self._cue_tag

    def _add_cues(self, extra):
        have = {p for _t, tr, p in self.cues if tr in (self.vtrack, 0)}
        new = [(t, self.vtrack, p) for t, _tr, p in extra if p not in have]
        self.added += new
        self.cues = sorted(self.cues + new)
        return bool(new)

    def _more_cues(self):
        """[(time, track, position)] the Cues element lacks, as kept beside the stub (keep_cues; once it is punched its
        clusters cannot be walked); [] when there are none, they are damaged, or the file is a URL or RangeFile"""
        if isinstance(self.path, RangeFile) or str(self.path).startswith(("http://", "https://")):
            return []
        try:
            with open(cues_path(self.path)) as f:
                d = json.load(f)
            if d["size"] == self.size and d["index"] == self._cue_tag and d["sum"] == _cues_sum(d["cues"]):
                e = d.get("end")  # beside the sum: old files lack it
                self.data_end = e if isinstance(e, (int, float)) and not isinstance(e, bool) else None
                return [(t, 0, p) for t, p in d["cues"]]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return []

    def walk_cues(self, stop=None):
        """True when the video keyframes the Cues lack were found from the cluster and block headers of this whole file
        (a punched stub reads zeros there: nothing is found). Once per file and process; a failed walk is not kept."""
        if self._cue_src is None or self.vtrack is None:
            return False
        key = self._cue_key()
        if key not in _WALKED:
            with _idle_io():
                _WALKED[key] = self._key_cues(self.vtrack, stop)
        self.data_end = getattr(_WALKED[key], "end", None)
        return self._add_cues(_WALKED[key])

    def sound_end_s(self):
        """seconds the first sound track runs by the muxer's DURATION tag, or None (no tag, no Tags, unreadable)"""
        a = next((t for t in self.tracks.values() if t["type"] == 2), None)
        if not a or not a.get("uid") or not self._tags or not 0 < (self._tags[1] or 0) <= INDEX_MAX:
            return None
        buf = self._read(*self._tags)
        try:
            for e, ps, pe in children(buf):
                if e != TAG:
                    continue
                uids, kv = set(), {}
                for e2, a2, b2 in children(buf, ps, pe):
                    if e2 == TARGETS:
                        uids |= {_u(buf[a3:b3]) for e3, a3, b3 in children(buf, a2, b2) if e3 == TAGTRACKUID}
                    elif e2 == SIMPLETAG:
                        k = {e3: bytes(buf[a3:b3]) for e3, a3, b3 in children(buf, a2, b2)}
                        kv[k.get(TAGNAME, b"").decode("ascii", "replace").upper()] = k.get(TAGSTRING, b"").decode("ascii", "replace")
                if a["uid"] in uids and "DURATION" in kv:
                    h, m, s = kv["DURATION"].strip("\0").split(":")
                    return int(h) * 3600 + int(m) * 60 + float(s)
        except (ValueError, IndexError):
            pass
        return None

    def _key_cues(self, vt, stop=None):
        """[(time, track, cluster position relative to the segment data)] of the first video keyframe of
        every cluster, from the cluster and block headers alone (no block data is read or decoded)"""
        out, pos, cl, cend, ts = _Walk(), self.first_cluster, None, None, 0
        while pos < self.end:
            if stop is not None and stop():
                raise Unsupported("stopped")
            h = self._read(pos, 16)
            if len(h) < 2:
                break
            try:
                eid, p = read_id(h, 0)
                size, p = read_size(h, p)
                if eid == CLUSTER:
                    cl, cend, pos = pos - self.seg, None if size is None else pos + p + size, pos + p
                    continue
                if size is None:
                    raise ValueError("unknown size")
                if cl is not None and eid == TIMESTAMP:
                    ts = _u(h[p:p + size])
                elif cl is not None and eid in (SIMPLEBLOCK, BLOCKGROUP):
                    tr, rel, key = self._block_head(pos + p, eid, size)
                    if tr == vt and key:
                        out.append((ts + rel, vt, cl))
                        cl = None
                        if cend:
                            pos = cend
                            continue
            except (ValueError, IndexError):
                raise Unsupported("cannot index the clusters at byte %d" % pos) from None
            pos += p + size
        out.end = ts if pos == self.end else None  # a damaged cluster size jumps past the end
        return out

    def _block_head(self, ps, eid, size):
        """(track, time relative to its cluster, is key) of a SimpleBlock, or of the Block of a BlockGroup"""
        def head(at):
            h = self._read(at, 12)
            tr, q = read_size(h, 0)
            return tr, int.from_bytes(h[q:q + 2], "big", signed=True), h[q + 2]
        if eid == SIMPLEBLOCK:
            tr, rel, fl = head(ps)
            return tr, rel, bool(fl & 0x80)
        blk, ref, at = None, False, ps
        while at < ps + size:
            h = self._read(at, 16)
            e, p = read_id(h, 0)
            n, p = read_size(h, p)
            if n is None:
                raise ValueError("unknown size")
            blk = head(at + p) if e == BLOCK else blk
            ref = ref or e == REFBLOCK
            at += p + n
        return (blk[0], blk[1], not ref) if blk else (None, 0, False)

    @property
    def cue_refs(self):
        if (src := self._cue_src) is not None:  # one read: livestitch threads share this object
            self._cue_refs, self._cue_src = cue_refs(*src[:2], lenient=src[2]), None
        return self._cue_refs

    def vcues(self):
        """[(time_ticks, absolute cluster position)] of the first video track, one per cluster"""
        out, seen = [], set()
        for t, tr, pos in self.cues:
            if tr in (self.vtrack, 0) and pos not in seen:
                seen.add(pos)
                out.append((t, self.seg + pos))
        return out

    def _find(self, needle, lo, hi):
        pos = lo
        while pos < hi:
            buf = self._read(pos, (1 << 20) + len(needle))
            i = buf.find(needle)
            if i >= 0 and pos + i < hi:
                return pos + i
            if not buf:
                break
            pos += 1 << 20
        return hi

    def clusters(self, lo, hi, strict=True):
        """yield (pos, end, cluster_ts, blocks) for the clusters in [lo, hi)"""
        pos = lo
        while pos < hi:
            h = self._read(pos, 16)
            eid, p = read_id(h, 0)
            size, p = read_size(h, p)
            end = self._find(enc_id(CLUSTER), pos + p, hi) if size is None else pos + p + size
            if eid == CLUSTER:
                ts, blocks = parse_cluster(self._read(pos + p, end - pos - p))
                yield pos, end, ts, blocks
            elif eid not in (VOID, CRC32):
                if strict:
                    raise Unsupported("non-cluster element in range")
                return
            pos = end

    pack = staticmethod(pack_interval)


def Mp4Layout(path):  # noqa: N802  # the MP4 container layer and its rebuild live in mp4stitch
    from . import mp4stitch
    return mp4stitch.Mp4Layout(path)


def open_layout(path):
    from . import avistitch, mp4stitch
    if avistitch.is_avi(path):
        return avistitch.AviLayout(path)
    return Mp4Layout(path) if mp4stitch.is_mp4(path) else MkvLayout(path)


def cue_keys(stub_path, head_len, chunk, end) -> dict:
    """A manifest's keys for how far tierfs verifies ahead of a remote-first read (cueThrough): cue_gap, and cue_next, a
    byte per chunk of the middle [head_len, end) in base64: how many chunks after it have to be there first, which is
    livestitch.listable's rule ("" without cues). {}: the index could not be read; tierfs keeps its default."""
    try:
        pos = sorted(p for _t, p in open_layout(stub_path).vcues())
    except Exception:  # noqa: BLE001  # unsupported container, unreadable index
        return {}
    gap = max([b - a for a, b in zip(pos, pos[1:])] + [pos[0] - head_len, 0]) if pos else 0
    n = -(-(end - head_len) // chunk) if pos else 0
    out = bytearray(n)
    for k in range(n):
        i = bisect.bisect_left(pos, head_len + (k + 1) * chunk)
        if i < len(pos):
            out[k] = min(255, max(0, min(n - 1, (pos[i] - head_len) // chunk) - k))
    return {"cue_gap": gap, "cue_next": base64.b64encode(out).decode()}


# ---------------------------------------------------------------- codec private, NAL units, bits

def parse_cp(codec: str, cp: bytes) -> dict:
    """avcC / hvcC -> {"nal_len", "nals": [parameter set NALs in order]}"""
    nals = []
    if codec == "V_MPEG4/ISO/AVC" and len(cp) > 6:
        i = 5
        for _ in range(2):
            n = cp[i] & 0x1F if _ == 0 else cp[i]
            i += 1
            for _k in range(n):
                ln = _u(cp[i:i + 2])
                nals.append(cp[i + 2:i + 2 + ln])
                i += 2 + ln
        return {"nal_len": (cp[4] & 3) + 1, "nals": nals}
    if codec == "V_MPEGH/ISO/HEVC" and len(cp) > 23:
        i = 23
        for _ in range(cp[22]):
            t, cnt = cp[i] & 0x3F, _u(cp[i + 1:i + 3])
            i += 3
            for _k in range(cnt):
                ln = _u(cp[i:i + 2])
                if t in (32, 33, 34):
                    nals.append(cp[i + 2:i + 2 + ln])
                i += 2 + ln
        return {"nal_len": (cp[21] & 3) + 1, "nals": nals}
    return {"nal_len": 4, "nals": []}


PS_TYPES = {"V_MPEG4/ISO/AVC": (7, 8), "V_MPEGH/ISO/HEVC": (32, 33, 34)}


def inband_sets(codec: str, n: int, data: bytes) -> list:
    """the parameter set NALs inside one length-prefixed access unit"""
    return [bytes(x) for x in split_nals(data, n) if x and nal_type(codec, x) in PS_TYPES[codec]]


def cp_with_sets(codec: str, cp: bytes, nals) -> bytes:
    """avcC / hvcC cp with its parameter set arrays replaced by nals (parse_cp reads them back)"""
    def arr(xs):
        return len(xs).to_bytes(2, "big") + b"".join(len(x).to_bytes(2, "big") + x for x in xs)
    if codec == "V_MPEG4/ISO/AVC":
        sps, pps = [x for x in nals if x[0] & 0x1F == 7], [x for x in nals if x[0] & 0x1F == 8]
        return cp[:5] + bytes([0xE0 | len(sps)]) + arr(sps)[2:] + bytes([len(pps)]) + arr(pps)[2:]
    types = sorted({nal_type(codec, x) for x in nals})
    return cp[:22] + bytes([len(types)]) + b"".join(
        bytes([0x80 | t]) + arr([x for x in nals if nal_type(codec, x) == t]) for t in types)


def fill_ps(m):
    """A video track whose avcC / hvcC lists no parameter sets (avc3 / hev1: Netflix web releases repeat them in
    band at every keyframe) gets the first keyframe's, once, so every reader of parse_cp(...)["nals"] finds them;
    vt["ps_inband"] marks it (stretch_ps). Nothing changes where the file cannot be read: the gate then refuses."""
    for vt in [t for t in m.tracks.values() if t["type"] == 1]:
        codec = vt["codec"]
        if codec not in PS_TYPES or len(vt["private"]) < (7 if codec == "V_MPEG4/ISO/AVC" else 23):
            continue
        pv = parse_cp(codec, vt["private"])
        if any(pv["nals"]):
            continue
        try:
            sets = inband_sets(codec, pv["nal_len"], m.first_key(None, vt["number"]))
        except Exception:  # noqa: BLE001  # a hole in a stub, a damaged cluster
            continue
        if sets:
            vt["private"], vt["ps_inband"] = cp_with_sets(codec, vt["private"], sets), True


def stretch_ps(m, vt, before, after_data):
    """vt for a rebuild of the stretch that starts at file position `before`: an in-band-only track takes the
    parameter sets of the keyframe before it (the ones in force there, not the file's first keyframe's). OrigRefuse
    when the keyframe that ends the stretch carries others: a rebuilt keyframe cannot say which."""
    if not vt.get("ps_inband"):
        return vt
    codec, n = vt["codec"], parse_cp(vt["codec"], vt["private"])["nal_len"]
    now = inband_sets(codec, n, m.first_key(before, vt.get("number"))) or parse_cp(codec, vt["private"])["nals"]
    end = inband_sets(codec, n, after_data)
    # shortcut: a change between two keyframes inside the stretch is not seen (its data is lost)
    if not set(end) <= set(now):  # the same sets in another order, or only some of them again, are no change
        raise OrigRefuse("its parameter sets change at the keyframe that ends the stretch")
    return dict(vt, private=cp_with_sets(codec, vt["private"], now))


def split_nals(data: bytes, n: int):
    i = 0
    while i < len(data):
        ln = _u(data[i:i + n])
        yield data[i + n:i + n + ln]
        i += n + ln


def convert_nal_length(data: bytes, src: int, dst: int) -> bytes:
    if src == dst:
        return data
    out = []
    for nal in split_nals(data, src):
        if len(nal) >= 1 << (8 * dst):
            raise ValueError("NAL too large for a %d byte length" % dst)
        out.append(len(nal).to_bytes(dst, "big") + nal)
    return b"".join(out)


def length_prefixed(nals, n: int) -> bytes:
    return b"".join(len(x).to_bytes(n, "big") + x for x in nals)


def cra_to_bla(nal: bytes) -> bytes:
    """HEVC: CRA_NUT (21) -> BLA_W_LP (16) so a decoder that starts at it skips the leading RASL pictures."""
    if len(nal) < 2 or (nal[0] >> 1) & 0x3F != 21:
        return nal
    return bytes([(nal[0] & 0x81) | (16 << 1)]) + nal[1:]


def nal_type(codec: str, nal: bytes) -> int:
    return (nal[0] >> 1) & 0x3F if codec == "V_MPEGH/ISO/HEVC" else nal[0] & 0x1F


def first_picture_nal(codec: str, data: bytes, nal_len: int):
    skip = (32, 33, 34, 35, 39, 40) if codec == "V_MPEGH/ISO/HEVC" else (6, 7, 8, 9)
    for nal in split_nals(data, nal_len):
        if nal and nal_type(codec, nal) not in skip:
            return nal_type(codec, nal)
    return None


def nal_class(codec: str, t) -> str:
    if t is None:
        return "unknown"
    if codec == "V_MPEGH/ISO/HEVC":
        return "IDR" if t in (19, 20) else "CRA" if t == 21 else "BLA" if 16 <= t <= 18 else "other"
    return "IDR" if t == 5 else "other"


def bla_patches(data: bytes, nal_len: int):
    """[(offset in data, new byte)] that turn every CRA slice of this access unit into BLA_W_LP and clear its
    no_output_of_prior_pics_flag, so a decoder still shows the rebuilt pictures queued before it"""
    out, i = [], 0
    while i < len(data):
        ln = _u(data[i:i + nal_len])
        h = i + nal_len
        if ln >= 3 and h + 2 < len(data) and (data[h] >> 1) & 0x3F == 21:
            out.append((h, (data[h] & 0x81) | (16 << 1)))
            if data[h + 2] & 0x40:
                out.append((h + 2, data[h + 2] & ~0x40 & 0xFF))
        i = h + ln
    return out


def junction_at_b(codec, nal_len, after_video, h264=None):
    """How the original continues at B. after_video: [(ticks, data)] of the video blocks of the cluster at B, in
    decode order. Returns (dropped, kept, patch, why): leading pictures a decoder will skip once the CRA at B is
    marked BLA (their display slots must come from the rebuilt gap), leading pictures it still decodes, the
    byte patches for the IRAP, and a reason when this end cannot be joined.
    A CRA at B is always marked BLA, leading pictures or not: decoded after rebuilt pictures it takes its picture
    order count from them and can display before the last of them. A BLA starts a fresh sequence.
    H.264: a non-IDR I at B (an open GOP) is joined only when h264 = {"sps": h264_sps_info, "pps": fake_il_pps}
    of the original says our stretch can run under that SPS (h264_open_i_why); its leading pictures (decoded after
    it, shown before it, non-reference) are dropped like RASL pictures and come from the rebuilt gap."""
    if not after_video:
        return [], [], [], None
    t0, d0 = after_video[0]
    if codec == "V_MPEG2":
        from . import mpeg2
        return mpeg2.junction(after_video)
    if codec in ("V_AV1", "V_VP9"):  # a block is one shown frame, in display order: none after B shows before it
        why = av1_key_why(d0) if codec == "V_AV1" else vp9_key_why(d0)
        return [], [], [], why and "the picture at the end of the gap is " + why
    cls = nal_class(codec, first_picture_nal(codec, d0, nal_len))
    lead = []
    for t, d in after_video[1:]:
        if t >= t0:
            break
        lead.append((t, first_picture_nal(codec, d, nal_len)))
    if codec != "V_MPEGH/ISO/HEVC":
        if cls != "IDR":
            if h264 is None:
                return [], [], [], "the picture at the end of the gap is not an IDR"
            why = h264_open_i_why(d0, nal_len, h264)
            if why:
                return [], [], [], "the picture at the end of the gap " + why
            if any(t < t0 and any(x and nal_type(codec, x) == 1 and x[0] >> 5 & 3 for x in split_nals(d, nal_len))
                   for t, d in after_video[1:]):
                return [], [], [], "a leading picture at the end of the gap is a reference picture"
            return [t for t, _ in lead], [], [], None
        return [], [t for t, _ in lead], [], None
    if cls not in ("IDR", "CRA", "BLA"):
        return [], [], [], "the picture at the end of the gap is not a random access point"
    rasl = [t for t, ty in lead if ty in (8, 9)]
    radl = [t for t, ty in lead if ty in (6, 7)]
    if rasl and cls != "CRA":
        return [], [], [], "RASL pictures after a %s at the end of the gap" % cls
    return rasl, radl, (bla_patches(d0, nal_len) if cls == "CRA" else []), None


def h264_open_i_why(d0: bytes, nal_len: int, h264: dict):
    """why the non-IDR picture starting access unit d0 cannot be the end of a rebuilt H.264 stretch, or None. It must
    be a reference I picture; a non-IDR picture cannot start a new SPS, so our pictures run under the original's
    (frame pictures only: Quick Sync writes no field or MBAFF pictures), with frame_num and POC continuing
    ours (h264_open_plan)"""
    sp = h264["sps"]
    if not sp.get("frame_mbs_only", 0):
        return "is not an IDR and the original is coded interlaced (Quick Sync cannot write the pictures that join it)"
    if "fn_bits" not in sp or sp.get("poc_type") not in (0, 2):
        return "is not an IDR and the original's picture order count type is not joined"
    if h264_recovery_point(d0, nal_len) != 0:
        # without it nothing says the pictures after the I decode without the ones before it (they may refer back,
        # which the rebuilt stretch would answer with other pictures)
        return "is not an IDR and carries no recovery point SEI with recovery_frame_cnt 0"
    i = h264_open_i(d0, nal_len, h264)
    if i is None:
        return "is not an IDR or a reference I picture"
    return None


def h264_open_i(d0: bytes, nal_len: int, h264: dict):
    """{"frame_num", "poc_lsb"} of the reference I slice that starts access unit d0, or None when the first
    picture is not a reference I picture or its header cannot be read"""
    for x in split_nals(d0, nal_len):
        if not x or x[0] & 0x1F in (6, 7, 8, 9):
            continue
        if x[0] & 0x1F != 1 or not x[0] >> 5 & 3:
            return None
        try:
            rb = _unesc(x[1:])
            h = slice_head(rb, False, 1, h264["sps"], h264["pps"])
            if h["kind"] not in (2, 4):
                return None
            r = Bits(rb)
            r.i = h["fn"][0]
            fn = r.u(h264["sps"]["fn_bits"])
            lsb = None
            if h["poc"]:
                r.i = h["poc"][0]
                lsb = r.u(h264["sps"]["poc_bits"])
            return {"frame_num": fn, "poc_lsb": lsb}
        except (IndexError, ValueError, ToolError):
            return None
    return None


def h264_open_plan(n: int, fn_bits: int, poc_type: int, poc_bits: int, i: dict):
    """[(frame_num, poc_lsb or None)] for our n pictures (an IDR, then reference P pictures, decoded in display
    order) in front of the original's I picture i = {"frame_num", "poc_lsb"} so that the I continues them: its frame_num
    follows our last reference picture's (no gap), and its picture order count (derived against our last
    picture's, 8.2.1) is above all of ours. None when n pictures cannot do that: n must be congruent to the I's
    frame_num modulo MaxFrameNum (h264_open_n), and with POC type 0 the steps of at most MaxPicOrderCntLsb/2 - 1
    must reach a count just below the I's."""
    mfn = 1 << fn_bits
    if n < 1 or n % mfn != i["frame_num"] % mfn:
        return None
    out = [(j % mfn, 0 if poc_type == 0 else None) for j in range(n)]
    if poc_type == 2:
        return out
    mpoc = 1 << poc_bits
    if n == 1:
        return out if 0 < i["poc_lsb"] < mpoc // 2 else None
    # our last picture's count T = (I's lsb - 2) mod MaxPicOrderCntLsb, reached in n - 1 steps of 1 .. MaxPicOrderCntLsb/2 - 1
    t = (i["poc_lsb"] - 2) % mpoc
    while t < n - 1:
        t += mpoc
    if t > (n - 1) * (mpoc // 2 - 1):
        return None
    base, extra = divmod(t, n - 1)
    poc = 0
    for j in range(1, n):
        poc += base + (1 if j <= extra else 0)
        out[j] = (j % mfn, poc % mpoc)
    return out


def h264_open_n(i: dict, fn_bits: int, lo: int) -> int:
    """the smallest picture count of at least lo that h264_open_plan takes for the I picture i: frame_num itself,
    plus MaxFrameNum as many times as the lead needs"""
    mfn = 1 << fn_bits
    f = i["frame_num"] % mfn
    n = f
    while n < lo:
        n += mfn
    return n


def h264_restamp(nal: bytes, sps: dict, pps: dict, new_sps: dict, pps_id: int, fn: int, lsb) -> bytes:
    """one of our slice NALs (frame_mbs_only, under our SPS sps / pps) as a slice under the original's SPS new_sps: its
    PPS id (a set of ours that points at that SPS), frame_num and POC lsb written with the original's widths. Refused
    (ToolError) when it is not a reference P or I picture of plain marking: a picture that is no reference picture,
    a B slice, a memory management operation or a bottom field count would break the frame_num run planned"""
    rb = _unesc(nal[1:])
    idr, ref = nal[0] & 0x1F == 5, nal[0] >> 5 & 3
    try:
        h = slice_head(rb, idr, ref, sps, pps)
    except (IndexError, ValueError):
        raise ToolError("our slice header cannot be read") from None
    if not ref or h["kind"] not in (0, 2) or h["mmco"] or pps["bottom_poc"]:
        raise ToolError("our encoder wrote a picture the open-GOP join cannot number (not a reference P or I picture, or it "
                        "changes the reference marking)")
    edits = [(*h["pps"], [_ue(pps_id)]), (*h["fn"], [(fn, new_sps["fn_bits"])])]
    want_poc = new_sps["poc_type"] == 0
    if h["poc"]:
        edits.append((*h["poc"], [(lsb, new_sps["poc_bits"])] if want_poc else []))
    elif want_poc:
        edits.append((h["pocat"], h["pocat"], [(lsb, new_sps["poc_bits"])]))
    return nal[:1] + _esc(_rehead(rb, h, edits, pps["cabac"]))


def h264_recovery_point(d0: bytes, nal_len: int):
    """recovery_frame_cnt of the first recovery point SEI in access unit d0, or None"""
    for x in split_nals(d0, nal_len):
        if not x or x[0] & 0x1F != 6:
            continue
        rb, i = _unesc(x[1:]), 0
        try:
            while i + 2 < len(rb):
                t = 0
                while rb[i] == 255:
                    t, i = t + 255, i + 1
                t, i = t + rb[i], i + 1
                n = 0
                while rb[i] == 255:
                    n, i = n + 255, i + 1
                n, i = n + rb[i], i + 1
                if t == 6:
                    return Bits(rb[i:i + n]).ue()
                i += n
        except (IndexError, ValueError):
            return None
    return None


def h264_sets_for(nals, pps_id: int):
    """(SPS NAL, PPS NAL) the PPS id names, from parameter set NALs (a later set of the same id wins)"""
    pps, sps = {}, {}
    for x in nals:
        if not x:
            continue
        try:
            if x[0] & 0x1F == 8:
                r = Bits(_unesc(x[1:]))
                pps[r.ue()] = (x, r.ue())
            elif x[0] & 0x1F == 7:
                r = Bits(_unesc(x[1:]))
                r.u(24)
                sps[r.ue()] = x
        except (IndexError, ValueError):
            continue
    p = pps.get(pps_id)
    return (sps.get(p[1]), p[0]) if p and p[1] in sps else (None, None)


def h264_ctx(nals, d0: bytes, nal_len: int):
    """what junction_at_b needs of the original at a non-IDR I picture: {"sps", "pps", "sps_nal", "pps_nal"} read with the
    parameter sets in force (nals, then those of the access unit d0), or None when they cannot be read"""
    for x in split_nals(d0, nal_len):
        if not x or x[0] & 0x1F in (6, 7, 8, 9):
            continue
        try:
            r = Bits(_unesc(x[1:]))
            r.ue()
            r.ue()
            pid = r.ue()
        except (IndexError, ValueError):
            return None
        sps_nal, pps_nal = h264_sets_for(list(nals) + inband_sets("V_MPEG4/ISO/AVC", nal_len, d0), pid)
        if sps_nal is None:
            return None
        sp = h264_sps_info(sps_nal)
        if "fn_bits" not in sp or "poc_type" not in sp:
            return None
        pp = fake_il_pps_try(pps_nal)
        return None if pp is None else {"sps": sp, "pps": pp, "sps_nal": sps_nal, "pps_nal": pps_nal}
    return None


def fake_il_pps_try(nal: bytes):
    try:
        return fake_il_pps(nal)
    except ToolError:
        return None


def og_share_why(o: dict, ours: dict, our_pps: dict, our_t8x8: int):
    """why our frame pictures (SPS info ours, PPS our_pps) cannot decode under the original's SPS o, or None. The
    SPS is the original's; only the slices and our PPS are ours, so every tool of the PPS and slices must be one
    the original's profile has, and the picture buffer and size must be ours too."""
    if ours.get("frame_mbs_only") != 1 or "fn_bits" not in ours or ours.get("poc_type") not in (0, 2):
        return "our encode is not a frame_mbs_only stream with picture order count type 0 or 2"
    if o.get("poc_type") not in (0, 2):
        return "the original's picture order count type is %s" % o.get("poc_type")
    if o.get("bit_depth", 8) != 8 or o.get("chroma", 1) != 1 or ours.get("bit_depth", 8) != 8 or ours.get("chroma", 1) != 1:
        return "not 8-bit 4:2:0"
    for k in ("wmb", "hmu", "crop"):
        if o.get(k) != ours.get(k):
            return "the original's SPS codes a different picture size (%s)" % k
    if our_pps["cabac"] and o["profile"] == 66:
        return "the original's profile has no CABAC"
    if our_t8x8 and o["profile"] not in H264_HIGH:
        return "our PPS uses the 8x8 transform, the original's profile has none"
    if o.get("ref", 0) < ours.get("ref", 99):
        return "our encode holds %s reference frames, the original's SPS %s" % (ours.get("ref"), o.get("ref"))
    return None


JOIN_CAP_S = 30.0  # a stretch's end moves on to a cue whose picture can be joined at most this far


def join_why(m, B, og=False):
    """why the original's first video picture at the cue cluster at B cannot be joined (junction_at_b), or None; a
    further video track must be joined too, with no leading pictures (extra_video encodes it as is). og: an H.264
    non-IDR I counts as well where a plan may end at it (shortcut: og_open_why is left to the plan)"""
    nxt = next(m.clusters(B, m.end, strict=False), None)
    for k, n in enumerate(sorted(t["number"] for t in m.tracks.values() if t["type"] == 1)):
        vt = m.tracks[n]
        after = [(t, d) for tr, t, _k, d, _du in nxt[3] if tr == n] if nxt else []
        cp = parse_cp(vt["codec"], vt["private"])
        h264 = h264_ctx(cp["nals"], after[0][1], cp["nal_len"]) if og and after and vt["codec"] == "V_MPEG4/ISO/AVC" else None
        dropped, lead, _p, why = junction_at_b(vt["codec"], cp["nal_len"], after, h264)
        if why or (k and (dropped or lead)):
            return ("video track %d: " % n if k else "") + (why or "leading pictures at the end of the gap")
    return None


def retime(pts, target):
    """map each of our pts to the target slot of the same display rank"""
    order = sorted(set(pts))
    if len(order) != len(target) or len(order) != len(pts):
        raise ToolError("encoder produced %d frames, expected %d" % (len(set(pts)), len(target)))
    slot = dict(zip(order, sorted(target)))
    return [slot[x] for x in pts]


def frame_shift(o_frames, r_frames, guess, search):
    """video offset (replacement - original, seconds) from tiny grey frames [(pts_s, bytes)]: the shift that pairs
    every original frame with the replacement frame nearest to it and differs least. (offset, margin) where
    margin is how much worse the runner-up is, relative."""
    if len(o_frames) < 5 or len(r_frames) < 5:
        return None, 0.0
    rt = [t for t, _ in r_frames]
    step = statistics.median(b - a for a, b in zip(rt, rt[1:])) if len(rt) > 1 else 0.04

    def norm(b):
        m = sum(b) / len(b)
        return [x - m for x in b]
    on = [(t, norm(b)) for t, b in o_frames]
    rn = [norm(b) for _, b in r_frames]
    scores = []
    for t, _ in r_frames:
        d = t - o_frames[0][0]
        if abs(d - guess) > search:
            continue
        cost, n = 0.0, 0
        for ot, ob in on:
            j = bisect.bisect_left(rt, ot + d - step / 2)
            if j >= len(rt) or abs(rt[j] - (ot + d)) > step / 2:
                continue
            cost += sum(abs(x - y) for x, y in zip(ob, rn[j])) / len(ob)
            n += 1
        if n >= len(on) * 0.8:
            scores.append((cost / n, d))
    if not scores:
        return None, 0.0
    scores.sort()
    best = scores[0]
    others = [c for c, d in scores[1:] if abs(d - best[1]) > step / 2]
    margin = (others[0] - best[0]) / max(best[0], 1e-6) if others else 0.0
    return best[1], margin


# ---------------------------------------------------------------- a donor of another size or HDR

# A live rebuild may take a release of any resolution class (a 2160p one for our 1080p file, or the other way
# round): its picture is cropped of its bars, scaled into our active picture and padded back to our frame,
# and an HDR one is tonemapped for our SDR file. A whole-file swap never gets here with another size.
HDR_TRC = ("smpte2084", "arib-std-b67")
DONOR_ASPECT_TOL = 0.01  # active pictures further apart in aspect are framed otherwise (open matte, IMAX)
# frames from the GPU: "format=nv12|p010le" took nv12 for a 10-bit film too and gave wrong pixels (4K lab 12-27)
GPU_DOWN = "scale_vaapi=%sformat=p010,hwdownload,format=p010le"
AREA_STEP = 6            # a 4K file's second area pass searches every 6th frame (4 a second), all decoded on the GPU
EARLY_FIT_WAIT_S = 60.0  # the plan waits this long for an early fit whose key matches, then fits itself
EARLY_FIT_S = 20.0       # the plan waits this long for a donor fit begun before it (one took 11 s beside another film)
DONOR_AREA_S = 20.0      # cropdetect reads this much before the gap (the quick align read it)
GAP_CLEAR_S = 2.0        # ffmpeg reads up to 1.5 s past a picture window; at 0.5 s it scanned gigabytes of zeroed gap (10 s)
# The framing proof: per frame, both 32x18 grey pictures less their mean and divided by their mean |deviation|,
# then the mean |difference|. The same picture scores near 0 whatever its grade or contrast; two unrelated
# ones about 1.41 (sqrt 2, for independent pictures of the same spread). Above this, it is another framing.
DONOR_FRAME_MAX = 0.5
DONOR_FLAT = 2.0         # a frame whose 32x18 grey deviates less than this (0-255) on average proves nothing
DONOR_11_PX = 8          # active pictures this near in size (pixels, either side) are tried laid down 1:1 instead of scaled
DONOR_11_WIN = 0.8       # a 1:1 fit is taken when its mean difference from ours is under this times the scaling's
_FILTERS: set | None = None


def need_filters(names):
    """Refuse unless this ffmpeg has every filter in `names` (zscale needs an ffmpeg built with zimg)"""
    global _FILTERS
    if _FILTERS is None:
        out = run(["ffmpeg", "-hide_banner", "-filters"]).stdout.decode("utf-8", "replace")
        _FILTERS = {ln.split()[1] for ln in out.splitlines() if len(ln.split()) > 2}
    gone = [n for n in names if n not in _FILTERS]
    if gone:
        raise Refuse("this ffmpeg lacks the %s filter needed to fit this release into our picture" % ", ".join(gone))


def _sar(st):
    a, _, b = str(st.get("sample_aspect_ratio") or "1:1").partition(":")
    try:
        return (int(a) / int(b)) if int(a) and int(b or 0) else 1.0
    except ValueError:
        return 1.0


def _cropping(st):
    """(top, bottom, left, right) the container tells the player to cut off this video"""
    sd = next((s for s in st.get("side_data_list") or [] if s.get("side_data_type") == "Frame Cropping"), {})
    return tuple(int(sd.get("crop_" + k) or 0) for k in ("top", "bottom", "left", "right"))


def side_by_side(*fs, most=None):
    """the results of calls that each wait for an ffmpeg or a file of their own (ours and the donor's picture): a viewer
    waits. most: so many at a time"""
    with ThreadPoolExecutor(most or len(fs)) as ex:
        return [x.result() for x in [ex.submit(f) for f in fs]]


def clear_end(cA, need=3.0):
    """where a picture read of `need` seconds of our own file ends before the gap at cA: GAP_CLEAR_S before it, and
    close to it only when the film has not run that long yet"""
    return cA - (GAP_CLEAR_S if cA >= GAP_CLEAR_S + need else 0.5)


def active_area(path, start, dur, w, h, keys=True, vi=0, step=1):
    """(w, h, x, y) of the picture inside its black bars, from cropdetect over the keyframes (every frame
    with keys=False) in [start, start+dur): the largest area any of them shows (a dark scene alone looks
    barred). None when cropdetect says nothing: more frames could still show an area.
    step: of 4K frames, all are decoded on the GPU but only every step-th is downloaded and searched; no crop line
    from that reads every frame as before."""
    gpu = step > 1 and not keys and w > GPU_SHRINK_W and bool(hw_dec())
    # -max_error_rate 1: the decoder reads on past the window, and when that runs into a lost stretch the stub reads
    # as zeros (an MP4's index hands each zeroed sample to it, an error each) ffmpeg failed the call on its error
    # rate, keyframes alone being few (smoke 1900). The frames in the window are what count
    # a non-zero exit is accepted when crop lines were read: VA-API fails the packet straddling the zeroed stretch (EIO), fatal in ffmpeg 7
    r = run(["ffmpeg", "-nostdin", "-v", "info", "-nostats", "-max_error_rate", "1"] + (["-skip_frame", "nokey"] if keys else []) +
            hw_dec() + (["-hwaccel_output_format", "vaapi"] if gpu else []) + ["-ss", "%.3f" % max(0.0, start), "-t", "%.3f" % dur, *coded_in(path),
             "-map", "0:v:%d" % vi, "-an", "-sn", "-dn", "-vf",
             ("select='not(mod(n,%d))',%s,format=yuv420p," % (step, GPU_DOWN % "") if gpu else "") + "cropdetect=limit=0.094:round=2:skip=0:reset=0",
             "-f", "null", "-"], check=False)
    m = re.findall(rb"crop=(\d+):(\d+):(\d+):(\d+)", r.stderr)
    if gpu and not m:
        log.info("cropdetect: GPU pass gave no crop line, every frame instead: %s", err_text(r.stderr)[-200:])
        return active_area(path, start, dur, w, h, keys, vi)
    if r.returncode:
        if not m:
            raise ToolError("ffmpeg failed: " + err_text(r.stderr))
        # the frames were read: the disk alert (it looks for "Input/output error") must not take this for a bad disk
        log.info("cropdetect: ffmpeg exited %d after %d crop lines: %s", r.returncode, len(m), err_text(r.stderr).replace("Input/output error", "read error"))
    if not m:
        return None
    cw, ch, cx, cy = (int(x) for x in m[-1])
    if not cw or not ch:
        return None
    if cw > w or ch > h:
        return (w, h, 0, 0)
    return (cw, ch, cx - cx % 2, cy - cy % 2)


def grow_area(a, b):
    """the smallest (w, h, x, y) that holds both areas; the other when one is None"""
    if a is None or b is None:
        return a or b
    x0, y0, x1, y1 = min(a[2], b[2]), min(a[3], b[3]), max(a[2] + a[0], b[2] + b[0]), max(a[3] + a[1], b[3] + b[1])
    return (x1 - x0, y1 - y0, x0, y0)


def cut_to(oa, o_sar, ra, r_sar):
    """ra cut, centred, to the aspect of our picture oa: an open-matte release keeps only the picture ours
    shows. One with less picture than ours (ours IMAX, theirs scope) is zoomed by it, and the framing proof
    refuses that."""
    (aw, ah, _x, _y), (bw, bh, bx, by) = oa, ra
    oasp, rasp = aw * o_sar / ah, bw * r_sar / bh
    if abs(rasp / oasp - 1) <= DONOR_ASPECT_TOL:
        return ra
    if rasp > oasp:
        nw = round(bh * oasp / r_sar) // 2 * 2
        return (nw, bh, (bx + (bw - nw) // 2) // 2 * 2, by)
    nh = round(bw * r_sar / oasp) // 2 * 2
    return (bw, nh, bx, (by + (bh - nh) // 2) // 2 * 2)


def open_out(osz, oa, rsz, ra, o_sar=1.0, r_sar=1.0):
    """(oa, ra) grown alike as far as both frames reach. They were measured in the seconds before the gap: padded to what
    a dark or a 4:3 scene showed there, every wider scene behind it had black sides (f4 on 100: 0.80 against the
    original, its middle 0.99). Bars both files have stay black; a donor that alone opens up behind the gap shows more."""
    (ow, oh), (rw, rh), (aw, ah, ax, ay), (bw, bh, bx, by) = osz, rsz, oa, ra
    near = lambda o, a, x, r, b, y: max(abs(y - x * r / o), abs(y + b - (x + a) * r / o)) <= 2 + 2 * r / o  # noqa: E731  cropdetect reads to 2 pixels, in both
    if abs((rw * r_sar / rh) / (ow * o_sar / oh) - 1) <= 0.003 and near(ow, aw, ax, rw, bw, bx) and near(oh, ah, ay, rh, bh, by):
        return (ow, oh, 0, 0), (rw, rh, 0, 0)

    def axis(o, a, x, r, b, y):
        k = b / a  # donor pixels to one of ours
        if k > 1:
            m = axis(r, b, y, o, a, x)
            return m[2:] + m[:2]
        lo, hi = min(x * k, y), min((o - x - a) * k, r - y - b)
        if lo + hi < 8:
            return a, x, b, y
        y0, y1 = math.ceil((y - lo) / 2) * 2, math.floor((y + b + hi) / 2) * 2  # even pixels of the smaller frame, the larger's nearest
        x0, x1 = (min(o // 2, max(0, round((x + (v - y) / k) / 2))) * 2 for v in (y0, y1))
        return x1 - x0, x0, y1 - y0, y0
    (nw, nx, mw, mx), (nh, ny, mh, my) = axis(ow, aw, ax, rw, bw, bx), axis(oh, ah, ay, rh, bh, by)
    if abs((mw * r_sar / mh) / (nw * o_sar / nh) - 1) > DONOR_ASPECT_TOL:
        return oa, ra
    return (nw, nh, nx, ny), (mw, mh, mx, my)


def tonemap_vf(rv, pix_fmt):
    """HDR (PQ or HLG) to SDR BT.709 limited range in `pix_fmt`, hable, from the replacement's own tags"""
    rng = {"pc": "full", "jpeg": "full"}.get(rv.get("color_range"), "limited")
    return ("zscale=tin=%s:min=%s:pin=%s:rin=%s:t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
            "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=limited,format=%s" % (
                rv["color_transfer"], rv.get("color_space") or "bt2020nc", rv.get("color_primaries") or "bt2020",
                rng, pix_fmt))


def donor_vf(osz, oa, rsz, ra, o_sar=1.0, r_sar=1.0, tone=None):
    """v's extra filters that put a replacement of size `rsz` (its picture `ra` = (w, h, x, y) inside its
    bars) into ours of size `osz` (ours `oa`): crop its bars (pre_vf), scale to our active picture (fit) and
    pad back to our frame (post_vf); `tone` runs at the smaller of the two pictures. Refuse when the two
    pictures differ in aspect by more than DONOR_ASPECT_TOL."""
    (ow, oh), (rw, rh) = osz, rsz
    (aw, ah, ax, ay), (bw, bh, bx, by) = oa, ra
    oasp, rasp = aw * o_sar / ah, bw * r_sar / bh
    if abs(rasp / oasp - 1) > DONOR_ASPECT_TOL:
        raise Refuse("it is framed otherwise: %.3f:1 inside its bars against our %.3f:1 (open matte or IMAX)" % (
            rasp, oasp))
    pre = ["crop=%d:%d:%d:%d" % (bw, bh, bx, by)] if (bw, bh) != (rw, rh) else []
    post = ["pad=%d:%d:%d:%d:black" % (ow, oh, ax, ay)] if (aw, ah) != (ow, oh) else []
    if tone and bw * bh > aw * ah:
        post.insert(0, tone)  # tonemapped at the smaller picture: a 2160p donor of a 1080p file, a quarter of the pixels
    elif tone:
        pre.append(tone)
    out = {}
    if pre:
        out["pre_vf"] = ",".join(pre)
    if post:
        out["fit"], out["post_vf"] = (aw, ah), ",".join(post)
    return out


def framing_cost(o_frames, r_frames, d, search=0.1):
    """the framing proof's score (see DONOR_FRAME_MAX) of grey frames [(pts_s, bytes)], each of ours paired
    with the replacement's nearest to it, at the shift within `search` of `d` that scores best. None when
    fewer than 5 frames of ours are not flat (DONOR_FLAT) or fewer than 80% of them pair."""
    def norm(b):
        m = sum(b) / len(b)
        dev = sum(abs(x - m) for x in b) / len(b)
        return dev, [(x - m) / max(dev, 1e-6) for x in b]
    on = [(t, n) for t, (dev, n) in ((t, norm(b)) for t, b in o_frames) if dev >= DONOR_FLAT]
    if len(on) < 5 or len(r_frames) < 5:
        return None
    rt = [t for t, _ in r_frames]
    rn = [norm(b)[1] for _, b in r_frames]
    step = statistics.median(b - a for a, b in zip(rt, rt[1:]))
    best = None
    for t in rt:
        dd = t - on[0][0]
        if abs(dd - d) > search:
            continue
        cost, n = 0.0, 0
        for ot, ob in on:
            j = bisect.bisect_left(rt, ot + dd - step / 2)
            if j >= len(rt) or abs(rt[j] - (ot + dd)) > step / 2:
                continue
            cost += sum(abs(x - y) for x, y in zip(ob, rn[j])) / len(ob)
            n += 1
        if n >= len(on) * 0.8 and (best is None or cost / n < best):
            best = cost / n
    return best


# what Quick Sync decodes (codec -> pixel formats); anything else would fall back to a CPU decode
GPU_DECODES = {"h264": ("yuv420p", "yuvj420p"), "hevc": ("yuv420p", "yuv420p10le"), "av1": ("yuv420p", "yuv420p10le"),
               "vp9": ("yuv420p", "yuv420p10le"), "mpeg2video": ("yuv420p",)}


def donor_gpu_blocker(rv):
    """Why Quick Sync cannot decode this donor video stream (ffprobe's), or None; only with CPU video work off.
    A stream with no codec_name is not judged."""
    c, pf = rv.get("codec_name"), rv.get("pix_fmt")
    if cpu_encode() or not c:
        return None
    if c not in GPU_DECODES:
        return "its video is %s, which Quick Sync cannot decode (%s)" % (c, CPU_OFF)
    if pf and pf not in GPU_DECODES[c]:
        return "its %s video is %s, which Quick Sync cannot decode (%s)" % (c, pf, CPU_OFF)
    return None


def donor_fit(src, repl, cA, voff, osz, ovs, rv, rep, vo=0, vr=0):
    """v's extra filters (donor_vf) for a replacement of another picture size or container cropping than ours or HDR for our SDR
    file, with the framing proved on the frames before the gap: {} for one of our size and transfer, so its
    commands are unchanged. Refuse: an SDR picture for our HDR one, framed otherwise, or not proved."""
    if why := donor_gpu_blocker(rv):  # before any frame of it is read
        raise Refuse(why)
    o_trc, r_trc = ovs.get("color_transfer"), rv.get("color_transfer")
    dv = [sd for sd in rv.get("side_data_list") or [] if "dv_bl_signal_compatibility_id" in sd]
    odv = [sd for sd in ovs.get("side_data_list") or [] if "dv_bl_signal_compatibility_id" in sd]
    o5 = bool(odv) and odv[0].get("dv_profile") == 5 and odv[0]["dv_bl_signal_compatibility_id"] == 0
    if o5:
        # profile 5: the base layer is IPTPQc2 samples, right only as they are, and each picture needs its RPU from a
        # donor of the same kind (a profile 8 RPU maps an HDR10 base); plan copies the RPUs and checks every picture has one
        if not (dv and dv[0].get("dv_profile") == 5 and dv[0]["dv_bl_signal_compatibility_id"] == 0):
            raise Refuse("our picture is Dolby Vision profile 5: a donor without profile 5 RPUs cannot fill it")
        if (int(rv.get("width") or 0), int(rv.get("height") or 0)) != tuple(osz) or rv.get("pix_fmt") != ovs.get("pix_fmt"):
            raise Refuse("its profile 5 picture is not our size and format: any scale or conversion would change the IPT samples")
        return {}
    if dv and dv[0]["dv_bl_signal_compatibility_id"] == 0 and not (  # profile 5: its colours come from the RPU, which an encode drops
            dv[0].get("dv_profile") == 8 and (r_trc, rv.get("color_primaries")) == ("smpte2084", "bt2020")):
        raise Refuse("its picture is Dolby Vision profile %s only: without the RPU its colours are wrong" % dv[0].get("dv_profile"))
    if o_trc in HDR_TRC and r_trc not in HDR_TRC:
        raise Refuse("its picture is not HDR (%s): it cannot fill our %s picture" % (r_trc or "untagged", o_trc))
    if o_trc in HDR_TRC and r_trc != o_trc:  # PQ against HLG: its samples under our tags show the wrong brightness
        raise Refuse("its picture is %s, ours %s: another kind of HDR" % (r_trc, o_trc))
    tone = tonemap_vf(rv, ovs.get("pix_fmt") or "yuv420p") if r_trc in HDR_TRC and o_trc not in HDR_TRC else None
    rsz = (int(rv.get("width") or 0), int(rv.get("height") or 0))
    same = rsz == tuple(osz) and _cropping(rv) == _cropping(ovs)  # cropped otherwise: another picture area in the same frame
    if same and not tone:
        return {}
    need_filters((("zscale", "tonemap") if tone else ()) + (() if same else ("cropdetect",)))
    if same:
        rep["donor"] = {"tonemap": r_trc}
        return {"pre_vf": tone}
    if not all(rsz):
        raise Refuse("its picture size cannot be read")
    laps, began = rep.setdefault("plan_laps", {}), time.monotonic()  # it runs beside other steps: lap() sees only its rest
    end = clear_end(cA)
    t0 = max(0.0, end - DONOR_AREA_S)
    span = end - t0
    # ours not by its keyframes: that read ends at the next keyframe after the window, which may lie behind the whole gap
    oa, ra = side_by_side(lambda: active_area(src, t0, span, *osz, keys=False, vi=vo, step=AREA_STEP),
                          lambda: active_area(repl, t0 + voff, span, *rsz, vi=vr))
    whole = lambda a, sz: a is not None and a[:2] == tuple(sz)  # noqa: E731
    fill = lambda a, sz: a or (*sz, 0, 0)  # noqa: E731
    # a dark keyframe looks barred: more frames of a replacement whose keyframes show less than its whole frame
    # (more frames can only grow an area, never one that is whole). A 4K file's pass is
    # sampled and can miss a short bright moment: when the areas still disagree after it, a 4K side that is not whole
    # is read at every frame, as before
    disagree = lambda: cut_to(fill(oa, osz), _sar(ovs), fill(ra, rsz), _sar(rv)) != fill(ra, rsz)  # noqa: E731
    if disagree():
        t_all, k0, k1, full = time.monotonic(), oa, ra, []
        if not whole(ra, rsz):
            ra = grow_area(ra, active_area(repl, t0 + voff, span, *rsz, keys=False, vi=vr, step=AREA_STEP))
        sampled = [sz[0] > GPU_SHRINK_W and bool(hw_dec()) for sz in (osz, rsz)]
        if disagree() and any(sm and not whole(a_, sz) for sm, a_, sz in zip(sampled, (oa, ra), (osz, rsz))):
            full = [sm and not whole(a_, sz) for sm, a_, sz in zip(sampled, (oa, ra), (osz, rsz))]
            oa, ra = side_by_side(lambda: grow_area(oa, active_area(src, t0, span, *osz, keys=False, vi=vo)) if full[0] else oa,
                                  lambda: grow_area(ra, active_area(repl, t0 + voff, span, *rsz, keys=False, vi=vr)) if full[1] else ra)
        log.info("donor area: ours %s / its keyframes %s, then %s %s / %s, %.1f s", k0, k1,
                 "every frame of the 4K side after every %dth" % AREA_STEP if any(full) else ("every %dth frame of 4K" % AREA_STEP if any(sampled) else "every frame"),
                 oa, ra, time.monotonic() - t_all)
    oa, ra = fill(oa, osz), fill(ra, rsz)
    ra0, ra = ra, cut_to(oa, _sar(ovs), ra, _sar(rv))
    laps["fit_area"] = round(time.monotonic() - began, 1)
    # the proof compares the two active pictures; a tonemap runs on a small copy, enough for 32x18 grey
    crop = lambda a, sz: "crop=%d:%d:%d:%d" % a if a[:2] != tuple(sz) else ""  # noqa: E731

    def proof(oa, ra):
        rvf = ",".join(x for x in (crop(ra, rsz), tone and "scale=64:36:flags=area," + tone) if x)
        return framing_cost(*side_by_side(lambda: grey_frames(src, end - 3.0, 3.0, crop(oa, osz), vo, big=osz[0] > GPU_SHRINK_W),
                                          lambda: grey_frames(repl, end - 3.0 + voff - 0.2, 3.4, rvf, vr, big=rsz[0] > GPU_SHRINK_W)), voff)
    cost, boxed = proof(oa, ra), False
    if ra != ra0 and (cost is None or cost > DONOR_FRAME_MAX):
        # less picture than ours (ours IMAX, theirs scope): when it is the middle of ours it goes inside ours
        # with bars for this stretch, a visible change but no stall
        ob = cut_to(ra0, _sar(rv), oa, _sar(ovs))
        bcost = proof(ob, ra0)
        if bcost is not None and bcost <= DONOR_FRAME_MAX:
            oa, ra, cost, boxed = ob, ra0, bcost, True
    laps["fit_proof"] = round(time.monotonic() - began - laps["fit_area"], 1)
    if ra == ra0 and not boxed:  # framed alike
        oa, ra = open_out(osz, oa, rsz, ra, _sar(ovs), _sar(rv))
    out = donor_vf(osz, oa, rsz, ra, _sar(ovs), _sar(rv), tone)
    rep["donor"] = {"size": list(rsz), "ours": list(osz), "area": [list(ra), list(oa)], "tonemap": r_trc if tone else None,
                    "framing": None if cost is None else round(cost, 3), "boxed": boxed, "filters": out}
    dw, dh = abs(oa[0] - ra[0]), abs(oa[1] - ra[1])
    if (cost is not None and cost <= DONOR_FRAME_MAX and not (tone or boxed) and 0 < dw + dh and max(dw, dh) <= DONOR_11_PX
            and abs(_sar(ovs) - 1) < 1e-3 and abs(_sar(rv) - 1) < 1e-3):
        try:  # near-equal sizes: ours and the donor at full size, 5 frames before the gap, from the window the proof read
            t0 = cA - 3.0
            rvf, d0 = crop(ra, rsz), t0 + voff - 0.1
            with ThreadPoolExecutor(3) as ex:  # side by side: a viewer waits
                of_, rf, sf = ex.map(lambda a: grey_frames(*a[:5], size=a[5]), (
                    (src, t0, 0.3, crop(oa, osz), vo, oa[:2]), (repl, d0, 0.5, rvf, vr, ra[:2]),
                    (repl, d0, 0.5, (rvf + "," if rvf else "") + "scale=%d:%d:flags=lanczos" % oa[:2], vr, oa[:2])))
            near = lambda fr, t: min(fr, key=lambda f: abs(f[0] - t), default=(t + 9, b""))  # noqa: E731

            def fit_at(at):
                trios = [(o[1], r[1], q[1]) for o in of_[:5] for r in [near(rf, o[0] + at)] for q in [near(sf, o[0] + at)]
                         if abs(r[0] - o[0] - at) <= 0.02 and abs(q[0] - o[0] - at) <= 0.02]
                return fit_11(oa, ra, trios) if len(trios) >= 3 else None
            pick = fit_at(voff)
            # in a pan a voff one frame off fits at another cut: the frames either side must not name another one
            if pick and any(fit_at(voff + d) not in (None, pick) for d in (of_[0][0] - of_[1][0], of_[1][0] - of_[0][0])):
                pick = None
            if pick:
                out = donor_vf(osz, pick[0], rsz, pick[1], 1.0, 1.0)
            rep["donor"].update(fit11=pick and [list(pick[0]), list(pick[1])], filters=out)
        except Exception as e:  # noqa: BLE001  # a doubt here must never fail a rebuild: today's scaling stands
            log.info("donor 1:1 fit not tried: %s", e)
        laps["fit_11"] = round(time.monotonic() - began - laps["fit_area"] - laps["fit_proof"], 1)
    if cost is None and ra == ra0:
        return out  # too dark (a fade) to prove, but both bars agree over every frame read: as dark to the eye
    if cost is None:
        raise Refuse("its framing cannot be proved: the frames before the gap are too dark or do not pair")
    if cost > DONOR_FRAME_MAX:
        raise Refuse("it is framed otherwise: its picture differs from ours by %.2f (over %.2f)" % (cost, DONOR_FRAME_MAX))
    return out


def early_fit(src, repl, cA, A, pre=None):
    """donor_fit before the plan runs, from the quick audio alignment find_offset tries first and video_align on it:
    (key, fit, rep) with key (repl, A, voff to 1 ms, our size), the arguments the plan's own call must come to
    for this answer to stand; None when the audio is not clear in that window (the plan takes its longer ways).
    pre: the future livestitch gives the plan; its key is published before donor_fit, so the plan knows whether to wait."""
    from . import avistitch, mp4stitch
    m = open_layout(src)
    try:
        if isinstance(m, (mp4stitch.Mp4Layout, avistitch.AviLayout)):
            return None  # an MP4 or AVI plan never takes it
        vt = next(t for t in m.tracks.values() if t["type"] == 1)
    finally:
        m.f.close()
    osz = (vt["w"], vt["h"])
    if cA <= 2.0 + QUICK_ALIGN_S:
        return None
    t0 = time.monotonic()
    off, conf = align(src, repl, cA - 2.0 - QUICK_ALIGN_S, QUICK_ALIGN_S, fine=True)
    if conf < QUICK_CONF:
        return None
    if getattr(pre, "aligned", None) is not None:  # find_offset takes it in place of the same read (after the gap it confirms as ever)
        pre.align = (src, repl, cA, off, conf)
        pre.aligned.set()
    t1 = time.monotonic()
    voff, _margin = video_align(src, repl, clear_end(cA), off, big=osz[0] > GPU_SHRINK_W)
    log.info("early fit: align %.1f s, video_align %.1f s", t1 - t0, time.monotonic() - t1)
    if voff is None or abs(voff - off) > 0.25:
        voff = off
    first = lambda p: next((x for x in ffprobe_json(p, "-show_streams").get("streams", []) if x.get("codec_type") == "video"), {})  # noqa: E731
    rep, key = {}, (repl, A, round(voff, 3), osz)
    if pre is not None:
        pre.key = key
        pre.keyed.set()
    try:
        return key, donor_fit(src, repl, cA, voff, osz, first(src), first(repl), rep), rep
    except Refuse as e:  # a judgement about the donor: the plan refuses the same way (not a read error or abort)
        return key, e, rep


def fit_beside(a, beside, key, args):
    """donor_fit(*args) started beside the plan's other steps"""
    return beside(_fit, getattr(a, "fit_pre", None), key, args)


def _fit(pre, key, args):
    """the early_fit livestitch began before the plan (the future pre) when it came to the same key, else donor_fit(*args).
    One with that key is waited for to its end: a second one beside it would share the GPU and end later. A key not
    known after EARLY_FIT_S, or another one, is no reason to wait."""
    early, why, keyed = None, None, getattr(pre, "keyed", None)
    try:
        if keyed is not None:
            keyed.wait(EARLY_FIT_S)
        if pre is not None:
            if keyed is None or pre.done() or pre.key == key:
                # a limit of its own: one hung GPU decode must not hold the plan for RUN_S per ffmpeg
                early = pre.result(EARLY_FIT_S if keyed is None else EARLY_FIT_WAIT_S)
                why = "failed or no result" if not early else None
            else:
                why = "no key" if pre.key is None else "other key"
    except FutureTimeout:
        why = "timeout"
    if pre is not None:
        log.info("early donor fit %s", "adopted" if early and early[0] == key else "not adopted: %s" % (why or "other key"))
    if not early or early[0] != key:
        return donor_fit(*args)
    _key, fit, r = early
    if isinstance(fit, Refuse):
        raise fit
    rep = args[-1]
    rep.setdefault("plan_laps", {}).update(r.pop("plan_laps", {}))
    rep.update(r)
    return fit


def fit_11(oa, ra, trios):
    """(our area, donor area) as (w, h, x, y) that lay the donor's picture 1:1 into ours, or None. trios: [(ours, donor,
    donor scaled to ours)] grey pictures of our active size, its active size and ours. The smaller size is kept and only
    even offsets are tried (4:2:0 colour); each is measured on 3 strips of 16 lines, every 4th column, against the scaling,
    and one is taken only when its mean difference is under DONOR_11_WIN times the scaling's and any other offset's"""
    (aw, ah, ax, ay), (bw, bh, bx, by) = oa, ra
    w, h = min(aw, bw), min(ah, bh)
    if any(x % 2 for x in (aw, ah, bw, bh)) or aw < 64 or ah < 64 or not trios:
        return None
    n = len(range(8, aw - 8, 4))

    def diff(i, stride, ox, oy, dx, dy):
        tot = 0
        for t in trios:
            for k in (1, 2, 3):
                for y in range(k * ah // 4 - 8, k * ah // 4 + 8):
                    a, b = y * aw + 8, (y - oy + dy) * stride + 8 - ox + dx
                    tot += sum(abs(p - q) for p, q in zip(t[0][a:a + 4 * n - 3:4], t[i][b:b + 4 * n - 3:4]))
        return tot / (len(trios) * 48 * n)
    best, second = sorted((diff(1, bw, ox, oy, dx, dy), (ox, oy, dx, dy)) for ox in range(0, aw - w + 1, 2)
                          for oy in range(0, ah - h + 1, 2) for dx in range(0, bw - w + 1, 2) for dy in range(0, bh - h + 1, 2))[:2]
    if best[0] < DONOR_11_WIN * min(second[0], diff(2, aw, 0, 0, 0, 0)):
        ox, oy, dx, dy = best[1]
        return (w, h, ax + ox, ay + oy), (w, h, bx + dx, by + dy)
    return None


def hevc_il_blocker(m, vt):
    """why an HEVC track's pictures are really interlaced and the GPU rebuild cannot match them, or None. It writes
    progressive frame pictures with no picture timing SEI: right for the common case (progressive pictures a Matroska
    field order tag calls interlaced; lab-proven on real rows), wrong for field pictures (VUI field_seq_flag 1: every
    picture a field, half height) and for frame pictures whose pic_struct SEI says they are interlaced"""
    sps = next((n for n in parse_cp(vt["codec"], vt["private"] or b"")["nals"] if n and nal_type(vt["codec"], n) == 33), None)
    try:
        f = hevc_sps_fields(sps) if sps else {}
        if f.get("field_seq"):
            return "HEVC field pictures (VUI field_seq_flag 1): the GPU encoders write frame pictures"
        if f.get("frame_field_info"):
            from . import ilprobe
            if ilprobe.hevc_form(m, vt, ilprobe.packets(m))["form"].startswith("frame pictures"):
                return "HEVC frame pictures whose pic_struct SEI marks them interlaced: the GPU rebuild writes no picture timing SEI"
    except (IndexError, ValueError, KeyError, StopIteration):
        pass
    return None


class Bits:
    def __init__(self, b):
        self.b, self.i = b, 0

    def u(self, n):
        v = 0
        for _ in range(n):
            v = (v << 1) | ((self.b[self.i >> 3] >> (7 - (self.i & 7))) & 1)
            self.i += 1
        return v

    def ue(self):
        z = 0
        while self.u(1) == 0:
            z += 1
            if z > 32:
                raise ValueError("bad exp-golomb")
        return (1 << z) - 1 + self.u(z)

    def se(self):
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


def _rbsp(nal: bytes) -> bytes:
    return nal[1:].replace(b"\x00\x00\x03", b"\x00\x00")


H264_HIGH = (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135)  # profiles whose SPS carries chroma and depth


def h264_sps_info(sps: bytes, lists=False) -> dict:
    """profile, level, sps_id and (when no scaling matrix) the reference frame count, the frame number and order
    count widths, frame_mbs_only and the VUI's max_num_reorder_frames ("reorder": None without that restriction).
    lists: read on past a scaling matrix. Only for a gate that asks what the stream is: a rewrite under such an
    SPS would decode with lists our encoder did not use, which the missing fields stop."""
    b = _rbsp(sps)
    info = {"profile": b[0], "level": b[2]}
    try:
        r = Bits(b[3:])
        info["sps_id"] = r.ue()
        if b[0] in H264_HIGH:
            info["chroma"] = r.ue()
            if info["chroma"] == 3:
                r.u(1)
            info["bit_depth"] = r.ue() + 8
            r.ue()
            r.u(1)
            if r.u(1):
                if not lists:
                    return info
                for i in range(12 if info["chroma"] == 3 else 8):
                    if r.u(1):
                        last = nxt = 8
                        for _ in range(16 if i < 6 else 64):
                            if nxt:
                                nxt = (last + r.se()) % 256
                            last = nxt or last
        info["fn_bits"] = r.ue() + 4
        poc = info["poc_type"] = r.ue()
        if poc == 0:
            info["poc_bits"] = r.ue() + 4
        elif poc == 1:
            r.u(1)
            r.se()
            r.se()
            for _ in range(r.ue()):
                r.se()
        info["ref"] = r.ue()
        info["gaps"] = r.u(1)
        info["wmb"] = r.ue()
        info["hmu"] = r.ue()
        info["frame_mbs_only"] = r.u(1)
        info["mbaff"] = 0 if info["frame_mbs_only"] else r.u(1)
        info["d8"] = r.u(1)
        info["crop"] = tuple(r.ue() for _ in range(4)) if r.u(1) else None
        info["full_range"] = 0  # until the VUI says otherwise
        info["reorder"] = _h264_vui_reorder(r, info) if r.u(1) else None
    except (IndexError, ValueError):
        pass
    return info


def _h264_vui_reorder(r: Bits, info=None):
    """max_num_reorder_frames of the VUI at r, or None when it carries no bitstream restriction. info, when given,
    takes the video signal type's full range flag"""
    if r.u(1) and r.u(8) == 255:  # aspect ratio
        r.u(32)
    if r.u(1):  # overscan
        r.u(1)
    if r.u(1):  # video signal type
        full = r.u(4) & 1
        if info is not None:
            info["full_range"] = full
        if r.u(1):
            r.u(24)
    if r.u(1):  # chroma location
        r.ue()
        r.ue()
    if r.u(1):  # timing
        r.u(65)
    hrd = 0
    r.hrd_at = r.i
    for _ in range(2):  # NAL then VCL HRD parameters
        if r.u(1):
            hrd = 1
            n = r.ue() + 1
            r.u(8)
            for _ in range(n):
                r.ue()
                r.ue()
                r.u(1)
            r.u(20)
    if hrd:
        r.u(1)
    r.hrd, r.ps_at = hrd, r.i  # fake_il_sps sets the flag at ps_at
    r.u(1)  # pic_struct_present
    if not r.u(1):
        return None
    r.u(1)
    for _ in range(4):
        r.ue()
    return r.ue()


def h264_pps_info(pps: bytes) -> dict:
    b = _rbsp(pps)
    info = {}
    try:
        r = Bits(b)
        r.ue()
        r.ue()
        info["cabac"] = r.u(1)
        r.u(1)
        if r.ue():
            return info
        r.ue()
        r.ue()
        info["weighted"] = r.u(1)
        r.u(2)
        r.se()
        r.se()
        r.se()
        r.u(3)
        tz = (b[-1] & -b[-1]).bit_length() - 1
        if r.i < len(b) * 8 - tz - 1:
            info["t8x8"] = r.u(1)
    except (IndexError, ValueError):
        pass
    return info


# ---------------------------------------------------------------- parameter-set ids
# The rebuilt stretch must never redefine a parameter set the original uses: a decoder (or the H.264
# parser) that keeps its sets across a seek, or reads only up to the first slice, would decode the
# original's pictures after B with ours. So our sets get ids the original does not use. libx264 takes
# one (sps-id sets its SPS and PPS id); for the other encoders the ids are rewritten here, in our sets and
# in every slice header. A PPS id of 15..30 is 9 bits as ue(v), the 0 the encoders write is 1 bit: the
# slice data behind it moves by exactly one byte, so CABAC and entry-point alignment stay valid.

PPS_REWRITE_IDS = range(15, 31)
# With a shared SPS that has short-term sets, each of our non-IDR slices gets one bit (set_nal_ids): their
# PPS is a second one with one reserved slice header bit and an id of 7..14 (7 bits), so it grows by 8 too.
PPS_RPS_IDS = range(7, 15)


def _unesc(b: bytes) -> bytes:
    return b.replace(b"\x00\x00\x03", b"\x00\x00")


def _esc(b: bytes) -> bytes:
    out = re.sub(rb"\x00\x00(?=[\x00-\x03])", b"\x00\x00\x03", b)
    return out + b"\x03" if b.endswith(b"\x00\x00") else out  # cabac_zero_words at the end


def _ue(k: int):
    v = k + 1
    return v, 2 * v.bit_length() - 1


def _se(v: int):
    return _ue(2 * v - 1 if v > 0 else -2 * v)


def _splice_bits(rbsp: bytes, lo: int, hi: int, new) -> bytes:
    """rbsp with the bits [lo, hi) of its payload (before the trailing bits) replaced by new [(value, nbits)]"""
    total, n = len(rbsp) * 8, int.from_bytes(rbsp, "big")
    if not n:
        raise ValueError("no trailing bits")
    tz = (n & -n).bit_length() - 1
    n >>= tz + 1
    tail = total - tz - 1 - hi
    out, outn = n >> (tail + hi - lo), lo
    for v, k in new:
        out, outn = out << k | v, outn + k
    out, outn = out << tail | n & ((1 << tail) - 1), outn + tail
    out, outn = out << 1 | 1, outn + 1
    pad = -outn % 8
    return (out << pad).to_bytes((outn + pad) // 8, "big")


def _hevc_sps_id_pos(rbsp: bytes) -> int:
    r = Bits(rbsp)
    r.u(4)
    m = r.u(3)
    r.u(1)
    r.u(96)
    if m:
        fl = [(r.u(1), r.u(1)) for _ in range(m)]
        for _ in range(m, 8):
            r.u(2)
        for pp, lp in fl:
            r.u(88 if pp else 0)
            r.u(8 if lp else 0)
    return r.i


def ps_ids(codec: str, nals) -> tuple:
    """(vps ids, sps ids, pps ids) of the parameter sets in nals"""
    vps, sps, pps = set(), set(), set()
    try:
        for x in nals:
            if codec == "V_MPEG4/ISO/AVC":
                t, r = x[0] & 0x1F, Bits(_unesc(x[1:]))
                if t == 7:
                    r.u(24)
                    sps.add(r.ue())
                elif t == 8:
                    pps.add(r.ue())
            else:
                t, rb = (x[0] >> 1) & 0x3F, _unesc(x[2:])
                if t == 32:
                    vps.add(rb[0] >> 4)
                elif t == 33:
                    r = Bits(rb)
                    r.i = _hevc_sps_id_pos(rb)
                    sps.add(r.ue())
                elif t == 34:
                    r = Bits(rb)
                    pps.add(r.ue())
    except (IndexError, ValueError):
        raise OrigRefuse("the original's parameter sets cannot be read") from None
    return vps, sps, pps


def free_id(used, ids) -> int:
    i = next((i for i in ids if i not in used), None)
    if i is None:
        raise OrigRefuse("the original uses every parameter set id the rebuilt stretch could take")
    return i


def pick_ps_ids(codec: str, nals) -> dict:
    """ids for our sets that no set of the original has: {"sps", "pps"} (HEVC also "vps")"""
    vps, sps, pps = ps_ids(codec, nals)
    ids = {"sps": free_id(sps, range(32 if codec == "V_MPEG4/ISO/AVC" else 16)), "pps": free_id(pps, PPS_REWRITE_IDS)}
    if codec != "V_MPEG4/ISO/AVC":
        ids["vps"] = free_id(vps, range(16))
    return ids


def _zero(*ids):
    if any(ids):
        raise ToolError("the encoder wrote a parameter set id other than 0")


def _grow_byte(rb: bytes, lo: int, hi: int, new) -> bytes:
    """rb with its bits [lo, hi) replaced by new [(value, nbits)], 8 bits longer: what follows moves one byte on"""
    if sum(k for _v, k in new) != hi - lo + 8:
        raise ValueError("a slice header edit must add one byte")
    q, k = divmod(hi, 8)
    out = int.from_bytes(rb[:q + 1], "big") >> ((q + 1) * 8 - lo)
    for v, n in new:
        out = out << n | v
    out = out << (8 - k) | rb[q] & ((1 << (8 - k)) - 1)
    return out.to_bytes(q + 2, "big") + rb[q + 1:]


def set_nal_ids(codec: str, nal: bytes, ids: dict):
    """nal with the ids of the original's sets avoided: our sets (ids all 0) get ids, our slices the PPS id.
    With ids["share"] (HEVC) our VPS and SPS are dropped (None) and our PPS points at the original's SPS;
    with ids["rps"] too (the bits of a POC lsb) our PPS is also sent as ids["pps2"] (a list of two) for the
    non-IDR slices, which say they code their own short-term set (7.3.6.1, 7.3.7)."""
    avc = codec == "V_MPEG4/ISO/AVC"
    hdr = 1 if avc else 2
    t = nal[0] & 0x1F if avc else (nal[0] >> 1) & 0x3F
    if not avc and t in (32, 33) and ids.get("share"):
        return None
    rb = _unesc(nal[hdr:])
    if avc and t == 7:
        r = Bits(rb)
        r.u(24)
        lo = r.i
        _zero(r.ue())
        return nal[:hdr] + _esc(_splice_bits(rb, lo, r.i, [_ue(ids["sps"])]))
    if (avc and t == 8) or (not avc and t == 34):
        r = Bits(rb)
        _zero(r.ue(), r.ue())
        hi = r.i
        one = nal[:hdr] + _esc(_splice_bits(rb, 0, hi, [_ue(ids["pps"]), _ue(ids["sps"])]))
        if avc or not ids.get("rps"):
            return one
        dep, out_flag, extra = r.u(1), r.u(1), r.u(3)
        if out_flag or extra:
            raise ToolError("our PPS has slice header fields the shared SPS's slices are not rewritten for")
        two = _splice_bits(rb, 0, hi + 5, [_ue(ids["pps2"]), _ue(ids["sps"]), (dep, 1), (0, 1), (1, 3)])
        return [one, nal[:hdr] + _esc(two)]
    if not avc and t == 32:
        _zero(rb[0] >> 4)
        return nal[:hdr] + _esc(_splice_bits(rb, 0, 4, [(ids["vps"], 4)]))
    if not avc and t == 33:
        lo = _hevc_sps_id_pos(rb)
        r = Bits(rb)
        r.i = lo
        _zero(r.ue(), rb[0] >> 4)
        rb = _splice_bits(rb, lo, r.i, [_ue(ids["sps"])])
        return nal[:hdr] + _esc(_splice_bits(rb, 0, 4, [(ids["vps"], 4)]))
    if not (t in (1, 5) if avc else t <= 9 or 16 <= t <= 21):
        return nal
    r = Bits(rb[:32])
    if avc:
        r.ue()
        r.ue()
        first = 1
    else:
        first = r.u(1)
        r.u(1 if 16 <= t <= 23 else 0)
    p = r.i
    _zero(r.ue())
    if avc or not ids.get("rps") or t in (19, 20):
        return nal[:hdr] + _esc(_grow_byte(rb, p, p + 1, [_ue(ids["pps"])]))
    # a slice with a POC: after its POC lsb, short_term_ref_pic_set_sps_flag (0: its set is coded here), then
    # inter_ref_pic_set_prediction_flag, which a set coded after the SPS's sets has; 0, as ours is not predicted
    if not first:
        raise ToolError("our encoder wrote more than one slice to a picture")
    r.ue()  # slice_type (the PPS has no pic_output_flag, 4:2:0 no colour_plane_id)
    r.u(ids["rps"])
    if r.u(1):
        raise ToolError("our slice names a short-term set of its SPS")
    e = r.i
    mid = Bits(rb)
    mid.i = p + 1
    new = [_ue(ids["pps2"]), (0, 1), (mid.u(e - p - 1), e - p - 1), (0, 1)]  # PPS id, slice_reserved_flag, .., flag
    return nal[:hdr] + _esc(_grow_byte(rb, p, e, new))


def set_ids(codec: str, data: bytes, n: int, ids) -> bytes:
    """length-prefixed NAL units with set_nal_ids applied to each"""
    if not ids:
        return data
    out = []
    for x in split_nals(data, n):
        y = set_nal_ids(codec, x, ids)
        out += [] if y is None else y if isinstance(y, list) else [y]
    return length_prefixed(out, n)


# ---------------------------------------------------------------- fake-interlaced H.264
# Arrow Lake Quick Sync encodes no field or MBAFF pictures (lab 2416: h264_qsv and mpeg2_qsv refuse +ildct+ilme,
# h264_vaapi ignores it, hevc_qsv is progressive only). x264's --fake-interlaced is the way round: each woven
# frame, as decoded, is coded as a progressive frame picture and the stream says it is interlaced. Ours gets an
# SPS with frame_mbs_only_flag 0 and mb_adaptive_frame_field_flag 0 (the original's is usually MBAFF, so a frame
# coded without MBAFF cannot decode under it: our own SPS id, see pick_ps_ids), a field_pic_flag of 0 in every
# slice header, VUI pic_struct_present_flag 1 and a picture timing SEI with pic_struct 3 or 4 per picture.

def fake_il_order(sp: dict, field_order):
    """True (top field displayed first) or False (bottom first) when a stretch of an original with SPS info sp
    and ffprobe field_order is to be marked interlaced; None for a frame_mbs_only original or progressive content"""
    if sp.get("frame_mbs_only", 1):
        return None
    return {"tt": True, "bt": True, "bb": False, "tb": False}.get(field_order)


def field_frames(target, cues, sc):
    """target (frame times in ticks) with each field pair of a field-coded (PAFF) original folded to its first field's
    time: those packets are fields at 40+ a second, the decode gives one frame per pair, and we code frames.
    Unchanged when the packets are frames (under 40 a second). shortcut: needs an even count that starts at a pair
    and cues on pair starts, else ToolError; no gaps are looked for"""
    if len(target) < 2 or mean_period(target, sc) >= NS / 40:
        return target
    if len(target) % 2 or any(t not in target[0::2] for t in cues):
        raise ToolError("the gap's field pictures do not pair up into frames")
    return target[0::2]


def fake_il_sps(nal: bytes) -> bytes:
    """a progressive SPS (frame_mbs_only 1, no scaling matrix; an HRD is dropped) as a frame_mbs_only 0, not MBAFF one of the
    same pictures: the map unit rows halve (one per field pair), the bottom and top crop is in units of 4 rows, and
    the VUI says pic_struct_present_flag 1"""
    rb = _unesc(nal[1:])
    try:
        r = Bits(rb)
        prof = r.u(8)
        r.u(16)
        r.ue()
        if prof in H264_HIGH:
            if r.ue() == 3:
                r.u(1)
            r.ue()
            r.ue()
            r.u(1)
            if r.u(1):
                raise ToolError("our SPS has a scaling matrix")
        r.ue()
        poc = r.ue()
        if poc == 0:
            r.ue()
        elif poc == 1:
            raise ToolError("our SPS has picture order count type 1")
        r.ue()
        r.u(1)
        r.ue()
        h_lo = r.i
        h = r.ue()
        h_hi = fm_lo = r.i
        if r.u(1) != 1 or h % 2 == 0:
            raise ToolError("our SPS is not frame_mbs_only with an even number of macroblock rows")
        if not r.u(1):
            raise ToolError("our SPS has direct_8x8_inference_flag 0")
        edits = []
        if r.u(1):
            c_lo = [r.i]
            c = [r.ue() for _ in range(4)]
            c_lo += [r.i]
            if c[2] % 2 or c[3] % 2:
                raise ToolError("our SPS crops an odd number of 2-row units")
            edits.append((c_lo[0], c_lo[1], [_ue(c[0]), _ue(c[1]), _ue(c[2] // 2), _ue(c[3] // 2)]))
        vui_at = r.i
        if r.u(1):
            _h264_vui_reorder(r)
            # an HRD goes (decoding needs none, and the timing SEI would carry its delays): both flags 0
            vui = (r.hrd_at, r.ps_at + 1, [(0, 1), (0, 1), (1, 1)])
        else:
            vui = (vui_at, vui_at + 1, [(1, 1), (0, 7), (1, 1), (0, 1)])  # no optional field but pic_struct_present
    except (IndexError, ValueError):
        raise ToolError("our SPS cannot be read") from None
    edits += [vui, (fm_lo, fm_lo + 1, [(0, 1), (0, 1)]), (h_lo, h_hi, [_ue((h + 1) // 2 - 1)])]  
    for lo, hi, new in sorted(edits, key=lambda e: -e[0]):
        rb = _splice_bits(rb, lo, hi, new)
    return nal[:1] + _esc(rb)


def fake_il_pps(nal: bytes) -> dict:
    """the PPS fields a slice header is read with"""
    try:
        r = Bits(_unesc(nal[1:]))
        r.ue()
        r.ue()
        f = {"cabac": r.u(1), "bottom_poc": r.u(1)}
        if r.ue():
            raise ToolError("our PPS has slice groups")
        r.ue()
        r.ue()
        f["weighted"], f["bipred"] = r.u(1), r.u(2)
        lo = r.i
        f["qp"] = 26 + r.se()
        f["qp_at"] = (lo, r.i)
        r.se()
        r.se()
        f["dbk"] = r.u(1)
        r.u(1)
        f["redundant"] = r.u(1)
        return f
    except (IndexError, ValueError):
        raise ToolError("our PPS cannot be read") from None


def slice_head(rb: bytes, idr: bool, ref: int, sps: dict, pps: dict) -> dict:
    """bit positions in a slice's RBSP header (frame_mbs_only 1 or field_pic_flag 0 slices of a progressive-coded
    frame): {"pps": (lo, hi), "fn": (lo, hi), "ins" (where field_pic_flag goes), "poc": (lo, hi) or None, "end"},
    "kind" 0 P, 1 B, 2 I, 3 SP, 4 SI, "idc" cabac_init_idc, "qpd" slice_qp_delta, "qpd_at" its (lo, hi). IndexError / ValueError on a header that cannot be read."""
    r = Bits(rb)
    r.ue()
    k = r.ue() % 5
    p_lo = r.i
    r.ue()
    out = {"kind": k, "pps": (p_lo, r.i), "fn": (r.i, r.i + sps["fn_bits"])}
    r.u(sps["fn_bits"])
    out["ins"] = r.i
    if idr:
        r.ue()
    out["poc"], out["pocat"], out["mmco"] = None, r.i, False
    if sps["poc_type"] == 0:
        out["poc"] = (r.i, r.i + sps["poc_bits"])
        r.u(sps["poc_bits"])
        if pps["bottom_poc"]:
            r.se()
    elif sps["poc_type"] != 2:
        raise ToolError("our slice's picture order count type is not read")
    if pps["redundant"]:
        r.ue()
    if k == 1:
        r.u(1)
    if k in (0, 1, 3) and r.u(1):  # num_ref_idx_active_override
        r.ue()
        if k == 1:
            r.ue()
    for _ in range(2 if k == 1 else 1 if k in (0, 3) else 0):  # ref_pic_list_modification
        if r.u(1):
            while r.ue() != 3:
                r.ue()
    if (pps["weighted"] and k in (0, 3)) or (pps["bipred"] == 1 and k == 1):
        raise ToolError("our slice has a prediction weight table")
    if ref:  # dec_ref_pic_marking
        if idr:
            r.u(2)
        elif r.u(1):
            out["mmco"] = True
            while (op := r.ue()) != 0:
                if op in (1, 3):
                    r.ue()
                if op in (2, 3, 6):
                    r.ue()
                if op == 4:
                    r.ue()
    out["idc"] = r.ue() if pps["cabac"] and k in (0, 1, 3) else 0
    lo = r.i
    out["qpd"] = r.se()
    out["qpd_at"] = (lo, r.i)
    if pps["dbk"] and r.ue() != 1:
        r.se()
        r.se()
    out["end"] = r.i
    if r.i > len(rb) * 8:
        raise IndexError
    return out


# CABAC (9.3.4.2): rangeTabLPS by pStateIdx and (range >> 6) & 3, and transIdxLPS by pStateIdx
_LPS = (
    (128, 176, 208, 240), (128, 167, 197, 227), (128, 158, 187, 216), (123, 150, 178, 205), (116, 142, 169, 195),
    (111, 135, 160, 185), (105, 128, 152, 175), (100, 122, 144, 166), (95, 116, 137, 158), (90, 110, 130, 150),
    (85, 104, 123, 142), (81, 99, 117, 135), (77, 94, 111, 128), (73, 89, 105, 122), (69, 85, 100, 116),
    (66, 80, 95, 110), (62, 76, 90, 104), (59, 72, 86, 99), (56, 69, 81, 94), (53, 65, 77, 89), (51, 62, 73, 85),
    (48, 59, 69, 80), (46, 56, 66, 76), (43, 53, 63, 72), (41, 50, 59, 69), (39, 48, 56, 65), (37, 45, 54, 62),
    (35, 43, 51, 59), (33, 41, 48, 56), (32, 39, 46, 53), (30, 37, 43, 50), (29, 35, 41, 48), (27, 33, 39, 45),
    (26, 31, 37, 43), (24, 30, 35, 41), (23, 28, 33, 39), (22, 27, 32, 37), (21, 26, 30, 35), (20, 24, 29, 33),
    (19, 23, 27, 31), (18, 22, 26, 30), (17, 21, 25, 28), (16, 20, 23, 27), (15, 19, 22, 25), (14, 18, 21, 24),
    (14, 17, 20, 23), (13, 16, 19, 22), (12, 15, 18, 21), (12, 14, 17, 20), (11, 14, 16, 19), (11, 13, 15, 18),
    (10, 12, 15, 17), (10, 12, 14, 16), (9, 11, 13, 15), (9, 11, 12, 14), (8, 10, 12, 14), (8, 9, 11, 13),
    (7, 9, 11, 12), (7, 9, 10, 12), (7, 8, 10, 11), (6, 8, 9, 11), (6, 7, 9, 10), (6, 7, 8, 9), (2, 2, 2, 2))
_LPS_NEXT = (0, 0, 1, 2, 2, 4, 4, 5, 6, 7, 8, 9, 9, 11, 11, 12, 13, 13, 15, 15, 16, 16, 18, 18, 19, 19, 21, 21, 22, 22, 23, 24,
             24, 25, 26, 26, 27, 27, 28, 29, 29, 30, 30, 30, 31, 32, 32, 33, 33, 33, 34, 34, 35, 35, 35, 36, 36, 36, 37, 37, 37, 38, 38, 63)
# (m, n) of mb_skip_flag's first context (ctxIdx 11 in a P slice, 24 in a B slice) by cabac_init_idc (Table 9-13/9-14): in a
# picture of skipped macroblocks every neighbour is skipped, so the flag never leaves that one context
_SKIP_CTX = {0: ((23, 33), (22, 25), (29, 16)), 1: ((18, 64), (26, 34), (20, 40))}


def _cabac_skips(n: int, m_n, qp: int) -> bytes:
    """the CABAC slice data (9.3.4.2's encoder) of n macroblocks that are all mb_skip_flag 1, end_of_slice_flag 1 on the last,
    flushed with its rbsp_stop_one_bit and padded with zero bits to the byte"""
    pre = min(126, max(1, ((m_n[0] * min(51, max(0, qp))) >> 4) + m_n[1]))
    state, mps = (63 - pre, 0) if pre <= 63 else (pre - 64, 1)
    low, rng, first, out, outst = 0, 510, True, [], 0

    def put(b):
        nonlocal first, outst
        if first:
            first = False
        else:
            out.append(b)
        out.extend([1 - b] * outst)
        outst = 0

    def renorm():
        nonlocal low, rng, outst
        while rng < 256:
            if low < 256:
                put(0)
            elif low >= 512:
                low -= 512
                put(1)
            else:
                low -= 256
                outst += 1
            rng, low = rng << 1, low << 1

    for i in range(n):
        lps = _LPS[state][rng >> 6 & 3]
        rng -= lps
        if not mps:  # the bin is 1
            low, rng = low + rng, lps
            if state == 0:
                mps = 1
            state = _LPS_NEXT[state]
        else:
            state = min(state + 1, 62)
        renorm()
        rng -= 2  # end_of_slice_flag
        if i == n - 1:
            low += rng
            rng = 2
            renorm()
            put(low >> 9 & 1)
            out.extend([low >> 8 & 1, 1])  # ((low >> 7) & 3) | 1
        else:
            renorm()
    out.extend([0] * (-len(out) % 8))
    return int("".join(map(str, out)), 2).to_bytes(len(out) // 8, "big")


def h264_skip_slice(nal: bytes, sps: dict, pps: dict, mbs: int) -> bytes:
    """a P or B slice NAL with the header of nal and every one of the picture's mbs macroblocks skipped: a picture that
    decodes as its references' (a B: their mean) in a few bytes, whatever the picture it replaces would have cost. One slice
    a picture, frame macroblocks only, as Quick Sync writes them; ToolError for a slice it cannot be made from"""
    rb = _unesc(nal[1:])
    try:
        h = slice_head(rb, nal[0] & 0x1F == 5, nal[0] >> 5 & 3, sps, pps)
        first = Bits(rb).ue()
    except (IndexError, KeyError, ValueError):
        raise ToolError("the slice header cannot be read") from None
    if first or h["kind"] not in (0, 1) or nal[0] & 0x1F != 1 or not sps.get("frame_mbs_only", 1):
        raise ToolError("not a whole-picture P or B slice of frame macroblocks")
    end = h["end"]
    head = int.from_bytes(rb[:(end + 7) // 8], "big") >> (-end % 8)
    if pps["cabac"]:
        pad = -end % 8
        body = _cabac_skips(mbs, _SKIP_CTX[h["kind"]][h["idc"]], pps["qp"] + h["qpd"])
        return nal[:1] + _esc((head << pad | (1 << pad) - 1).to_bytes((end + pad) // 8, "big") + body)
    v, k = _ue(mbs)  # mb_skip_run, then the stop bit
    bits = end + k + 1
    pad = -bits % 8
    return nal[:1] + _esc((((head << k | v) << 1 | 1) << pad).to_bytes((bits + pad) // 8, "big"))


def _rehead(rb: bytes, h: dict, edits, cabac: int) -> bytes:
    """rb with the header bits of edits [(lo, hi, [(value, nbits)])] (apart) replaced. CAVLC slice data follows the
    header bit by bit; a CABAC slice's data starts on a byte boundary, so its alignment bits (ones) are laid anew"""
    edits = sorted(edits, key=lambda e: -e[0])
    if not cabac:
        for lo, hi, new in edits:
            rb = _splice_bits(rb, lo, hi, new)
        return rb
    end = h["end"]
    d = (end + 7) // 8
    head = int.from_bytes(rb[:d], "big") >> (d * 8 - end)
    for lo, hi, new in edits:
        low = end - hi
        nb = sum(n for _v, n in new)
        mid = 0
        for v, n in new:
            mid = mid << n | v
        end_new = end - (hi - lo) + nb
        tail = head & ((1 << low) - 1)
        top = head >> (low + hi - lo)
        head = ((top << nb | mid) << low) | tail
        end = end_new
    pad = -end % 8
    head = head << pad | (1 << pad) - 1
    return head.to_bytes((end + pad) // 8, "big") + rb[d:]


def h264_pad(nal: bytes, gap: int, sps: dict, pps: bytes, used: dict, taken=None):
    """the one slice NAL of a CABAC picture made gap bytes longer with the picture as it is, or None where that cannot be.
    3 bytes at a time are a cabac_zero_word (7.3.2.8) at its end. The rest comes from its header, a byte longer or shorter when
    it names a copy of our PPS (the NAL pps) with another id and initial QP: slice_qp_delta makes up for the QP. used: the copies
    made so far {id: (initial QP, NAL)}; one is added where none of them does and taken, the PPS ids of the stream, is given"""
    try:
        p, rb, prb = fake_il_pps(pps), _unesc(nal[1:]), _unesc(pps[1:])
        if not p["cabac"] or not sps.get("frame_mbs_only", 1):
            return None
        h = slice_head(rb, nal[0] & 0x1F == 5, nal[0] >> 5 & 3, sps, p)
        r = Bits(prb)
        r.ue()
    except (ToolError, IndexError, KeyError, ValueError):
        return None

    def edits(i, q):
        return [(*h["pps"], [_ue(i)]), (*h["qpd_at"], [_se(p["qp"] + h["qpd"] - q)])]

    def off(c):  # bits from a header a byte longer or shorter: one of the two and zero words close any gap
        return abs(abs(sum(new[0][1] - (hi - lo) for lo, hi, new in edits(*c))) - 8)

    new = []
    if taken is not None:  # an id of every code length, the last one: fewest zero bits, so no emulation prevention byte comes in
        free = [next((i for i in range(min(2 ** (k + 1) - 2, 255), 2 ** k - 2, -1) if i not in taken and i not in used), None) for k in range(9)]
        new = sorted(((i, q) for i in free if i is not None for q in range(52)), key=off)
    for c in [None] + [(i, q) for i, (q, _n) in used.items()] + new:
        out = nal if c is None else nal[:1] + _esc(_rehead(rb, h, edits(*c), 1))
        rest = len(nal) + gap - len(out)
        if rest >= 0 and rest % 3 == 0:
            if c and c[0] not in used:
                one = _splice_bits(_splice_bits(prb, *p["qp_at"], [_se(c[1] - 26)]), 0, r.i, [_ue(c[0])])
                used[c[0]] = (c[1], pps[:1] + _esc(one))
            return out + b"\0\0\3" * (rest // 3)
    return None


def fake_il_slice(nal: bytes, sps: dict, pps: dict) -> bytes:
    """a slice NAL with field_pic_flag 0 added behind its frame_num (7.3.3). The bits behind move by one; a CABAC
    slice's data starts on a byte boundary, so its alignment bits are laid anew"""
    rb = _unesc(nal[1:])
    try:
        h = slice_head(rb, nal[0] & 0x1F == 5, nal[0] >> 5 & 3, sps, pps)
    except (IndexError, ValueError):
        raise ToolError("our slice header cannot be read") from None
    ins, end = h["ins"], h["end"]
    if not pps["cabac"]:
        return nal[:1] + _esc(_splice_bits(rb, ins, ins, [(0, 1)]))
    d = (end + 7) // 8
    head = int.from_bytes(rb[:d], "big") >> (d * 8 - end)
    low = end - ins
    head = head >> low << (low + 1) | head & ((1 << low) - 1)
    pad = -(end + 1) % 8
    head = head << pad | (1 << pad) - 1
    return nal[:1] + _esc(head.to_bytes((end + 1 + pad) // 8, "big") + rb[d:])


def fake_il_au(data: bytes, n: int, sps: dict, pps: dict, tff: bool) -> bytes:
    """a length-prefixed access unit with fake_il_slice on its slices and the picture timing SEI (pic_struct 3 top
    field first, 4 bottom first; two clock timestamp flags, 0) in front of the first"""
    sei = bytes([0x06, 0x01, 0x01, 0x32 if tff else 0x42, 0x80])
    out, first = [], True
    for x in split_nals(data, n):
        if x and x[0] & 0x1F == 6:  # the encoder's own SEI (buffering period, timing) belongs to its HRD
            continue
        if x and x[0] & 0x1F == 7:  # the encoder's in-band SPS is progressive: it must be ours, or it wins over ours
            x = fake_il_sps(x)
        if x and x[0] & 0x1F in (1, 5):
            out += [sei] * first
            first = False
            x = fake_il_slice(x, sps, pps)
        out.append(x)
    return length_prefixed(out, n)


# ---------------------------------------------------------------- a shared HEVC SPS
# A decoder that meets an SPS other than the one it decodes with sets itself up again: ffmpeg's HEVC decoder
# asks for its output format anew, and a hardware decode (Plex's NVDEC -> scale_cuda transcode) tears its
# frame pool and filters down and up again, which Plex's transcoder did not survive at a rebuilt stretch
# (live test 12-13: both GPU conversions died there and started over in software). So when libx265 can
# encode the stretch for the original's own SPS, the stretch sends no SPS of its own: its PPS (an id of its
# own, PPS changes cost nothing) points at the original's SPS. That needs every SPS field the slices are
# parsed and decoded with to be the same, and our picture buffer and reorder needs within the original's.
# The original's short-term sets are the exception: libx265 writes none and codes each slice's own, which
# the original's SPS decodes once each slice has the one bit sets in an SPS add (set_nal_ids, ids["rps"]).

SPS_SAME = ("max_sub_layers_minus1", "chroma_format_idc", "width", "height", "conf_win", "bit_depth_luma",
            "bit_depth_chroma", "log2_max_poc_lsb", "log2_min_cb", "log2_diff_max_min_cb", "log2_min_tb",
            "log2_diff_max_min_tb", "tu_depth_inter", "tu_depth_intra", "scaling_list", "amp", "sao", "pcm",
            "num_st_rps", "st_rps", "long_term", "lt_sps", "tmvp", "strong_intra")


def _st_rps(r, idx, sets):
    """short-term set idx of an SPS, as derived (7.4.8): ((delta POC, used), ...) before the picture, then after"""
    if idx and r.u(1):  # inter_ref_pic_set_prediction_flag: predicted from the set before it
        ref_neg, ref_pos = sets[idx - 1]
        d = (1 - 2 * r.u(1)) * (r.ue() + 1)
        nn, n = len(ref_neg), len(ref_neg) + len(ref_pos)
        used, use = [], []
        for _ in range(n + 1):
            u = r.u(1)
            used.append(u)
            use.append(1 if u else r.u(1))
        neg = [(ref_pos[j][0] + d, used[nn + j]) for j in range(len(ref_pos) - 1, -1, -1)
               if ref_pos[j][0] + d < 0 and use[nn + j]]
        if d < 0 and use[n]:
            neg.append((d, used[n]))
        neg += [(ref_neg[j][0] + d, used[j]) for j in range(nn) if ref_neg[j][0] + d < 0 and use[j]]
        pos = [(ref_neg[j][0] + d, used[j]) for j in range(nn - 1, -1, -1) if ref_neg[j][0] + d > 0 and use[j]]
        if d > 0 and use[n]:
            pos.append((d, used[n]))
        pos += [(ref_pos[j][0] + d, used[nn + j]) for j in range(len(ref_pos))
                if ref_pos[j][0] + d > 0 and use[nn + j]]
        return tuple(neg), tuple(pos)
    nneg, npos = r.ue(), r.ue()
    if nneg + npos > 16:
        raise ValueError("short-term set of %d pictures" % (nneg + npos))
    neg, pos, p = [], [], 0
    for _ in range(nneg):
        p -= r.ue() + 1
        neg.append((p, r.u(1)))
    p = 0
    for _ in range(npos):
        p += r.ue() + 1
        pos.append((p, r.u(1)))
    return tuple(neg), tuple(pos)


def _sps_tail(r, f):
    """the SPS from num_short_term_ref_pic_sets to strong_intra_smoothing_enabled_flag, into f"""
    n = f["num_st_rps"] = r.ue()
    if n > 64:
        raise ValueError("%d short-term sets" % n)
    sets = []
    for i in range(n):
        sets.append(_st_rps(r, i, sets))
    f["st_rps"] = tuple(sets)
    f["long_term"] = r.u(1)
    lt = []
    if f["long_term"]:
        k = r.ue()
        if k > 32:
            raise ValueError("%d long-term pictures" % k)
        lt = [(r.u(f["log2_max_poc_lsb"]), r.u(1)) for _ in range(k)]
    f["lt_sps"] = tuple(lt)
    f["tmvp"], f["strong_intra"] = r.u(1), r.u(1)
    f["vui_at"] = r.i  # drop_hrd edits the VUI from here
    r.scan, r.full = None, 0
    try:
        f["vui_colour"] = _vui_colour(r)
    except IndexError:
        f["vui_colour"] = None
    f["field_seq"], f["frame_field_info"] = r.scan or (None, None)  # None: the VUI is absent or unreadable
    f["full_range"] = r.full
    return f


def _vui_colour(r):
    """(colour primaries, transfer) of the VUI that follows strong_intra_smoothing, or None where it names none"""
    if not r.u(1):
        return None
    if r.u(1) and r.u(8) == 255:  # aspect ratio: Extended_SAR
        r.u(32)
    if r.u(1):  # overscan
        r.u(1)
    colour = None
    if r.u(1):  # video signal type: format, full range, then the colour description
        r.full = r.u(4) & 1
        if r.u(1):
            colour = (r.u(8), r.u(8))
    try:  # then the matrix, chroma location, neutral chroma, and the two flags that say how fields are coded
        if colour:
            r.u(8)
        if r.u(1):
            r.ue()
            r.ue()
        r.u(1)
        r.scan = (r.u(1), r.u(1))
    except (IndexError, ValueError):
        pass
    return colour


def base_colour(vt):
    """(colour primaries, transfer) of a video track's picture: its Colour element, else its SPS's VUI; None when
    neither says (profile 5's IPT base has none)"""
    if vt.get("colour"):
        return vt["colour"]
    sps = next((n for n in parse_cp(vt["codec"], vt["private"] or b"")["nals"] if n and nal_type(vt["codec"], n) == 33), None)
    try:
        return hevc_sps_fields(sps).get("vui_colour") if sps and vt["codec"] == "V_MPEGH/ISO/HEVC" else None
    except (IndexError, ValueError):
        return None


def hevc_sps_fields(nal: bytes) -> dict:
    """the fields of an HEVC SPS up to its VUI flag, its short-term sets and long-term pictures as derived;
    "stop" names a part this reads no further than (scaling list data or PCM: neither can be shared)"""
    rb = _unesc(nal[2:])
    r = Bits(rb)
    f = {"vps_id": r.u(4)}
    msl = f["max_sub_layers_minus1"] = r.u(3)
    r.i = _hevc_sps_id_pos(rb)
    f["profile_idc"] = rb[1] & 0x1F
    f["tier"], f["level_idc"] = rb[1] >> 5 & 1, rb[12]
    f["sps_id"] = r.ue()
    cf = f["chroma_format_idc"] = r.ue()
    if cf == 3:
        f["separate_colour_plane"] = r.u(1)
    f["width"], f["height"] = r.ue(), r.ue()
    f["conf_win"] = (r.ue(), r.ue(), r.ue(), r.ue()) if r.u(1) else (0, 0, 0, 0)
    f["bit_depth_luma"], f["bit_depth_chroma"] = r.ue() + 8, r.ue() + 8
    f["log2_max_poc_lsb"] = r.ue() + 4
    every = r.u(1)
    dpb = [(r.ue() + 1, r.ue(), r.ue()) for _ in range(0 if every else msl, msl + 1)]
    f["dpb"], f["reorder"], f["latency_plus1"] = dpb[-1]
    f["log2_min_cb"] = r.ue() + 3
    f["log2_diff_max_min_cb"] = r.ue()
    f["log2_min_tb"] = r.ue() + 2
    f["log2_diff_max_min_tb"] = r.ue()
    f["tu_depth_inter"], f["tu_depth_intra"] = r.ue(), r.ue()
    f["scaling_list"] = r.u(1)
    if f["scaling_list"] and r.u(1):
        f["stop"] = "scaling list data in the SPS"
        return f
    f["amp"], f["sao"], f["pcm"] = r.u(1), r.u(1), r.u(1)
    if f["pcm"]:
        f["stop"] = "PCM"
        return f
    return _sps_tail(r, f)


def _latency(f):
    return None if not f["latency_plus1"] else f["reorder"] + f["latency_plus1"] - 1


def sps_share_why(of: dict, nf: dict, refs: int | None = None, lat: int | None = None) -> list:
    """why our SPS fields nf cannot be decoded with the original's of ([] when they can). refs: the references
    libx265 was given; with no reordered picture its slices hold those and the one decoded, whatever
    picture buffer it writes (max(reorder + 2, ref) + 1: 3 for an original of 2, 12-13)"""
    why = ["%s: %s" % (w, x["stop"]) for w, x in (("original", of), ("ours", nf)) if x.get("stop")]
    if why:
        return why
    # Main and Main 10 have no SPS extensions (range extension tools need RExt profiles)
    why = ["%s profile %d" % (w, x["profile_idc"]) for w, x in (("original", of), ("ours", nf))
           if x["profile_idc"] not in (1, 2)]
    own = ("num_st_rps", "st_rps") if nf.get("num_st_rps") == 0 else ()  # our slices code every set
    why += ["%s differ" % k if k in ("st_rps", "lt_sps") else "%s %s, ours %s" % (k, of.get(k), nf.get(k))
            for k in SPS_SAME + ("separate_colour_plane",) if k not in own and of.get(k) != nf.get(k)]
    return why + reorder_why(of, nf, refs, lat)


def reorder_why(of: dict, nf: dict, refs: int | None = None, lat: int | None = None) -> list:
    """why our pictures reorder deeper or hold more than the original's SPS allows ([] when they do not). lat: the
    most pictures ours can wait, when known from how they were encoded and their SPS leaves it unbounded"""
    why = []
    need = {"dpb": refs + 1 if refs and nf["reorder"] == 0 else nf["dpb"], "reorder": nf["reorder"]}
    for k in ("dpb", "reorder"):
        if need[k] > of[k]:
            why.append("our %s %d is over the original's %d" % (k, need[k], of[k]))
    lo, ln = _latency(of), _latency(nf)
    ln = lat if ln is None else ln
    if lo is not None and (ln is None or ln > lo):
        why.append("our latency %s is over the original's %d" % (ln, lo))
    return why


def x265_match(of: dict):
    """(libx265 parameters for an SPS the original's of decodes our slices with, why not or None)"""
    if of.get("stop"):
        return [], of["stop"]
    ctu, min_cu = 1 << (of["log2_min_cb"] + of["log2_diff_max_min_cb"]), 1 << of["log2_min_cb"]
    max_tu = 1 << (of["log2_min_tb"] + of["log2_diff_max_min_tb"])
    if (ctu not in (16, 32, 64) or min_cu not in (8, 16, 32) or of["log2_min_tb"] != 2 or max_tu not in (4, 8, 16, 32)
            or not (0 <= of["tu_depth_inter"] <= 3 and 0 <= of["tu_depth_intra"] <= 3) or of["max_sub_layers_minus1"]
            or of["profile_idc"] not in (1, 2) or not 4 <= of["log2_max_poc_lsb"] <= 16):
        return [], "the original's coding tree is not one libx265 writes"
    p = ["ctu=%d" % ctu, "min-cu-size=%d" % min_cu, "max-tu-size=%d" % max_tu,
         "tu-inter-depth=%d" % (of["tu_depth_inter"] + 1), "tu-intra-depth=%d" % (of["tu_depth_intra"] + 1),
         "amp=%d" % of["amp"], "sao=%d" % of["sao"], "temporal-mvp=%d" % of["tmvp"],
         "strong-intra-smoothing=%d" % of["strong_intra"], "log2-max-poc-lsb=%d" % of["log2_max_poc_lsb"]]
    if of["scaling_list"]:
        p.append("scaling-list=default")
    if of["amp"]:
        p.append("rect=1")
    # libx265 reorders 2 pictures with a B-pyramid, 1 without, none with no B-frames; its picture buffer is
    # max(reorder + 2, ref) + 1 and its latency increase the B-frame count. The probe checks what it wrote.
    # With no B-frames its slices need only ref + 1: sps_share_why is told the references.
    lat = _latency(of)
    for reorder in range(min(of["reorder"], 2), -1, -1):
        bf = (0, 2, 3)[reorder]
        if lat is not None:
            bf = min(bf, lat - reorder)
        if bf >= reorder and (reorder + 3 if reorder else 2) <= of["dpb"]:
            break
    else:
        return [], "the original's picture buffer (%d) is smaller than libx265 can use" % of["dpb"]
    p += ["bframes=%d" % bf, "b-pyramid=%d" % (1 if reorder == 2 else 0), "ref=%d" % max(1, min(3, of["dpb"] - 1))]
    return p, None


# hevc_qsv settings tried, best first, for an original Intel's encoder may have written (TIERING_QSV on). Its
# trees are 64 pixels like libx265's; which of its other SPS fields (reference
# sets, transform depth, AMP, picture buffer, VUI) follow these options is not known: offload.qsv_survey on a
# box with the iGPU answers it. (low_power: 1 is VDENC, 0 the full encoder; B-frames; references or 0 for the
# default; B-frame reference strategy or 0 for the default)
QSV_SHARE = ((0, 0, 0, 0), (0, 3, 0, 1), (1, 0, 0, 0), (0, 0, 3, 0), (1, 2, 0, 1))
_QSV_SHARED: dict = {}  # (original SPS, w, h, pix_fmt) -> the QSV_SHARE entry that keeps it, or None: none does
QSV_OWN_PRESET = "medium"  # an own-SPS stretch's -preset: the entries of QSV_SHARE run on the encoder's default (medium); veryfast (target usage 7) scored SSIM 0.970 at the original's byte room (lab 3252)
QSV_OWN_BF = (7, 3, 2, 0)  # an own-SPS stretch's -bf: 7 writes what no -bf does (reorder 3, wait 7), 3 (reorder 2), 2 (reorder 1), 0; a number, so reorder_why knows the wait
_QSV_OWN_FIT: dict = {}  # (original's reorder, dpb, latency, w, h, pix_fmt, pinned level) -> the QSV_OWN_BF entry that fits
_QSV_LEVEL_OK: dict = {}  # (-level, w, h, pix_fmt) -> whether hevc_qsv writes that level (and the high tier from 4)
HEVC_LEVELS = (10, 20, 21, 30, 31, 40, 41, 50, 51, 52, 60, 61, 62)  # -level values: level_idc / 3


def qsv_on() -> bool:
    return os.environ.get("TIERING_QSV", "0") not in ("", "0")


DRM_SYSFS = "/sys/class/drm"


BUILTIN_PCI = "0000:00:02.0"  # the Intel chip built into the processor; a card (an Arc too) is never the one to use


class NoIntelChip(OSError):
    """the built-in chip has no render node here, or the node that was named is another device's"""


_CHIP_SAID: list = []


def chip_alert(e) -> None:
    """says once per process that the built-in chip is missing (the same fault asked again says nothing more)"""
    if not _CHIP_SAID:
        _CHIP_SAID.append(1)
        log.error("no video rebuild is possible: %s", e)


def _pci_of(node: str) -> str:
    return os.path.basename(os.path.realpath("%s/%s/device" % (DRM_SYSFS, node)))


def intel_node() -> str:
    """the render node of the built-in chip, found by its PCI address; TIERING_QSV_DEVICE may name it but is checked"""
    nodes = sorted(os.path.basename(p) for p in glob.glob(DRM_SYSFS + "/renderD*"))
    named = os.environ.get("TIERING_QSV_DEVICE")
    if named:
        if nodes and _pci_of(os.path.basename(named)) != BUILTIN_PCI:
            raise NoIntelChip("TIERING_QSV_DEVICE %s is not the built-in chip (PCI %s)" % (named, BUILTIN_PCI))
        return named
    for n in nodes:
        if _pci_of(n) == BUILTIN_PCI:
            return "/dev/dri/" + n
    if nodes:
        raise NoIntelChip("the built-in chip (PCI %s) has no render node here; the others belong to other work" % BUILTIN_PCI)
    return "/dev/dri/renderD128"  # shortcut: no drm entries in sysfs to check (a test box), the default node


def qsv_device_args(frames=False) -> list:
    """the QSV device ffmpeg opens first (frames in system memory: the encoder uploads them itself); frames=True: a VA-API device with QSV derived from it, for frames that stay on the GPU"""
    if frames:
        return ["-init_hw_device", "vaapi=va:" + intel_node(), "-init_hw_device", "qsv=qs@va", "-filter_hw_device", "va"]
    return ["-init_hw_device", "qsv=qs:hw,child_device=" + intel_node()]


def hw_dec() -> list:
    """input options that decode on the Intel GPU (VA-API) into system memory (video_cmd's gpu_frames form keeps them on the GPU), filters and encoder unchanged. H.264,
    HEVC and AV1 decoding is exact, so the pictures are the ones the CPU decodes; ffmpeg decodes in software what the
    GPU cannot. With TIERING_QSV on; TIERING_HWDEC=0 turns it off"""
    if not qsv_on() or os.environ.get("TIERING_HWDEC", "1") == "0":
        return []
    return ["-hwaccel", "vaapi", "-hwaccel_device", intel_node()]


_CODED: list | None = None


def coded_in(path) -> list:
    """the input `path` of a video decode, its frames in the size the stream codes (ffprobe's width and height). ffmpeg 7.1
    and newer also cuts off what the container tells the player to hide (Matroska PixelCrop, MP4 clap): a rebuilt stretch
    plays under that same cropping, so it needs the whole coded picture. Older ones neither do that nor know the value"""
    global _CODED
    if _CODED is None:
        _CODED = ["-apply_cropping", "codec"] if b"\n-apply_cropping" in run(["ffmpeg", "-hide_banner", "-h", "long"]).stdout else []
    return [*_CODED, "-i", path]


def qsv_args(s) -> list:
    lp, bf, refs, bs = s
    return (["-low_power", str(lp), "-bf", str(bf)] + (["-refs", str(refs)] if refs else [])
            + (["-b_strategy", str(bs)] if bs else []))


def qsv_may_share(of: dict) -> bool:
    """whether hevc_qsv may write the original's SPS: Main or Main 10 with 64-pixel trees, 8-pixel minimum
    units and 4-pixel minimum transforms, as Intel's encoder codes them, no scaling list"""
    return (not of.get("stop") and of["profile_idc"] in (1, 2) and not of["max_sub_layers_minus1"]
            and of["log2_min_cb"] + of["log2_diff_max_min_cb"] == 6 and of["log2_min_cb"] == 3
            and of["log2_min_tb"] == 2 and not of["scaling_list"])


# ---------------------------------------------------------------- AV1: OBUs and the sequence header

def leb128(n: int) -> bytes:
    out = bytearray()
    while n > 0x7F:
        out.append(0x80 | n & 0x7F)
        n >>= 7
    return bytes(out) + bytes([n])


def split_obus(data: bytes) -> list:
    """[(type, the OBU, its payload)] of a Matroska AV1 block or of av1C's configOBUs. The last OBU of a block
    may come without a size field: every OBU returned has one, so another may follow it. ValueError when the
    bytes are not OBUs"""
    out, i = [], 0
    try:
        while i < len(data):
            h = data[i]
            p = i + 1 + (h >> 2 & 1)
            n = len(data) - p
            if h & 2:
                n = k = 0
                while True:
                    n |= (data[p] & 0x7F) << k
                    p, k = p + 1, k + 7
                    if not data[p - 1] & 0x80:
                        break
            if h & 0x80 or p + n > len(data):
                raise ValueError("not an OBU")
            out.append((h >> 3 & 15, bytes([h | 2]) + data[i + 1:i + 1 + (h >> 2 & 1)] + leb128(n) + data[p:p + n],
                        data[p:p + n]))
            i = p + n
    except IndexError:
        raise ValueError("not an OBU") from None
    return out


def av1_seq_fields(p: bytes) -> dict:
    """the fields of a sequence header OBU's payload; "stop" names a layout this does not read (no stretch is
    rebuilt under it)"""
    r, f = Bits(p), {}

    def u(k, n):
        f[k] = r.u(n)
        return f[k]
    try:
        u("seq_profile", 3)
        u("still_picture", 1)
        if r.u(1):
            return dict(f, stop="a still picture header")
        if r.u(1):  # timing_info
            f["timing"] = [r.u(32), r.u(32), r.u(1)]
            if f["timing"][2]:
                z = 0
                while not r.u(1):
                    z += 1
                f["timing"].append(r.u(z) + (1 << z) - 1)
            if r.u(1):
                return dict(f, stop="decoder model info")
        delay = r.u(1)
        if r.u(5):
            return dict(f, stop="more than one operating point")
        u("operating_point_idc", 12)
        if u("seq_level_idx", 5) > 7:
            u("seq_tier", 1)
        if delay and r.u(1):
            u("initial_display_delay_minus_1", 4)
        wb, hb = u("frame_width_bits_minus_1", 4), u("frame_height_bits_minus_1", 4)
        u("max_frame_width_minus_1", wb + 1)
        u("max_frame_height_minus_1", hb + 1)
        if r.u(1):
            return dict(f, stop="frame id numbers")
        for k in ("use_128x128_superblock", "enable_filter_intra", "enable_intra_edge_filter",
                  "enable_interintra_compound", "enable_masked_compound", "enable_warped_motion", "enable_dual_filter"):
            u(k, 1)
        if u("enable_order_hint", 1):
            u("enable_jnt_comp", 1)
            u("enable_ref_frame_mvs", 1)
        f["screen_content_tools"] = 2 if r.u(1) else r.u(1)  # 2: every frame chooses
        f["integer_mv"] = (2 if r.u(1) else r.u(1)) if f["screen_content_tools"] else 2
        if f["enable_order_hint"]:
            u("order_hint_bits_minus_1", 3)
        for k in ("enable_superres", "enable_cdef", "enable_restoration"):
            u(k, 1)
        hb = r.u(1)
        f["bit_depth"] = (12 if r.u(1) else 10) if f["seq_profile"] == 2 and hb else 10 if hb else 8
        f["mono_chrome"] = 0 if f["seq_profile"] == 1 else r.u(1)
        f["color"] = [r.u(8), r.u(8), r.u(8)] if r.u(1) else [2, 2, 2]
        if f["mono_chrome"]:
            u("color_range", 1)
            f["subsampling"] = (1, 1)
        elif f["color"] == [1, 13, 0]:  # sRGB: full range 4:4:4, no bits
            f["color_range"], f["subsampling"] = 1, (0, 0)
        else:
            u("color_range", 1)
            if f["seq_profile"] == 2 and f["bit_depth"] == 12:
                x = r.u(1)
                f["subsampling"] = (x, r.u(1) if x else 0)
            else:
                f["subsampling"] = ((1, 1), (0, 0), (1, 0))[f["seq_profile"]]
            if f["subsampling"] == (1, 1):
                u("chroma_sample_position", 2)
        if not f["mono_chrome"]:
            u("separate_uv_delta_q", 1)
        u("film_grain_params_present", 1)
    except IndexError:
        return {"stop": "a sequence header that cannot be read"}
    return f


# The sequence header fields a frame's bits are read by: a frame of ours decodes under the original's header
# when ours has the same of these. The fields left out change no decoded picture:
# - seq_level_idx and seq_tier name the conformance point the stream claims; the original's claim stays, and
#   a stretch of the same picture size at no more than the original's bytes stays under it;
# - timing_info without a decoder model is a frame rate hint (Matroska's block times are the clock), and
#   initial_display_delay a buffering hint; neither puts a bit into a frame;
# - the colour description, colour range and chroma sample position say how decoded samples are shown, and
#   the original's stay in force (what they change in the syntax, mono_chrome and subsampling, is compared);
# - frame_width_bits and frame_height_bits size a field only a frame with frame_size_override_flag carries:
#   av1_ours refuses such a frame of ours.
AV1_SAME = ("seq_profile", "still_picture", "operating_point_idc", "max_frame_width_minus_1",
            "max_frame_height_minus_1", "use_128x128_superblock", "enable_filter_intra", "enable_intra_edge_filter",
            "enable_interintra_compound", "enable_masked_compound", "enable_warped_motion", "enable_dual_filter",
            "enable_order_hint", "enable_jnt_comp", "enable_ref_frame_mvs", "screen_content_tools", "integer_mv",
            "order_hint_bits_minus_1", "enable_superres", "enable_cdef", "enable_restoration", "bit_depth",
            "mono_chrome", "subsampling", "separate_uv_delta_q", "film_grain_params_present")
AV1_DV = b"\x04\xb5\x00\x3b"  # a metadata OBU of ITU-T T.35 type, country 0xB5, provider 0x003B: Dolby Vision's RPU
AV1_HDR10P = b"\x04\xb5\x00\x3c"  # the same with provider 0x003C: HDR10+ (per picture, like the RPU)


AV1_FIXED = {"uv": "separate_uv_delta_q", "sct": "screen_content_tools", "lr": "enable_restoration",
             "oh": "order_hint_bits_minus_1", "grain": "film_grain_params_present", "wm": "enable_warped_motion",
             "rmv": "enable_ref_frame_mvs"}


def av1_seq_edits(of: dict, nf: dict) -> dict:
    """the frame header rewrites (av1_uv_edit) under which frames written under header nf decode under of: fields
    that only add or drop a bit or two of a frame header, never one of its tile data (so not the coding tools):
    uv +1 insert diff_uv_delta / -1 delete it; sct delete allow_screen_content_tools (the original has no tools);
    lr zero lr_type for that many planes; oh (bits of ours, bits of theirs) drop the high bits of order_hint;
    grain append apply_grain 0; wm insert allow_warped_motion 0 and rmv use_ref_frame_mvs 0: of those two tools
    the sequence header only says that an inter frame's header has the switch (AV1 5.9.2), which tile data and
    motion vector prediction then go by (read_motion_mode, motion_field_estimation)"""
    g = lambda f, k: f.get(k, 0)  # noqa: E731
    if of.get("stop") or nf.get("stop"):
        return {}
    ed = {}
    if g(of, "separate_uv_delta_q") != g(nf, "separate_uv_delta_q"):
        ed["uv"] = g(of, "separate_uv_delta_q") - g(nf, "separate_uv_delta_q")
    if g(of, "screen_content_tools") == 0 and g(nf, "screen_content_tools") == 2:
        ed["sct"] = 1
    if g(of, "enable_restoration") and not g(nf, "enable_restoration"):
        ed["lr"] = 1 if of["mono_chrome"] else 3
    if g(of, "enable_order_hint") and g(nf, "enable_order_hint") and g(of, "order_hint_bits_minus_1") < g(nf, "order_hint_bits_minus_1"):
        ed["oh"] = (of["order_hint_bits_minus_1"] + 1, nf["order_hint_bits_minus_1"] + 1)  # 128 frames still tell before from after
    if g(of, "film_grain_params_present") and not g(nf, "film_grain_params_present"):
        ed["grain"] = 1
    for k in ("wm", "rmv"):  # that way only: a frame of ours with the switch may have turned the tool on
        if g(of, AV1_FIXED[k]) and not g(nf, AV1_FIXED[k]):
            ed[k] = 1
    return ed


def av1_seq_why(of: dict, nf: dict, fix=False) -> list:
    """the fields that keep frames written under sequence header nf from decoding under of; empty: they do.
    fix: our frames get the av1_seq_edits rewrites, so the fields those cover do not count (integer_mv: with no
    screen content tools in the original, it is never read)"""
    stop = of.get("stop") or nf.get("stop")
    ed = av1_seq_edits(of, nf) if fix else {}
    skip = {AV1_FIXED[k] for k in ed} | ({"integer_mv"} if "sct" in ed else set())
    return [stop] if stop else [k for k in AV1_SAME if of.get(k, 0) != nf.get(k, 0) and k not in skip]


# An original whose coding tools no encoder here writes (the symbols of filter-intra, the intra edge filter and
# the compound modes are in the tile data: no rewrite) gets a stretch that is a coded video sequence of its own:
# our sequence header in front of each rebuilt key frame, the original's back in force at the key frame at B
# (AV1 7.5: a new sequence starts at a shown key frame with a sequence header in front of it). What stays the
# same is the picture a player set up for the original: ffmpeg's av1 decoder takes each new header as it comes
# but keeps its hardware decoder (VAAPI config and surfaces) as the first header made it, so profile, bit depth,
# subsampling and the largest frame size cannot change, and the colour fields say how every frame is shown.
# Matroska's AV1 mapping wants one header for the whole track; libdav1d and ffmpeg's decoder do not hold to it.
# shortcut: the frame header's render_size is not read (as under the original's header), compare it at a key
# frame of each when an encoder turns up that renders another size than it codes.
AV1_OWN_SAME = ("seq_profile", "still_picture", "operating_point_idc", "max_frame_width_minus_1", "max_frame_height_minus_1",
                "bit_depth", "mono_chrome", "subsampling", "color", "color_range", "chroma_sample_position")


def av1_own_why(of: dict, nf: dict) -> list:
    """the fields that keep frames under sequence header nf from standing in the original's file (header of) as a
    sequence of their own; empty: they can. Film grain as av1_seq_edits has it: ours may go without the
    original's, not add one"""
    stop = of.get("stop") or nf.get("stop")
    grain = nf.get("film_grain_params_present", 0) > of.get("film_grain_params_present", 0)
    return [stop] if stop else [k for k in AV1_OWN_SAME if of.get(k) != nf.get(k)] + ["film_grain_params_present"] * grain


# shortcut: a key frame at B whose header is in CodecPrivate alone is refused: the rebuilt range ends at B and
# no byte after it moves, so there is no room to write the header into that block. Such a block is not a key
# frame by Matroska's mapping and ffmpeg's decoder finds no header after a seek to it; make room (the cluster
# header moved back) when a file like that turns up.
def av1_own_end_why(block: bytes, meta: bytes = b""):
    """None when a sequence of our own can end at this block of the original: a shown key frame (av1_key_why)
    that brings the original's sequence header itself, for a player coming out of our frames, and every kind of
    the original's HDR10 metadata (meta) in force; else what it is"""
    if why := av1_key_why(block):
        return why
    ob = split_obus(block)
    if not any(t == 1 for t, _o, _p in ob):
        return "a key frame without a sequence header in its block (one of our own cannot end there)"
    kinds = lambda obus: {p[:1] for t, _o, p in obus if t == 5 and p[:1] in (b"\x01", b"\x02")}  # noqa: E731
    if meta and kinds(split_obus(meta)) - kinds(ob):
        # dav1d drops mastering display and content light at a new sequence; no byte goes in at B to bring them
        return "a key frame without the original's HDR10 metadata in its block (a player coming out of our own sequence drops it)"
    return None


def av1_key_why(data: bytes):
    """None when the block starts with a key frame that shows itself (it refreshes every reference slot: a
    decoder may start there, whatever came before), else what it starts with. A hidden key frame, shown
    later by show_existing_frame, is AV1's open GOP: frames after it may use ones before it"""
    try:
        b = next(p for t, _o, p in split_obus(data) if t in (3, 6))[0]
    except (ValueError, IndexError, StopIteration):
        return "unreadable"
    if b & 0xF0 == 0x10:  # show_existing_frame 0, frame_type KEY_FRAME, show_frame 1
        return None
    return "a forward key frame" if b & 0x80 or not b & 0x60 else "not a key frame"


def av1_size_override(p: bytes, f: dict) -> int:
    """frame_size_override_flag of a frame (header) OBU's payload under sequence header fields f"""
    r = Bits(p)
    if r.u(1):  # show_existing_frame: no frame size
        return 0
    ft, show = r.u(2), r.u(1)
    r.u((not show) + (ft != 3 and not (ft == 0 and show)) + 1)  # showable_frame, error_resilient_mode, disable_cdf_update
    if (r.u(1) if f["screen_content_tools"] == 2 else f["screen_content_tools"]) and f["integer_mv"] == 2:
        r.u(1)  # force_integer_mv
    return 1 if ft == 3 else r.u(1)


def av1_orig(private: bytes, block: bytes):
    """(sequence header OBU, HDR10 metadata OBUs, the header's fields) in force at a key frame block of the
    original: the block's own before CodecPrivate's (ffmpeg's libsvtav1 puts a header there that its frames do
    not use). Unsupported names what no stretch is rebuilt around"""
    try:
        both = [split_obus(block), split_obus(private[4:]) if private[:1] == b"\x81" else []]
    except ValueError:
        raise Unsupported("AV1 key frame cannot be read") from None
    seq = next((x for ob in both for x in ob if x[0] == 1), None)
    f = av1_seq_fields(seq[2]) if seq else {"stop": "no sequence header"}
    if f.get("stop"):
        raise Unsupported("AV1 with " + f["stop"])
    # content light level (1) and mastering display (2)
    meta = [b"".join(o for t, o, p in ob if t == 5 and p[:1] in (b"\x01", b"\x02")) for ob in both]
    return seq[1], meta[0] or meta[1], f


# libaom's switch for each tool of the sequence header
AOM_TOOLS = (("enable-filter-intra", "enable_filter_intra"), ("enable-intra-edge-filter", "enable_intra_edge_filter"),
             ("enable-interintra-comp", "enable_interintra_compound"), ("enable-masked-comp", "enable_masked_compound"),
             ("enable-warped-motion", "enable_warped_motion"), ("enable-dual-filter", "enable_dual_filter"),
             ("enable-order-hint", "enable_order_hint"), ("enable-dist-wtd-comp", "enable_jnt_comp"),
             ("enable-ref-frame-mvs", "enable_ref_frame_mvs"), ("enable-cdef", "enable_cdef"),
             ("enable-restoration", "enable_restoration"))
# a film grain table of one entry without grain: libaom then writes film_grain_params_present and adds none
AV1_NO_GRAIN = ("filmgrn1\nE 0 9223372036854775807 0 0 1\n\tp 0 6 0 8 0 0 128 192 256 128 192 256\n"
                "\tsY 0 \n\tsCb 0 \n\tsCr 0 \n\tcY \n\tcCb 0\n\tcCr 0\n")
# The CPU encodes tried in turn for an AV1 original, one per set of tools they write into the sequence header
# (labs, ffmpeg 7.1 with SVT-AV1 2.3 and libaom 3, 180p to 1080p, 8 and 10 bit). libsvtav1 takes switches for
# cdef, restoration and film grain only; its other tools follow the preset: 10 has warped motion, the intra
# edge filter and reference MVs, 8 inter-intra compounds too, 6 filter-intra too, 2 masked and distance-weighted
# compounds too. libaom writes what av1_params asks, in realtime usage without inter-intra, dual filter,
# distance-weighted compounds or restoration.
# shortcut: libaom's good-quality usage, which writes those four, codes a second key frame after every forced
# one, so no interval of it fits the cues; an original with them and a tool libsvtav1 lacks is refused. Add
# that usage when a libaom keeps to the forced key frames.
AV1_CPU = (("libsvtav1", "10"), ("libaom-av1", None), ("libsvtav1", "8"), ("libsvtav1", "6"), ("libsvtav1", "2"))
AV1_ENCS = ("libsvtav1", "libaom-av1", "av1_qsv")
# (original sequence header, w, h, pix_fmt, encoder, preset) -> av1_seq_why, av1_seq_edits and av1_own_why of what
# it writes, and that header's (OBU, fields)
_AV1_FIT: dict = {}


def av1_params(v) -> list:
    """the encoder's switches for the tools of the original's sequence header, v["av1"]"""
    g = lambda k: v["av1"].get(k, 0)  # noqa: E731
    if v["enc"] == "libsvtav1":
        return ["mbr-overshoot-pct=0", "enable-cdef=%d" % g("enable_cdef"),
                "enable-restoration=%d" % g("enable_restoration")] + (
            ["film-grain=1", "film-grain-denoise=0"] if g("film_grain_params_present") else [])
    return ["sb-size=%d" % (128 if g("use_128x128_superblock") else 64)] + ["%s=%d" % (o, g(k)) for o, k in AOM_TOOLS] + (
        ["film-grain-table=" + v["grain"]] if g("film_grain_params_present") else [])


def av1_fit(v, seq, tries, tmp, run=None):
    """None once v's enc and preset are the first (encoder, preset) of tries whose frames decode under the
    original's sequence header (OBU seq, fields v["av1"]), as a 3-frame encode of a blank picture of its size
    shows; failing that the first whose frames make a sequence of their own in the original's picture format
    (av1_own_why; v["av1_own"] is then its header's OBU and fields); else why each try does neither"""
    run = run or globals()["run"]
    if v["av1"].get("film_grain_params_present"):
        v["grain"] = tmp("av1_nograin.tbl")
        with open(v["grain"], "w") as fh:
            fh.write(AV1_NO_GRAIN)
    whys, own = [], None
    for enc, preset in tries:
        if is_cpu_enc(enc) and not cpu_encode():
            whys.append("%s: %s" % (enc, CPU_OFF))
            continue
        key = (seq, v["w"], v["h"], v["pix_fmt"], enc, preset)
        w, out = _AV1_FIT.get(key), tmp("av1_probe.mkv")
        # the blank picture carries the original's color tags, as its decoded frames do: on GPU frames ffmpeg cannot
        # convert an untagged picture to the -colorspace video_cmd asks for (lab 2414: bt2020nc, EINVAL at 4K p010)
        tags = ":".join("%s=%s" % (n, v[k]) for n, k in (("color_primaries", "primaries"), ("color_trc", "trc"),
                                                          ("colorspace", "space"), ("range", "range"))
                        if v.get(k) not in (None, "unknown"))
        if w is None:
            try:
                run(video_cmd(dict(v, enc=enc, preset=preset, pre_vf=None, post_vf=None, fit=None),
                              ["-f", "lavfi", "-i", "color=s=%dx%d:r=%s" % (v["w"], v["h"], v["fps"])
                               + (",setparams=" + tags if tags else "")],
                              0, 1.0, 2e6, 4e6, 4e6, [], out, frames=3))
                m, pk = read_stream(out)
                m.f.close()
                ours, _meta, nf = av1_orig(m.tracks[m.vtrack]["private"], pk[0][3])
                w = _AV1_FIT[key] = (av1_seq_why(v["av1"], nf, True), av1_seq_edits(v["av1"], nf),
                                     av1_own_why(v["av1"], nf), (ours, nf))
            except (ToolError, OSError) as e:  # the encoder refused the settings, or the GPU is busy: the next try
                w = (["the encode failed: %s" % str(e)[-120:]], {}, [], None)
            except (Unsupported, ValueError, IndexError) as e:  # what av1_ours catches on the same parse
                w = ([str(e) or "nothing encoded"], {}, [], None)
            finally:
                _rm_quiet(out)
        # SVT-AV1 2.3 writes no frame that decodes once its header has separate_uv_delta_q (unequal chroma offsets):
        # its header without it does, with diff_uv_delta put into every frame (113 of the library's 117 AV1 files)
        if not w[0]:
            v.update(enc=enc, preset=preset, av1_ed=w[1], av1_own=None)
            return None
        if w[3] and not w[2]:
            own = own or (enc, preset, w[3])
        whys.append("%s%s: %s%s%s" % (enc, " preset " + preset if preset else "", ", ".join(w[0][:4]),
                                      " and %d more" % (len(w[0]) - 4) if len(w[0]) > 4 else "",
                                      ", nor one of its own: " + ", ".join(w[2]) if w[2] and w[2] != w[0] else ""))
    if own:  # the original's header first, whichever try writes it: its stretch plays wherever the original does
        v.update(enc=own[0], preset=own[1], av1_ed={}, av1_own=own[2])
        return None
    return "; ".join(whys)


def av1_ours(S, data: bytes, key: bool, private: bytes, uv=None) -> bytes:
    """the frame OBUs of a block of our encode, once they are known to decode under the original's sequence
    header (a key frame's own header is compared again: av1_fit's probe was a blank picture); uv, the block's
    av1_uv_plans entry, puts diff_uv_delta into its frame headers. In a sequence of our own (S.v["av1_own"],
    av1_fit) a key frame is known to be in the original's picture format and keeps its header in front, then the
    original's HDR10 metadata (S.keep_ps): at a new sequence header libdav1d drops the metadata it held"""
    of, own = S.v["av1"], S.v.get("av1_own")
    rf = own[1] if own else of  # the header our frames are read under
    try:
        ob = split_obus(data)
        seq, _meta, nf = av1_orig(private, data) if key else (b"", b"", rf)
        w = [None]
        if key and own:  # the probe's tools again: its fields are what the frames after this one are read by
            w = av1_own_why(of, nf) or av1_seq_why(rf, nf) and ["the sequence header changed"] or [av1_key_why(data)]
        elif key:
            w = av1_seq_why(of, nf, uv is not None) or [av1_key_why(data)]
            if not w[0] and uv is not None and av1_seq_edits(of, nf) != S.v["av1_ed"]:
                w = ["the sequence header changed"]
        if any(av1_size_override(p, rf) for t, _o, p in ob if t in (3, 6, 7)):
            w = ["a frame with its own size"]
    except (Unsupported, ValueError, IndexError) as e:
        w = [str(e) or "unreadable"]
    if w[0]:
        raise ToolError("the encoder's AV1 does not %s: %s" % (
            "make a sequence of its own in the original's picture format" if own
            else "decode under the original's sequence header", ", ".join(w[:6])))
    if uv is not None:
        if uv[0] != len(data) or len(uv[1]) != len(ob):
            raise ToolError("ffmpeg's AV1 header trace does not match our block")
        ob = [(t, av1_uv_edit(o, p, u, S.v["av1_ed"]) if t in (3, 6, 7) else o, p) for (t, o, p), u in zip(ob, uv[1])]
    fr = b"".join(o for t, o, _p in ob if t in (3, 4, 6, 7))
    return seq + S.keep_ps + fr if own and key else fr


_AV1_TRACE = re.compile(r"(\d+) +(\S+) +([01]+) = (-?\d+)$")
_OBU_HEAD = ("obu_forbidden_bit", "obu_type", "obu_extension_flag", "obu_has_size_field", "obu_reserved_1bit",
             "temporal_id", "spatial_id", "extension_header_reserved_3bits", "obu_size")


def av1_uv_plans(path) -> list:
    """[(its size, [(type, {field: (bit, value)}, header end bit) per OBU]) per video packet of path], read off
    ffmpeg's AV1 header trace: a field's first occurrence, bits counted from the start of the OBU's payload"""
    err = run(["ffmpeg", "-nostdin", "-v", "trace", "-i", path, "-map", "0:v:0", "-c", "copy", "-bsf:v", "trace_headers",
               "-f", "null", "-"]).stderr.decode("utf-8", "replace")
    out, obu = [], None
    for ln in err.splitlines():
        t = ln.partition("[trace_headers @ ")[2].partition("] ")[2].strip()
        if t.startswith("Packet: "):
            out.append((int(t.split()[1]), []))
            obu = None
        elif t == "OBU header":
            obu = None
            if out:  # not CodecPrivate's
                out[-1][1].append(obu := {"type": None, "f": {}, "base": 0, "last": 0, "end": None})
        elif obu is not None and (m := _AV1_TRACE.match(t)):
            pos, name, nb, val = int(m[1]), m[2], len(m[3]), int(m[4])
            if name in _OBU_HEAD or name.startswith("leb128_byte"):  # newer ffmpeg traces the size's bytes too
                obu["base"], obu["type"] = pos + nb, val if name == "obu_type" else obu["type"]
                continue
            pos -= obu["base"]
            if name in ("zero_bit", "trailing_one_bit") and obu["end"] is None:  # the byte alignment or trailing bits
                obu["end"] = obu["last"]
            obu["f"].setdefault(name, (pos, val))
            obu["last"] = max(obu["last"], pos + nb)
        elif obu is not None and t == "Tile Group" and obu["end"] is None:
            obu["end"] = obu["last"]
    return [(n, [(o["type"], o["f"], o["last"] if o["end"] is None else o["end"]) for o in obs]) for n, obs in out]


def av1_uv_edit(o: bytes, p: bytes, plan, ed=None) -> bytes:
    """frame (header) OBU o, payload p, rewritten by ed (av1_seq_edits; default: diff_uv_delta 0 after the Y DC
    delta, what a header with separate_uv_delta_q reads there and ours did not write; U and V keep the same
    deltas: the same picture). A bit at a time on the traced positions, then the byte alignment or trailing bits"""
    t, f, end = plan
    ed = ed or {"uv": 1}
    if f.get("show_existing_frame", (0, 0))[1] == 1:  # no header fields of its own
        return o
    if "base_q_idx" not in f:
        raise ToolError("ffmpeg's AV1 header trace did not read a frame header of ours")
    b = "".join(format(x, "08b") for x in p)
    k = -(-end // 8)
    if t == 6 and b[end:8 * k].strip("0") or t != 6 and b[end:] != "1".ljust(len(b) - end, "0"):
        raise ToolError("ffmpeg's AV1 header trace does not fit a frame header of ours")

    def at(name, n=1):  # where a field is, once its bits are the ones the trace read
        if name not in f or n and b[f[name][0]:f[name][0] + n] != format(f[name][1], "0%db" % n):
            raise ToolError("ffmpeg's AV1 header trace does not fit a frame header of ours")
        return f[name]
    ops = []  # (bit, bits dropped, bits put in)
    if ed.get("uv") == 1:
        ops.append((at("delta_q_u_dc.delta_coded")[0], 0, "0"))
    if ed.get("uv") == -1:
        ops.append((at("diff_uv_delta")[0], 1, ""))
        if at("diff_uv_delta")[1]:
            raise ToolError("a frame with chroma quantizer offsets of its own")
    if ed.get("sct"):
        ops.append((at("allow_screen_content_tools")[0], 1, ""))
        if at("allow_screen_content_tools")[1]:
            raise ToolError("a frame with screen content tools")
    if ed.get("lr"):
        ops.append((at("tx_mode", 0)[0], 0, "00" * ed["lr"]))  # lr_params end where read_tx_mode starts
    if ed.get("oh"):
        if any(n.startswith("ref_order_hint") for n in f):
            raise ToolError("an error resilient frame of ours")
        ops.append((at("order_hint", ed["oh"][1])[0], ed["oh"][1] - ed["oh"][0], ""))
    # an inter frame that is not error resilient (a switch frame's error_resilient_mode is inferred: not traced)
    if "is_motion_mode_switchable" in f and not f.get("error_resilient_mode", (0, 1))[1]:
        if ed.get("rmv"):
            ops.append((at("is_motion_mode_switchable")[0] + 1, 0, "0"))  # use_ref_frame_mvs comes right after it
        if ed.get("wm"):
            ops.append((at("reduced_tx_set")[0], 0, "0"))  # allow_warped_motion comes right before it
    if ed.get("grain") and (at("show_frame")[1] or f.get("showable_frame", (0, 0))[1]):
        ops.append((end, 0, "0"))  # film_grain_params end the header
    h = b[:end]
    for pos, drop, put in sorted(ops, reverse=True):
        h = h[:pos] + put + h[pos + drop:]
    h += "" if t == 6 else "1"
    h += "0" * (-len(h) % 8)
    q = int(h, 2).to_bytes(len(h) // 8, "big") + (p[k:] if t == 6 else b"")
    return o[:1 + (o[0] >> 2 & 1)] + leb128(len(q)) + q


def av1_pix_fmt(f: dict) -> str:
    """ffmpeg's pix_fmt of the picture a sequence header's fields (av1_seq_fields) describe"""
    pf = "gray" if f["mono_chrome"] else {(1, 1): "yuv420p", (1, 0): "yuv422p", (0, 0): "yuv444p"}[f["subsampling"]]
    return pf + ("%dle" % f["bit_depth"] if f["bit_depth"] > 8 else "")


def av1_gpu_encs(pf: str) -> list:
    """the GPU AV1 encoders that open pix_fmt pf now (Quick Sync only)"""
    return [e for e in ("av1_qsv",) * qsv_on() if gpu_opens(e, pf)]


def av1_blockers(m, vt):
    """why no stretch of this file's AV1 picture could be rebuilt, or None: read off the key frames at its first
    two cue points (a stub keeps them) and what the CPU encoders here write (a GPU may be taken on the day)"""
    keys = []
    try:
        for _t, pos in m.vcues()[:2]:
            d = next(d for _p, _e, _ts, bl in m.clusters(pos, pos + 1) for tr, _t2, _k, d, _du in bl if tr == vt["number"])
            seq, _meta, f = av1_orig(vt["private"], d)
            if av1_key_why(d):
                return "AV1 cue point is " + av1_key_why(d)
            keys.append(d)
    except Unsupported as e:
        return str(e)
    except (StopIteration, ValueError, IndexError, OSError):
        return "AV1 key frame cannot be read"
    pf = av1_pix_fmt(f)
    # the probe is tagged with the header's colour description, as the rebuild's encode is with ffprobe's reading of
    # it: a sequence of our own keeps its header, which must say the same (av1_own_why)
    tags = {k: str(c) for k, c in zip(("primaries", "trc", "space"), f["color"]) if c != 2}
    v = dict(w=vt["w"], h=vt["h"], fps=24, hdr={}, av1=f, pix_fmt=pf, range="pc" if f.get("color_range") else "tv", **tags)
    # with CPU encodes off the GPU's AV1 encoders are the only tries: one that opens this picture format and
    # whose header the probe finds equal (film grain, a tool its hardware lacks) is the one the rebuild takes
    tries = AV1_CPU if cpu_encode() else [(g, None) for g in av1_gpu_encs(pf)]
    with tempfile.TemporaryDirectory() as d:
        why = av1_fit(v, seq, tries, lambda n: os.path.join(d, n))
    # a stretch under a header of our own ends only at a key frame that brings the original's back itself
    if not why and v.get("av1_own") and (end := next(filter(None, map(av1_own_end_why, keys)), None)):
        return "AV1 cue point is " + end
    return why and "no AV1 encoder here writes its sequence header (%s)" % why


# ---------------------------------------------------------------- VP9: superframes and the key frame header

VP9_ENCS = ("vp9_qsv",)
VP9_PROVEN = True  # labs 2788/2809/2812/2814: GPU rebuild, packet times and keys, HDR tags, pts-aligned GPU SSIM pass (sdr, hdr);
# Plex's transcoder here has no VP9 decoder (it fails on the original too), so decoded frame times are checked by ffmpeg's
# a key frame's fields that make the picture a decoder sets up: the stretch's key frames say the same as the original's
VP9_SAME = ("profile", "bit_depth", "ss", "w", "h", "render")
_VP9_FIT: dict = {}  # (w, h, pix_fmt, encoder) -> why its key frame is not the original's picture format, or None


def vp9_frames(data: bytes) -> list:
    """[(offset, frame)] of a Matroska VP9 block: the frames of its superframe (VP9 annex B) or the block as one.
    ValueError when the index does not add up. Hidden frames (alt-ref) share a block with the frame shown after them"""
    n, mag = (data[-1] & 7) + 1, (data[-1] >> 3 & 3) + 1  # IndexError when empty
    cut = len(data) - 2 - mag * n
    if data[-1] & 0xE0 != 0xC0 or cut < 0 or data[cut] != data[-1]:
        return [(0, data)]  # no index: the last byte is picture data that looks like its marker, or not one
    sizes = [int.from_bytes(data[cut + 1 + mag * i:cut + 1 + mag * (i + 1)], "little") for i in range(n)]
    if sum(sizes) != cut:
        raise ValueError("VP9 superframe index does not match its block")
    offs = [sum(sizes[:i]) for i in range(n)]
    return [(o, data[o:o + k]) for o, k in zip(offs, sizes) if k]


def vp9_header(f: bytes) -> dict:
    """the uncompressed header of one VP9 frame (spec 6.2) as far as it says what picture a decoder sets up: profile,
    key, show, intra_only; a key frame also bit_depth, color_space, color_range, ss (x, y), w, h,
    render and cs_bit (the bit where color_space starts). ValueError when it does not read"""
    r = Bits(f)
    try:
        if r.u(2) != 2:
            raise ValueError("not a VP9 frame")
        lo = r.u(1)
        h = {"profile": r.u(1) << 1 | lo, "key": False, "show": True, "intra_only": False}
        if h["profile"] == 3:
            r.u(1)
        if r.u(1):  # show_existing_frame
            return h
        h["key"], h["show"] = not r.u(1), bool(r.u(1))
        r.u(1)  # error_resilient_mode
        if not h["key"]:
            h["intra_only"] = not h["show"] and bool(r.u(1))
            return h
        if r.u(24) != 0x498342:
            raise ValueError("VP9 key frame without its sync code")
        h["bit_depth"] = (12 if r.u(1) else 10) if h["profile"] >= 2 else 8
        h["cs_bit"], h["color_space"] = r.i, r.u(3)
        h["color_range"], h["ss"] = (1, (0, 0)) if h["color_space"] == 7 else (r.u(1), (1, 1))
        if h["profile"] & 1:
            if h["color_space"] != 7:
                h["ss"] = (r.u(1), r.u(1))
            r.u(1)
        h["w"], h["h"] = r.u(16) + 1, r.u(16) + 1
        h["render"] = (r.u(16) + 1, r.u(16) + 1) if r.u(1) else (h["w"], h["h"])
    except IndexError:
        raise ValueError("VP9 frame is cut short") from None
    return h


def vp9_key_why(data: bytes):
    """None when the block starts with a key frame that shows itself (it refreshes every reference slot and resets
    the probability contexts: a decoder may start there, whatever came before), else what it starts with"""
    try:
        h = vp9_header(vp9_frames(data)[0][1])
    except (ValueError, IndexError):
        return "unreadable"
    return None if h["key"] and h["show"] else "a hidden key frame" if h["key"] else "not a key frame"


def vp9_pix_fmt(f: dict) -> str:
    return "yuv420p" if f["bit_depth"] == 8 else "yuv420p%dle" % f["bit_depth"]


def _put_bits(b: bytearray, at: int, n: int, v: int):
    for i in range(n):
        s = 7 - ((at + i) & 7)
        b[(at + i) >> 3] = b[(at + i) >> 3] & ~(1 << s) | (v >> (n - 1 - i) & 1) << s


def vp9_check(of: dict, data: bytes, key=None):
    """(block, why) of a block of our encode: why lists what keeps it from playing as the original's picture (a key
    frame in another format, a block that does not show one picture, an intra-only frame); block is data with each
    key frame's colour space and range set to of's. The two fields cost no bit more or less, and nothing in the
    decoding reads them but RGB, so a stretch says the same as the original at its key frames"""
    out, shown, why = bytearray(data), 0, []
    try:
        fr = vp9_frames(data)
        for i, (o, f) in enumerate(fr):
            h = vp9_header(f)
            shown += h["show"]
            if h["intra_only"]:
                why.append("an intra-only frame")
            if i == 0 and key is not None and h["key"] != key:
                why.append("a key frame flag that does not match the frame")
            if h["key"]:
                why += [k for k in VP9_SAME if h[k] != of[k]] + ["RGB"] * (7 in (h["color_space"], of["color_space"]))
                if not why:
                    _put_bits(out, 8 * o + h["cs_bit"], 3, of["color_space"])
                    _put_bits(out, 8 * o + h["cs_bit"] + 3, 1, of["color_range"])
    except (ValueError, IndexError) as e:
        why.append(str(e) or "unreadable")
    if shown != 1:
        why.append("%d pictures shown by one block" % shown)
    return bytes(out), why


def vp9_gpu_encs(pf: str) -> list:
    return [e for e in VP9_ENCS if qsv_on() and gpu_opens(e, pf)]


def vp9_fit(v, tmp, run=None):
    """None once v["enc"] writes a key frame in the picture format of v["vp9"] (vp9_header fields of the original's), as a
    3-frame encode of a blank picture of v's size shows; else why not (an odd size the encoder rejects, a format it
    does not write)"""
    run = run or globals()["run"]
    key = (v["w"], v["h"], v["pix_fmt"], v["enc"], tuple(v["vp9"][k] for k in VP9_SAME) + (7 == v["vp9"]["color_space"],))
    if key not in _VP9_FIT:
        out = tmp("vp9_probe.mkv")
        tags = ":".join("%s=%s" % (n, v[k]) for n, k in (("color_primaries", "primaries"), ("color_trc", "trc"),
                                                          ("colorspace", "space"), ("range", "range"))
                        if v.get(k) not in (None, "unknown"))
        try:
            run(video_cmd(dict(v, pre_vf=None, post_vf=None, fit=None),
                          ["-f", "lavfi", "-i", "color=s=%dx%d:r=%s" % (v["w"], v["h"], v["fps"])
                           + (",setparams=" + tags if tags else "")], 0, 1.0, 2e6, 4e6, 4e6, [], out, frames=3))
            m, pk = read_stream(out)
            m.f.close()
            _bl, w = vp9_check(v["vp9"], pk[0][3], True)
            _VP9_FIT[key] = ", ".join(w) or None
        except (ToolError, OSError) as e:  # the encoder refused the picture, or the GPU is busy
            return "the encode failed: %s" % str(e)[-120:]
        except IndexError:
            return "nothing encoded"
        finally:
            _rm_quiet(out)
    return _VP9_FIT[key]


def vp9_blockers(m, vt):
    """why no stretch of this file's VP9 picture could be rebuilt, or None: read off the key frames at its first
    two cue points (a stub keeps them), then what the GPU's VP9 encoder writes for a blank picture of its size"""
    if not VP9_PROVEN:
        return "VP9 rebuild is not proved on this GPU yet (lab pending)"
    fs = []
    try:
        for _t, pos in m.vcues()[:2]:
            d = next(d for _p, _e, _ts, bl in m.clusters(pos, pos + 1) for tr, _t2, _k, d, _du in bl if tr == vt["number"])
            if why := vp9_key_why(d):
                return "VP9 cue point is " + why
            fs.append(vp9_header(vp9_frames(d)[0][1]))
    except (StopIteration, ValueError, IndexError, OSError):
        return "VP9 key frame cannot be read"
    f = fs[0]
    if any(vp9_same_why(f, g) for g in fs[1:]):
        return "VP9 changes its picture format between key frames"
    if why := vp9_blocker_why(f, vt):
        return why
    pf = vp9_pix_fmt(f)
    if not (encs := vp9_gpu_encs(pf)):
        return "no GPU encoder opens vp9 %s (%s)" % (pf, CPU_OFF if not cpu_encode() else "a VP9 rebuild has no CPU encoder")
    v = dict(w=vt["w"], h=vt["h"], fps=24, hdr={}, vp9=f, pix_fmt=pf, enc=encs[0], range="pc" if f["color_range"] else "tv")
    with tempfile.TemporaryDirectory() as d:
        why = vp9_fit(v, lambda n: os.path.join(d, n))
    return why and "no VP9 encoder here writes this picture (%s)" % why


def vp9_blocker_why(f: dict, vt):
    """why a key frame's picture (vp9_header fields) cannot be rebuilt, or None"""
    if f["profile"] not in (0, 2) or f["bit_depth"] == 12 or f["ss"] != (1, 1) or f["color_space"] == 7:
        return "VP9 profile %d, %d-bit, chroma %d%d%s: Quick Sync writes profile 0 and 2 4:2:0 only" % (
            f["profile"], f["bit_depth"], *f["ss"], ", RGB" * (f["color_space"] == 7))
    if (f["w"], f["h"]) != (vt["w"], vt["h"]):
        return "VP9 key frame size %dx%d is not the track's %dx%d" % (f["w"], f["h"], vt["w"], vt["h"])
    return None


def vp9_same_why(a: dict, b: dict) -> list:
    return [k for k in VP9_SAME + ("color_space", "color_range") if a[k] != b[k]]


# ---------------------------------------------------------------- ffmpeg helpers

# libva prints its driver-load banner to stderr whatever -v says; ffmpeg's own header lines come with a lower -v
BANNER = re.compile(r"\s*(libva info:|ffmpeg version |built with |configuration:|lib(?:av\w+|sw\w+|postproc) +\d)")


def err_lines(b) -> list:
    """a tool's stderr as non-blank lines without the banner that hides the error behind it; all of them when nothing else is left"""
    lines = [x for x in (b.decode("utf-8", "replace") if isinstance(b, bytes) else b).splitlines() if x.strip()]
    return [x for x in lines if not BANNER.match(x)] or lines


def err_text(b, n=400):
    """a tool's stderr for an error: its first words (often the cause: ffmpeg's encoder says why first) and its last"""
    t = "\n".join(err_lines(b)).strip()
    return t if len(t) <= 2 * n + 5 else t[:n] + " ... " + t[-n:]


QSV_BUF_RETRY = (4, 16)  # lab 3003: a 1920x800 10-bit piece at 0.7 Mbps failed at w*h bits, passed at 4x and 16x
QSV_MIN_BPS = 4000  # q17 replay: maxrate 1900 b/s failed (-17), 2000 built; twice that for margin


RUN_S = 900  # a probe or short decode with no limit of its own still running after this is hung, not slow (they take
# seconds; a GPU tool that hangs would hold the rebuild, and its viewer, for good): a failed step like any other


def run(cmd, check=True, timeout=None):
    timeout = RUN_S if timeout is None else timeout
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
        # hevc_qsv hands back an empty frame ("Invalid FrameType:0") when a picture outgrows its output buffer, which
        # ffmpeg sizes from -bufsize: again with bigger ones (the room checks after the encode still hold the bytes)
        for k in QSV_BUF_RETRY if r.returncode and b"Invalid FrameType" in r.stderr and "-bufsize" in cmd else ():
            c = list(cmd)
            i = c.index("-bufsize") + 1
            c[i] = str(int(float(cmd[i]) * k))
            r = subprocess.run(c, capture_output=True, timeout=timeout)
            if not r.returncode:
                break
    except subprocess.TimeoutExpired:
        raise ToolError("%s still running after %d s" % (cmd[0], timeout)) from None
    if check and r.returncode:
        raise ToolError("%s failed: %s" % (cmd[0], err_text(r.stderr)))
    return r


AUDIO_MEM_B = 2 << 30  # address-space cap of one CPU audio ffmpeg; sized from the lab's peak with headroom
AUDIO_TIMEOUT_S = (300, 30)  # seconds + per media second: niced at 19 on a busy box an encode is slow, not hung
try:
    AUDIO_SLOTS = max(1, int(os.environ.get("TIERING_AUDIO_SLOTS", "4")))
except ValueError:
    AUDIO_SLOTS = 4
# at most AUDIO_SLOTS CPU audio ffmpegs per process, each at nice 19 on one core: two rebuilds' pieces share the slots
_audio_sem = threading.BoundedSemaphore(AUDIO_SLOTS)
_audio_tl = threading.local()  # depth: slots this thread holds (re-entry takes no second); wait: seconds it spent waiting for one


@contextlib.contextmanager
def audio_slot():
    """one audio slot, held for the whole block; nested on one thread it is the same slot (so a caller that holds a slot
    around several audio ffmpegs cannot starve itself at a low AUDIO_SLOTS)"""
    d = getattr(_audio_tl, "depth", 0)
    if d:
        _audio_tl.depth = d + 1
        try:
            yield
        finally:
            _audio_tl.depth -= 1
        return
    t = time.monotonic()
    sem = _audio_sem
    sem.acquire()
    _audio_tl.wait = getattr(_audio_tl, "wait", 0.0) + time.monotonic() - t
    _audio_tl.depth = 1
    try:
        yield
    finally:
        _audio_tl.depth = 0
        sem.release()


def audio_wait_s():
    """seconds this thread has spent waiting for an audio slot so far"""
    return getattr(_audio_tl, "wait", 0.0)


LIVE_AUDIO_NICE = 10  # while a live rebuild plans (a viewer waits): 42 of its first plan's 49 s were a sound encode at nice 19 on a busy box (5695g-88f1); work at nice 0 loses under 10 % of a core to it
_live_plans, _live_lock = [0], threading.Lock()


@contextlib.contextmanager
def live_audio(on=True):
    """a live rebuild's sound made for a piece (a plan, or a block) runs at LIVE_AUDIO_NICE while this holds"""
    if on:
        with _live_lock:
            _live_plans[0] += 1
    try:
        yield
    finally:
        if on:
            with _live_lock:
                _live_plans[0] -= 1


def audio_nice():
    return LIVE_AUDIO_NICE if _live_plans[0] > 0 else 19


def _audio_limits(pin=True):
    os.nice(audio_nice())
    if pin and hasattr(os, "sched_setaffinity"):  # -threads 1 still leaves ffmpeg's demux, filter and encode threads (lab: 1.5 to 2 cores): one core
        os.sched_setaffinity(0, {max(os.sched_getaffinity(0))})
    resource.setrlimit(resource.RLIMIT_AS, (AUDIO_MEM_B, AUDIO_MEM_B))


def audio_cmd(cmd, ioclass=("-c", "3")):
    """cmd (ffmpeg ... -i X ... out) limited to one thread for decode, filters and encode, at idle IO priority"""
    c = list(cmd)
    i = c.index("-i")
    c[i:i] = ["-threads", "1", "-filter_threads", "1"]  # before -i: the decoder's threads
    m = c.index("-map")
    c[m:m] = ["-threads", "1"]  # among the output's options: the encoder's
    return (["ionice", *ioclass] if shutil.which("ionice") else []) + c


def _bounded(cmd, name, timeout, check, read=False):
    # a read (a short decode measured while planning) takes no slot and no core pin: nice 19 with one thread only takes
    # otherwise idle CPU, so planning does not wait behind other stitches' encodes and nothing else is paused or starved
    with contextlib.nullcontext() if read else audio_slot():
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=timeout,
                               preexec_fn=functools.partial(_audio_limits, not read))
        except subprocess.TimeoutExpired:
            raise ToolError("%s still running after %d s" % (name, timeout)) from None
    if check and r.returncode:
        raise ToolError("%s failed: %s" % (name, err_text(r.stderr)))
    return r


def audio_run(cmd, timeout=None, check=True):
    """run an audio-only ffmpeg (-vn, an explicit -map) on the CPU: lowest priority, one thread, memory capped,
    at most AUDIO_SLOTS at once. Video never goes through here (it encodes on the GPU)"""
    assert "-map" in cmd and "-vn" in cmd, "audio_run is for audio-only commands"
    return _bounded(audio_cmd(cmd), cmd[0], timeout, check)


def audio_read(cmd, timeout=None, check=True):
    """audio_run for a short audio-only decode whose PCM is only measured: no slot, no core pin, best-effort lowest IO"""
    assert "-map" in cmd and "-vn" in cmd, "audio_read is for audio-only commands"
    return _bounded(audio_cmd(cmd, ("-c", "2", "-n", "7")), cmd[0], timeout, check, read=True)


def fdk_cmd(profile, bps, wav, out, vbr=False):
    """fdkaac's command: ADTS out, the profile's own dual-rate SBR, one bitrate (or VBR level 3). fdkaac has one thread;
    the limits (nice 19, one core, memory cap) come from _bounded"""
    return (["ionice", "-c", "3"] if shutil.which("ionice") else []) + [
        "fdkaac", "-S", "-p", str(profile), "-s", "2"] + (["-m", "3"] if vbr else ["-b", str(bps)]) + ["-f", "2", "-o", out, wav]


def ffprobe_json(path, *args):
    return json.loads(run(["ffprobe", "-v", "error", *args, "-of", "json", path]).stdout or b"{}")


MASTER_KEYS = ("green_x", "green_y", "blue_x", "blue_y", "red_x", "red_y", "white_point_x", "white_point_y",
               "max_luminance", "min_luminance")


def hdr_meta(path) -> dict:
    """mastering display / content light level of the first picture and whether Dolby Vision or HDR10+
    side data is present"""
    d = ffprobe_json(path, "-select_streams", "v:0", "-show_frames", "-read_intervals", "%+#1",
                     "-show_entries", "frame=side_data_list")
    out = {"master": None, "cll": None, "dv": False, "hdr10plus": False}
    for fr in d.get("frames", [])[:1]:
        for sd in fr.get("side_data_list", []):
            ty = sd.get("side_data_type", "")

            def fr_(k):
                a, _, b = str(sd[k]).partition("/")
                return float(a) / float(b or 1) if float(b or 1) else None  # "0/0": ffprobe's unset value
            if ty.startswith("Mastering display"):
                if None in map(fr_, MASTER_KEYS):
                    continue  # a value unset: no mastering display to carry, not a division by its zero
                p = lambda k: round(fr_(k) * 50000)  # noqa: E731
                lum = lambda k: round(fr_(k) * 10000)  # noqa: E731
                out["master"] = "G(%d,%d)B(%d,%d)R(%d,%d)WP(%d,%d)L(%d,%d)" % (
                    p("green_x"), p("green_y"), p("blue_x"), p("blue_y"), p("red_x"), p("red_y"),
                    p("white_point_x"), p("white_point_y"), lum("max_luminance"), lum("min_luminance"))
            elif ty.startswith("Content light"):
                out["cll"] = "%d,%d" % (sd["max_content"], sd["max_average"])
            elif "DOVI" in ty or "Dolby Vision" in ty:
                out["dv"] = True
            elif "HDR Dynamic" in ty or "HDR10+" in ty:
                out["hdr10plus"] = True
    return out


# ---------------------------------------------------------------- alignment

ENVELOPE_LEAD_S = 0.25


def envelope(path, start, dur, track=0, rate=1000):
    """absolute sample values of audio track `track` mono at `rate` Hz; zero padded before time 0"""
    return [abs(x) for x in pcm(path, start, dur, track, rate)]


def pcm(path, start, dur, track=0, rate=1000):
    """sample values of audio track `track` mono at `rate` Hz; zero padded before time 0"""
    pad = 0
    if start < 0:
        pad, dur, start = int(-start * rate), dur + start, 0.0
    # An input -ss on AVI sound lands on the nearest chunk of the stream (up to 16 ms off, the chunk time base), so
    # seek a little early and cut exactly on the real timestamps. At 0 there is nothing to cut.
    lead = min(start, ENVELOPE_LEAD_S)
    seek = (["-copyts", "-start_at_zero"] if lead else []) + ["-ss", "%.3f" % (start - lead), "-t", "%.3f" % (dur + lead)]
    cut = ["-af", "atrim=start=%.6f,asetpts=PTS-STARTPTS" % start] if lead else []
    r = audio_read(["ffmpeg", "-nostdin", "-v", "error"] + seek + ["-i", path,
                   "-map", "0:a:%d" % track, "-vn", "-sn"] + cut + ["-ac", "1", "-ar", str(rate), "-f", "s16le", "-"],
                   timeout=AUDIO_TIMEOUT_S[0] + AUDIO_TIMEOUT_S[1] * dur)
    a = array("h")
    a.frombytes(r.stdout[:len(r.stdout) // 2 * 2])
    if sys.byteorder == "big":
        a.byteswap()
    return [0] * pad + list(a)


GREY_W, GREY_H = 32, 18
GPU_SHRINK_W = 2560  # frames wider than this (4K) are shrunk on the GPU in grey_frames: below it the GPU's set-up costs more than it saves


def grey_frames(path, start, dur, vf="", vi=0, keys=False, size=None, big=False):
    """[(pts_s, 32x18 grey bytes)] of the first video track for frames in [start, start+dur), after the filters `vf`
    (a crop of its bars, say). Times count from the file's start time, as a plain -ss and the decodes do.
    keys: only the keyframes are decoded (a wide range for a few pictures: no hardware decode, nothing to speed up)
    size: (w, h) of the grey pictures instead of 32x18
    big: the frames are wider than GPU_SHRINK_W: with GPU decode and no crop in `vf` (it cannot run on GPU frames) they are
    shrunk to an eighth on the GPU before the download, so the CPU sees 1/64 of the pixels"""
    gw, gh = size or (GREY_W, GREY_H)
    gpu = big and not (keys or size or "crop" in vf) and bool(hw_dec())
    # -max_error_rate 1: a window that ends at a stretch the stub reads as zeros is still read (see active_area)
    # a non-zero exit is accepted when whole frames in the window were read (the decoder fails past it, see active_area)
    r = run(["ffmpeg", "-nostdin", "-v", "info", "-nostats", "-max_error_rate", "1", "-copyts", "-start_at_zero"] +
            (["-skip_frame", "nokey"] if keys else hw_dec()) + (["-hwaccel_output_format", "vaapi"] if gpu else []) +
            ["-ss", "%.3f" % max(0.0, start), "-t", "%.3f" % dur, *coded_in(path), "-map", "0:v:%d" % vi, "-an", "-sn", "-dn", "-fps_mode", "passthrough",
             "-vf", (GPU_DOWN % "w=trunc(iw/16)*2:h=trunc(ih/16)*2:" + "," if gpu else "") + (vf + "," if vf else "") +
             "scale=%d:%d:flags=area,format=gray,showinfo" % (gw, gh),
             "-f", "rawvideo", "-"], check=False)
    pts = [float(m) for m in re.findall(rb"pts_time:\s*(-?[0-9.]+)", r.stderr)]
    n = gw * gh
    out = []
    for i, t in enumerate(pts):
        b = r.stdout[i * n:(i + 1) * n]
        if len(b) == n and start <= t < start + dur:
            out.append((t, b))
    if gpu and not out:  # a stream the GPU does not decode cannot feed the GPU chain: read as before
        return grey_frames(path, start, dur, vf, vi, keys, size)
    if r.returncode:
        if not out:
            raise ToolError("ffmpeg failed: " + err_text(r.stderr))
        log.info("grey_frames: ffmpeg exited %d after %d frames: %s", r.returncode, len(out), err_text(r.stderr).replace("Input/output error", "read error"))
    return out


def track_shift(po, oi, pr, ri, cA, off, wlen=20.0, search=0.5, pre=2.0):
    """(seconds to add to `off`, normalised correlation) for replacement audio stream ri against original audio
    stream oi just before the gap. `off` is measured on the first audio streams; another pair can sit apart in
    either file (12-13: two live rebuilds' sound came out 200 and 220 ms late from a donor stream other than its first)."""
    ws = max(0.0, cA - pre - wlen)
    o = envelope(po, ws, cA - pre - ws, oi)
    r = envelope(pr, ws + off - search, cA - pre - ws + 2 * search, ri)
    lag, conf = best_lag(o, r, int(search * 1000))
    return lag / 1000, conf


LEVEL_WIN_S, LEVEL_MIN_WIN_S, LEVEL_FLOOR_DB, LEVEL_DEAD_DB, LEVEL_CLAMP_DB = 8.0, 2.0, -60.0, 1.0, 12.0


def donor_filter(och, dch, gain_db):
    """the -af a donor encode runs first, or None. A stereo donor under a 5.1/7.1 original is upmixed with its centre filled
    (-ac alone puts L/R in FL/FR only: a mono or stereo downmix then plays 7.66 dB under the original's); gain_db is the level
    match, a boost held under a limiter (level=0: the limiter's own auto level would lift the whole stretch; latency=1: no
    delay, the rebuild is sample aligned)"""
    f = []
    if dch == 2 and och in (6, 8):
        f.append("pan=%s|FL=c0|FR=c1|FC=0.5*c0+0.5*c1" % ("5.1" if och == 6 else "7.1"))
    if gain_db:
        f.append("volume=%.2fdB" % gain_db)
        if gain_db > 0:
            # asetpts: the latency compensation keeps the samples but bunches their times (lab 2982: a packet too many)
            f.append("alimiter=limit=0.97:level=0:latency=1,asetpts=N/SR/TB")
    return ",".join(f) or None


def _power(cmd):
    """(mean square at full scale 1, samples) of the s16 mono audio an audio_read command writes"""
    a = array("h")
    b = audio_read(cmd, timeout=AUDIO_TIMEOUT_S[0] + AUDIO_TIMEOUT_S[1] * LEVEL_WIN_S).stdout
    a.frombytes(b[:len(b) // 2 * 2])
    if sys.byteorder == "big":
        a.byteswap()
    return sum(x * x for x in a) / 32768.0 ** 2, len(a)


def donor_gain_db(src, oi, repl, ri, cA, cB, off, af=None, dur=None, notes=None, pre=0.5, post=0.5, af_o=None):
    """dB to add to donor audio stream ri (after the filter `af`) so that it plays as loud as original stream oi: the powers of
    both, mono at 8 kHz, in the windows just before cA and after cB (donor time = original time + off). 0.0 when a track is
    silent, nothing could be measured, the difference is under 1 dB, or a decode failed (said in `notes`); within +-12 dB.
    af_o is the filter for the original's read"""
    po = pd = n_o = n_d = 0.0
    try:
        reads = []
        end = min(cA - pre, clear_end(cA, LEVEL_MIN_WIN_S))
        for lo, hi in ((end - LEVEL_WIN_S, end), (cB + post, cB + post + LEVEL_WIN_S)):
            lo = max(0.0, lo)
            hi = min(hi, dur) if dur else hi
            if hi - lo < LEVEL_MIN_WIN_S or lo + off < 0:
                continue

            def cmd(path, i, t0, f=None):
                return ["ffmpeg", "-nostdin", "-v", "error", "-ss", "%.3f" % t0, "-t", "%.3f" % (hi - lo), "-i", path,
                        "-map", "0:a:%d" % i, "-vn", "-sn"] + (["-af", f] if f else []) + [
                        "-ac", "1", "-ar", "8000", "-f", "s16le", "-"]
            reads += [functools.partial(_power, cmd(src, oi, lo, af_o)), functools.partial(_power, cmd(repl, ri, lo + off, af))]
        got = side_by_side(*reads) if reads else []  # up to four reads, the sums in the order of a serial run
        for (p1, k1), (p2, k2) in zip(got[::2], got[1::2]):
            po, n_o, pd, n_d = po + p1 * k1, n_o + k1, pd + p2 * k2, n_d + k2
    except ToolError as e:
        if notes is not None:
            notes.append("level not matched: %s" % str(e)[:200])
        return 0.0
    if not n_o or not n_d:
        return 0.0
    po, pd = po / n_o, pd / n_d
    if min(po, pd) <= 0 or 10 * math.log10(min(po, pd)) < LEVEL_FLOOR_DB:
        return 0.0
    g = 10 * math.log10(po / pd)
    return 0.0 if abs(g) < LEVEL_DEAD_DB else max(-LEVEL_CLAMP_DB, min(LEVEL_CLAMP_DB, g))


_AC_LAYOUT = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}  # the layouts ffmpeg's -ac 1/2/6/8 write


def donor_level(src, oi, repl, ri, och, dch, cA, cB, off, dur=None, notes=None, pre=0.5, post=0.5, int_enc=False, oc=0):
    """(the -af for donor stream ri's encodes or None, what was measured for the report): the upmix, then the gain measured on
    it; took_s: the measuring reads sit before the first rebuilt piece of a live rebuild. int_enc: the encoder takes integer
    samples (DTS, FLAC, MP2, PCM). oc: the original's channels, when more than the encode writes (och)"""
    t0 = time.monotonic()
    pan = donor_filter(och, dch, 0)
    # the original's 7.1 is measured through the 8-channel mono mix, whose integer scaling differs from the 6-channel one the
    # encode's sound gets: fold it to the encode's layout first, in float, so that both sides are measured alike
    fold = "aformat=sample_fmts=fltp:channel_layouts=%s" % _AC_LAYOUT[och] if oc > och and och in _AC_LAYOUT else None
    # an encode with fewer channels than the donor (7.1 -> a DTS/E-AC-3 core's 5.1, 5.1 -> stereo) downmixes it quieter (lab
    # 2979 dtsx: -2.3 dB): measure it through the layout the encode's -ac gives
    # the sample format matters: swresample scales an integer downmix to stay under full scale and leaves a float one alone, so
    # a float encoder (AC-3, E-AC-3, AAC, Opus) hears a 7.1 -> 5.1 donor 4.7 dB louder than an integer read of it (lab c3)
    # the integer format is named: left open, a float donor (AC-3, E-AC-3, AAC) was downmixed in float here and scaled down in
    # the encode, 7.7 dB quieter (lab open: 5.1 -> stereo PCM, A-law, ADPCM)
    down = "aformat=sample_fmts=%s:channel_layouts=%s" % ("s32" if int_enc else "fltp", _AC_LAYOUT[och]) \
        if dch > och and och in _AC_LAYOUT else None
    g = donor_gain_db(src, oi, repl, ri, cA, cB, off, pan or down, dur, notes, pre, post, fold)
    # the encode runs that downmix first, so it is what was measured whatever its own graph does (the framed MP2 graph downmixes
    # in float; the MP3, Opus and HE-AAC encodes keep the integers of a FLAC or PCM donor) and the limiter sees the
    # downmixed sound: the scaled sum cannot clip
    af = ",".join(x for x in (down, donor_filter(och, dch, g)) if x) or None
    return af, {"gain_db": round(g, 2), "upmix": "%d->%d centre fill" % (dch, och) if pan else None,
                "took_s": round(time.monotonic() - t0, 2)}


def video_align(po, pr, t_end, off, wlen=3.0, search=0.3, big=False):
    """video offset just before original time t_end, refined from the audio offset `off`; big: 4K frames (see grey_frames)"""
    o, r = side_by_side(lambda: grey_frames(po, t_end - wlen, wlen, big=big),
                        lambda: grey_frames(pr, t_end - wlen + off - search - 0.1, wlen + 2 * search + 0.2, big=big))
    return frame_shift(o, r, off, search)


def pool(x, k):
    return [sum(x[i:i + k]) / k for i in range(0, len(x) - k + 1, k)]


def best_lag(a, b, maxlag):
    """a is compared with b[k:k+n] for k in 0..2*maxlag; returns (k - maxlag, normalised correlation)"""
    n = len(a)
    if not n:  # the original's window decoded to nothing (a stretch the stub cannot serve): a read that may pass, not a bug
        raise NoOrigAudio("no audio to match: the original's window decoded to nothing")
    ma = sum(a) / n
    a0 = [x - ma for x in a]
    na = math.sqrt(sum(x * x for x in a0))
    b = list(b) + [0.0] * max(0, n + 2 * maxlag - len(b))
    cs, cq = [0.0], [0.0]
    for x in b[:n + 2 * maxlag]:
        cs.append(cs[-1] + x)
        cq.append(cq[-1] + x * x)
    best = (-1.0, 0)
    if na == 0:
        return 0, 0.0
    for k in range(2 * maxlag + 1):
        s, q = cs[k + n] - cs[k], cq[k + n] - cq[k]
        var = q - s * s / n
        if var <= 1e-9:
            continue
        sc = sum(map(mul, a0, b[k:k + n])) / (na * math.sqrt(var))
        if sc > best[0]:
            best = (sc, k - maxlag)
    return best[1], best[0]


FINE_RATE, FINE_WIN_S, FINE_SPAN_S, FINE_MIN_CORR = 24000, 1.0, 0.003, 0.5


def fine_offset(po, pr, o1, ws, off):
    """`off` (exact to about 1 ms from the 1 kHz envelopes) refined at FINE_RATE over +-FINE_SPAN_S on the loudest
    FINE_WIN_S of the original's window; `off` itself when that match is not clear or an unrelated read fails"""
    w = int(FINE_WIN_S * 1000)
    if len(o1) < w:
        return off
    cs = [0] + list(accumulate(o1))
    i = max(range(len(o1) - w + 1), key=lambda k: cs[k + w] - cs[k])
    t0 = ws + i / 1000
    try:
        with ThreadPoolExecutor(1) as ex:
            f = ex.submit(pcm, po, t0, FINE_WIN_S, 0, FINE_RATE)
            r = pcm(pr, t0 + off - FINE_SPAN_S, FINE_WIN_S + 2 * FINE_SPAN_S, 0, FINE_RATE)
            o = f.result()
        lag, corr = best_lag(o, r, int(FINE_SPAN_S * FINE_RATE))
    except (ToolError, subprocess.SubprocessError, OSError, RuntimeError):
        return off
    # a lag at the edge of the span is a different peak, not a finer one
    if corr < FINE_MIN_CORR or abs(lag) >= int(FINE_SPAN_S * FINE_RATE) - 1:
        return off
    return off + lag / FINE_RATE


def align(po, pr, ws, wlen, search=15.0, off0=0.0, reads=None, fine=False):
    """offset (replacement time - original time, seconds) and confidence from the first audio tracks
    around original time ws..ws+wlen: coarse at 100 Hz over +-search, refined at 1 kHz over +-100 ms, and with `fine` at 24 kHz over +-3 ms on its loudest second.
    The two reads run side by side (separate ffmpegs); `reads` collects each one's (file, start, length, seconds)"""
    def read(who, path, start, dur):
        t = time.monotonic()
        e = envelope(path, start, dur)
        if reads is not None:
            reads.append((who, round(start, 1), round(dur, 1), round(time.monotonic() - t, 1)))
        return e
    with ThreadPoolExecutor(1) as ex:
        f = ex.submit(read, "orig", po, ws, wlen)
        try:
            r1 = read("donor", pr, ws + off0 - search, wlen + 2 * search)
        finally:
            o1 = f.result()  # waits for it, then raises its error if it had one
    lag, _ = best_lag(pool(o1, 10), pool(r1, 10), int(search * 100))
    off1 = off0 + lag / 100
    i0 = int((off1 - 0.1 - off0 + search) * 1000)
    seg = [0] * max(0, -i0) + r1[max(0, i0):max(0, i0) + len(o1) + 200]
    lag2, conf = best_lag(o1, seg, 100)
    off = off1 + lag2 / 1000
    return (fine_offset(po, pr, o1, ws, off) if fine and conf >= MIN_CONF else off), conf


# An original with no sound (or too little) near the gap: other places of it that have sound, else its picture.
SOUND_WIN_S, SOUND_PROBE_S, SOUND_STEP_S = 10.0, 1.5, 60.0  # a window of original sound, a probe's length, the probes' spacing
SOUND_PROBES = (24, 8)    # most probes before the gap (24 min back at that spacing, and the file's start) and after it
SOUND_ALIGNS = 4          # most places whose sound is matched against the replacement
PIC_WIN_S = 4.0           # original picture decoded per place (all frames, 32x18 grey)
PIC_FINE_S = 2.0          # the fine alignment's window (video_align's is 3 s)
PIC_SEARCH_S = 30.0       # replacement keyframes read this far either side of the original's place: other logos, another start
PIC_MATCH_MAX = 0.35      # a keyframe matches when its normalised picture differs by this little (same scale as DONOR_FRAME_MAX)
PIC_MARGIN = 0.5          # the fine alignment's best offset beats its runner-up by this share, relative (frame_shift's margin)


def sound_times(path, lo, dur):
    """packet times of the original's first audio track in [lo, lo+dur) from the container's index: a seek and a short
    read of the file, no decode"""
    # no -select_streams: it hides the picture track, the only one in the index, and ffprobe then reads from the file's start
    d = ffprobe_json(path, "-show_entries", "stream=index,codec_type:packet=stream_index,pts_time",
                     "-read_intervals", "%.3f%%+%.3f" % (max(0.0, lo), dur))
    au = next((x["index"] for x in d.get("streams", []) if x.get("codec_type") == "audio"), None)
    ts = [float(x["pts_time"]) for x in d.get("packets", []) if x["stream_index"] == au and "pts_time" in x]
    return [t for t in ts if lo - 0.01 <= t < lo + dur]  # a seek lands a packet or more early


def sound_windows(path, back_from, fwd_from):
    """(start, SOUND_WIN_S) of places of `path` that have sound: probes before `back_from`, nearest first, down to the
    start of the file, then after `fwd_from`. A place has sound when its first and last SOUND_PROBE_S do."""
    back = [back_from - SOUND_WIN_S - SOUND_STEP_S * k for k in range(SOUND_PROBES[0])]
    for t in [t for t in back if t > 0] + [0.0]:
        yield from _sound_at(path, t)
    for k in range(SOUND_PROBES[1]):
        yield from _sound_at(path, fwd_from + SOUND_STEP_S * k)


def _sound_at(path, t):
    ts = sound_times(path, t, SOUND_PROBE_S)
    if ts and sound_times(path, ts[0] + SOUND_WIN_S - SOUND_PROBE_S, SOUND_PROBE_S):
        yield ts[0], SOUND_WIN_S


def _pic_norm(b):
    m = sum(b) / len(b)
    dev = sum(abs(x - m) for x in b) / len(b)
    return dev, [(x - m) / max(dev, 1e-6) for x in b]


def pic_coarse(o_frames, k_frames):
    """(offset, score, runner-up's score) of replacement keyframes [(pts_s, bytes)] against all the original's frames in
    a window: each keyframe takes the original frame it resembles most (the framing proof's score: 0 the same picture,
    about 1.4 unrelated); the best keyframe gives the offset, the runner-up is the best one that says another offset
    (over half a second off). None when under 5 of the original's frames or no keyframe is more than flat."""
    on = [(t, n) for t, (dev, n) in ((t, _pic_norm(b)) for t, b in o_frames) if dev >= DONOR_FLAT]
    if len(on) < 5:
        return None
    c = []
    for kt, kb in k_frames:
        dev, kn = _pic_norm(kb)
        if dev >= DONOR_FLAT:
            c.append(min((sum(abs(x - y) for x, y in zip(n, kn)) / len(kn), kt - t) for t, n in on))
    c.sort()
    if not c:
        return None
    return c[0][1], c[0][0], next((s for s, d in c[1:] if abs(d - c[0][1]) > 0.5), 9.9)


def pic_flat(o_frames):
    return sum(_pic_norm(b)[0] >= DONOR_FLAT for _, b in o_frames) < 5


def lineup_by_picture(src, repl, cA, cB, tail, rep, post, reads):
    """replacement time - original time from the original's picture alone (it has no sound to match): a coarse match of
    the replacement's keyframes over +-PIC_SEARCH_S against PIC_WIN_S of the original's picture just before the gap,
    the existing fine frame alignment on it, and the same fine alignment at a second place (after the gap, else
    earlier in the file) that must agree within MAX_DRIFT_S. Still or black scenes (flat frames) are not used, and a
    winner needs a runner-up well behind it. OrigRefuse when the original has no two places with picture."""
    t0 = time.monotonic()
    ends = {"before": clear_end(cA, PIC_WIN_S), "earlier": cA - 0.5 - 30.0}
    if tail >= PIC_WIN_S + 1:
        ends["after"] = cB + post + 0.5 + PIC_WIN_S
    ends = {k: e for k, e in ends.items() if e >= PIC_WIN_S}
    grabbed, frames = [0.0], [0]

    def grab(who, path, start, dur, keys=False):
        t = time.monotonic()
        f = grey_frames(path, start, dur, keys=keys)
        grabbed[0] += 0 if keys else dur
        frames[0] += len(f)
        reads.append((who + (" keys" if keys else ""), round(start, 1), round(dur, 1), round(time.monotonic() - t, 1)))
        return f
    seen = {}

    def orig(name):
        if name not in seen:
            seen[name] = grab("orig", src, ends[name] - PIC_WIN_S, PIC_WIN_S)
        return seen[name]

    def fine(name, d):
        o = [x for x in orig(name) if x[0] >= ends[name] - PIC_FINE_S]
        r = grab("donor", repl, ends[name] - PIC_FINE_S + d - 0.4, PIC_FINE_S + 0.8)  # video_align's margins
        return frame_shift(o, r, d, 0.3) + (framing_cost(o, r, d, 0.3),)

    def good(n):
        return n in ends and not pic_flat(orig(n))
    tried = 0
    for n in ("before", "after", "earlier"):
        if not good(n):
            continue
        tried += 1
        o = orig(n)
        k = grab("donor", repl, o[0][0] - PIC_SEARCH_S, PIC_WIN_S + 2 * PIC_SEARCH_S, keys=True)
        c = pic_coarse(o, k)
        if c and c[1] <= PIC_MATCH_MAX and c[2] >= max(0.6, 2 * c[1]):  # a keyframe stands clear of the rest at this place
            v, margin, _ = fine(n, c[0])
            if v is not None and margin >= PIC_MARGIN and abs(v - c[0]) <= 0.1:
                for m in ("after", "earlier", "before"):
                    if m == n or not good(m):
                        continue
                    v2, margin2, cost2 = fine(m, v)
                    if v2 is None or cost2 is None:
                        continue  # a still or black place proves nothing: another may
                    if cost2 > PIC_MATCH_MAX:
                        raise Refuse("replacement's picture %s the gap does not match ours at that offset: other cut or speed" % m)
                    if margin2 < PIC_MARGIN:
                        continue  # matches, but so does its neighbour (a repeated shot): another place may tell
                    if abs(v2 - v) > MAX_DRIFT_S:
                        raise Refuse("replacement does not line up by picture %s the gap (%.0f ms): other cut or speed" % (
                            m, (v2 - v) * 1000))
                    rep["align"] = {"offset_s": round(v, 4), "path": "picture", "margin": round(margin, 3),
                                    "confidence": round(1 - c[1], 3),  # livestitch logs one: 1 = the same picture
                                    "coarse_score": round(c[1], 3), "confirmed_at": m, "confirm_offset_s": round(v2, 4),
                                    "decoded_s": round(grabbed[0], 1), "frames": frames[0], "took_s": round(time.monotonic() - t0, 1), "reads": reads}
                    return v
        if tried == 2:
            break
    if sum(map(good, ends)) < 2:
        raise OrigRefuse("the original has no sound to match and too little picture to line a replacement up by")
    raise Refuse("no picture match between the original and the replacement that a second place confirms")


def lineup_elsewhere(src, repl, cA, cB, tail, rep, pre, post, reads):
    """find_offset when the original's own window before the gap has no sound: the audio of other places of the original
    that have some (earlier first, then after the gap; read by the container's packet index): the first two clear matches
    must agree within MAX_DRIFT_S. With fewer than two clear places, by picture (lineup_by_picture)."""
    got = []
    wins = list(islice(sound_windows(src, cA - pre, cB + post + 5.0), SOUND_ALIGNS))  # packet probes only: nothing decoded
    for ws, wl in wins if len(wins) > 1 else ():  # one place cannot be confirmed: the replacement is not read for it
        try:
            off, conf = align(src, repl, ws, wl, reads=reads)
        except NoOrigAudio:
            continue
        if conf >= QUICK_CONF:
            got.append((off, conf, ws))
        if len(got) == 2:
            break
    if len(got) == 2:
        (o1, c1, w1), (o2, c2, w2) = got
        near = min(got, key=lambda g: abs(g[2] - cA))
        rep["align"] = {"offset_s": round(near[0], 4), "confidence": round(near[1], 4), "window_s": wl, "path": "elsewhere",
                        "places": [round(w1, 1), round(w2, 1)], "reads": reads}
        if abs(o1 - o2) > MAX_DRIFT_S:
            raise Refuse("replacement does not line up at two places of the original (%.0f ms, confidences %.2f and %.2f): "
                         "other cut or speed" % ((o2 - o1) * 1000, c1, c2))
        return near[0]
    return lineup_by_picture(src, repl, cA, cB, tail, rep, post, reads)


QUIET_STEP = 4            # -78 dB. AC-3 against AAC of the same noise (24 levels, 01-02) matched at a tenth of what passes here


def heard_from(path, cues):
    """The first of `cues` [(seconds, position)] at which a live rebuild of a gap right behind it could be lined up by
    sound, or None. It hears what find_offset would, the ALIGN_S that end SEAM_AUDIO_MAX_S before the gap, and asks the same match: is it still clear with all under QUIET_STEP gone? Nothing of the replacement is read,
    so a sound that repeats itself, or one that differs in the other release, passes."""
    try:
        own = envelope(path, 0.0, cues[-1][0] - SEAM_AUDIO_MAX_S)
    except ToolError:  # no sound track, or none that decodes
        return None
    for t, p in cues:
        end = int((t - SEAM_AUDIO_MAX_S) * 1000)
        o = own[max(0, end - int(ALIGN_S * 1000)):end]
        if o and best_lag(o, [x // QUIET_STEP * QUIET_STEP for x in o], 0)[1] >= QUICK_CONF:
            return p
    return None


def find_offset(src, repl, cA, cB, tail, rep, pre=2.0, post=0.5, early=None):
    """replacement time - original time from the audio before the gap, confirmed after it.

    A short window is tried first: the replacement is read over the network, and the full 90 s
    window (120 s of a 2160p remux with the search) took 4 minutes in a live test. The short
    window's answer is kept only when it is clear and the audio after the gap agrees with it;
    otherwise the full window decides, as before (its read covers the short one's).

    An original with no sound in those windows (a track that ends early, silence) is lined up elsewhere
    (lineup_elsewhere: its other places with sound, else its picture); rep["align"]["path"] says which.

    pre / post: how far before cA and after cB the original's audio is read (audio stored beside the lost stretch
    reads as zeros inside them: mp4stitch widens them). early: the future of stitch.early_fit, whose quick alignment of
    the same files is taken (waited for EARLY_FIT_S at most) in place of a second read."""
    ws = max(0.0, cA - pre - ALIGN_S)
    wlen = min(ALIGN_S, cA - pre - ws)
    if wlen < SOUND_MIN_S:
        raise OrigRefuse("less than 10 s of original audio before the gap")

    reads = []  # each alignment read's (file, start, length, wall seconds): where a slow plan's time went

    def after(off):
        return align(src, repl, cB + post, tail, search=2.0, off0=off, reads=reads) if tail >= 5 else None

    def agrees(ab, off):
        return ab is None or (ab[1] >= MIN_CONF and abs(ab[0] - off) <= MAX_DRIFT_S)

    def elsewhere():
        return lineup_elsewhere(src, repl, cA, cB, tail, rep, pre, post, reads)

    silent = False  # conf is exactly 0 only when the original's window is all zeros (best_lag)
    if wlen > QUICK_ALIGN_S and tail >= 5:
        got = None
        if getattr(early, "aligned", None) is not None and pre == 2.0:
            early.aligned.wait(EARLY_FIT_S)
            got = getattr(early, "align", None)
        try:
            if got and got[:3] == (src, repl, cA):
                qoff, qconf = got[3:]
            else:
                qoff, qconf = align(src, repl, cA - pre - QUICK_ALIGN_S, QUICK_ALIGN_S, reads=reads, fine=True)
        except NoOrigAudio:
            qoff, qconf = 0.0, 0.0
        silent = qconf == 0.0
        if qconf >= QUICK_CONF:
            try:
                ab = after(qoff)
            except NoOrigAudio:
                return elsewhere()  # clear before the gap, nothing after it to confirm with
            if agrees(ab, qoff):
                rep["align"] = {"offset_s": round(qoff, 4), "confidence": round(qconf, 4), "window_s": QUICK_ALIGN_S,
                                    "path": "quick", "reads": reads}
                rep["align_after_gap"] = {"offset_s": round(ab[0], 4), "confidence": round(ab[1], 4)}
                return qoff
    # the replacement is not read for the full window when the rest of it has no sound either
    if silent and not any(sound_times(src, t, SOUND_PROBE_S) for t in range(int(ws), int(cA - pre - QUICK_ALIGN_S), 10)):
        return elsewhere()
    try:
        off, conf = align(src, repl, ws, wlen, reads=reads, fine=True)
    except NoOrigAudio:
        return elsewhere()
    if conf == 0.0:
        return elsewhere()
    rep["align"] = {"offset_s": round(off, 4), "confidence": round(conf, 4), "window_s": round(wlen, 1),
                    "path": "full", "reads": reads}
    if conf < MIN_CONF:
        raise Refuse("alignment confidence %.2f below %.2f" % (conf, MIN_CONF))
    try:
        ab = after(off)
    except NoOrigAudio:
        return elsewhere()
    if ab is not None:
        rep["align_after_gap"] = {"offset_s": round(ab[0], 4), "confidence": round(ab[1], 4)}
        if not agrees(ab, off):
            raise Refuse("replacement does not line up after the gap (%.0f ms, confidence %.2f): other cut or speed" % (
                (ab[0] - off) * 1000, ab[1]))
    return off


# ---------------------------------------------------------------- strategy: copy vs encode

def window_packets(m, t_lo, t_hi, want=None, hashed=False):
    """{track: [(t_sec, key, data or sha1, dur_sec)]} for packets starting in [t_lo, t_hi) on m's clock"""
    sc = m.scale / NS
    vc = m.vcues()
    lo, hi = m.first_cluster, m.end
    for tk, p in vc:
        if tk * sc <= t_lo:
            lo = p
        if tk * sc >= t_hi:
            hi = p
            break
    out = {}
    for _p, _e, _ts, blocks in m.clusters(lo, hi, strict=False):
        for tr, t, key, data, dur in blocks:
            s = t * sc
            if (want is None or tr in want) and t_lo <= s < t_hi:
                out.setdefault(tr, []).append(
                    (s, key, hashlib.sha1(data).digest() if hashed else data, None if dur is None else dur * sc))
    return out


FRAME_CODECS = ("A_EAC3", "A_TRUEHD", "A_DTS")  # rung 1b: object / lossless tracks no encoder here can write
# a frame is a whole number of these samples: the period is snapped to one (stamps round to whole ms, so their mean drifts)
FRAME_UNIT = {"A_DTS": 32, "A_EAC3": 256}
TRUEHD_MAJOR = b"\xf8\x72\x6f\xba"


def frame_sync(codec, data):
    """whether a packet decodes on its own: a TrueHD major sync, a DTS frame, an E-AC-3 independent substream first"""
    if codec == "A_TRUEHD":
        return data[4:8] == TRUEHD_MAJOR
    if codec == "A_DTS":
        return data[:4] == audunits.DTS_SYNC
    return len(data) > 5 and data[:2] == b"\x0b\x77" and (data[2] >> 6) != 1


def frame_donor_ok(t, rt, op, rp):
    """whether the donor's track is the original's own kind of stream: codec, profile, layout, rate, CodecPrivate"""
    return bool(op and rp and canon(t["codec"]) in FRAME_CODECS and rt["codec"] == t["codec"] and rt["private"] == t["private"]
                and all(op.get(k) == rp.get(k) for k in ("codec_name", "profile", "channels", "channel_layout", "sample_rate")))


def truehd_timing(data):
    """the access unit header's 16-bit input timing (bytes 2-3), in samples, wrapping"""
    return int.from_bytes(data[2:4], "big")


def truehd_retime(data, timing):
    """the access unit with its input timing set to `timing` (samples, wrapping at 65536). The first nibble is a parity
    that makes the nibbles of the header and substream directory XOR to 0xF, so it follows the change (lab: a stretch whose
    timing does not continue the original's makes the decoder reject the unit after the join)."""
    t = timing & 0xFFFF
    old = int.from_bytes(data[2:4], "big")
    d = old ^ t
    d = (d >> 12) ^ (d >> 8 & 15) ^ (d >> 4 & 15) ^ (d & 15)
    return bytes([data[0] ^ d << 4, data[1]]) + t.to_bytes(2, "big") + bytes(data[4:])


def _crc8(poly):
    t = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c << 1 ^ poly) & 0xFF if c & 0x80 else c << 1
        t.append(c)
    return t


THD_CRC_RESTART, THD_CRC_TAIL = _crc8(0x1D), _crc8(0x63)  # a restart header's checksum, a substream's trailing checksum (ffmpeg's mlp.c)


def thd_substreams(data, n):
    """[(start, end, checked)] of the n substreams' data in a major sync unit: byte range and whether it ends in parity and checksum bytes"""
    p = 4 + 28
    if data[4 + 25] & 1:
        p += 2 + (data[4 + 26] >> 4) * 2
    heads = []
    for _ in range(n):
        w = int.from_bytes(data[p:p + 2], "big")
        p += 2 + 2 * (w >> 15)
        heads.append(((w & 0xFFF) * 2, bool(w >> 13 & 1)))
    out, a = [], p
    for end, chk in heads:
        out.append((a, p + end, chk))
        a = p + end
    return out


def thd_restart_checksum(b, bits):
    """ffmpeg's ff_mlp_restart_checksum: the CRC of the first `bits` bits of the substream data, its two flag bits left out"""
    n = (bits + 2) // 8
    c = THD_CRC_RESTART[b[0] & 0x3F]
    for x in b[1:n - 1]:
        c = THD_CRC_RESTART[c ^ x]
    c ^= b[n - 1]
    for i in range((bits + 2) & 7):
        c <<= 1
        if c & 0x100:
            c ^= 0x11D
        c ^= b[n] >> (7 - i) & 1
    return c & 0xFF


def thd_restart(data, out_timing=None, lossless=None):
    """a major sync unit with every restart header's output timing (samples, wrapping) set where given, and the lossless check
    byte of each substream with a restart header (each presentation has one a decoder compares: stereo, 5.1, the whole):
    `lossless` is one byte for them all, or a list of one per substream (None: as it is). Checksums and each substream's
    trailing parity and checksum redone. Every length stays: a header is written over itself"""
    try:
        subs = thd_substreams(data, data[4 + 16] >> 4)
    except IndexError:
        raise ToolError("a major sync unit is cut short") from None
    out = bytearray(data)
    if not any(thd_has_restart(data[a:e]) for a, e, _c in subs):
        raise ToolError("a major sync unit has no restart header")
    for i, (a, e, chk) in enumerate(subs):
        s = bytearray(data[a:e])
        if not thd_has_restart(s):
            continue  # an Atmos object substream opens with sync 0x31ec: its layout is no decoder's here, it stays as it is
        v = int.from_bytes(s[:32], "big")
        if out_timing is not None:
            v = v & ~(0xFFFF << 224) | (out_timing & 0xFFFF) << 224
        if lossless is not None and (b := lossless if isinstance(lossless, int) else lossless[i] if i < len(lossless) else None) is not None:
            v = v & ~(0xFF << 157) | b << 157
        k = 115 + 6 * ((v >> 212 & 15) + 1)  # the bit of the header's checksum: after the channel assignments
        v = v & ~(0xFF << 256 - k - 8) | thd_restart_checksum(v.to_bytes(32, "big"), k - 2) << 256 - k - 8
        s[:32] = v.to_bytes(32, "big")
        if chk:
            c = 0x3C
            for x in s[:-3]:
                c = THD_CRC_TAIL[c ^ x]
            par = 0xA9
            for x in s[:-2]:
                par ^= x
            s[-2:] = bytes([par, c ^ s[-3]])
        out[a:e] = s
    return bytes(out)


def thd_has_restart(s):
    """whether a substream's data opens with a restart header (flag bits 11, then the 13-bit sync 0x31ea)"""
    return len(s) >= 32 and s[0] >> 6 == 3 and int.from_bytes(s[:2], "big") >> 1 & 0x1FFF == 0x18F5


def thd_out_timing(data):
    """the output timing (samples, wrapping) in a major sync unit's restart header, None when the unit has none to read"""
    try:
        a, e, _c = thd_substreams(data, data[4 + 16] >> 4)[0]
    except (IndexError, ValueError):
        return None
    return int.from_bytes(data[a + 2:a + 4], "big") if data[4:8] == TRUEHD_MAJOR and thd_has_restart(data[a:e]) else None


THD_BITS = (24, 20, 16, 14, 12, 10, 8)  # significant bits an encode tries in turn while its units are larger than the room
THD_RATES = (48000, 96000, 192000)      # a unit is 1/1200 s at these: the grid frame_copy places units on
THD_LAYOUT = {2: "stereo", 6: "5.1", 8: "7.1"}  # the layouts of the originals we rebuild, by channels (8: two encodes, thd8_merge); no other layout can be told apart by its count
THD_MAJOR_UNITS = 16                    # units between the encoder's major syncs (its max_interval)
THD_FIRST_UNITS = THD_MAJOR_UNITS       # the first join's check byte is probed from this many units: a shorter encode has no major sync before its end
THD_PROBE_UNITS = 4800                  # a long gap's bit depth is chosen from encodes this long (4 s at 48 kHz) spread over the gap


def thd_quant(bits, ch, rate):
    """the -af tail that hands the TrueHD encoder `bits` significant bits: the rate and layout of the original's (aeval wants one
    expression per channel, and nothing may convert after the dither), then the samples rounded to that many with one step of
    triangular dither (random() keeps its state per expression, one per channel), as s32. 24 and up: the encoder's own."""
    f = "aformat=sample_rates=%d:channel_layouts=%s" % (rate, THD_LAYOUT[ch])
    if bits >= 24:
        return f + ":sample_fmts=s32p"
    q = 1 << (bits - 1)
    e = "|".join("floor(val(%d)*%d+random(0)-random(0)+0.5)/%d" % (c, q, q) for c in range(ch))
    return "%s,aeval=%s:c=same,aformat=sample_fmts=s32p" % (f, e)


def thd_guard(t):
    """a ToolError when track t's layout is not one the TrueHD encoder is given as it is, or its rate is off the grid frame_copy places units on"""
    if t["ch"] not in THD_LAYOUT:
        raise ToolError("a TrueHD original of %d channels: only 2, 6 and 8 are rebuilt" % t["ch"])
    if t.get("rate") not in THD_RATES:
        raise ToolError("a TrueHD unit is 1/1200 s only at %s Hz, not %s" % ("/".join(map(str, THD_RATES)), t.get("rate")))


def thd_whole(us, n):
    """the first n access units of an encode's packets: each whole by its own length word, the first a major sync"""
    if len(us) < n or n < 1 or not frame_sync("A_TRUEHD", us[0]) or any(
            len(x) < 8 or (int.from_bytes(x[:2], "big") & 0xFFF) * 2 != len(x) for x in us[:n]):
        raise ToolError("the encoder's packets are not whole TrueHD units from a major sync (%d of %d units)" % (len(us), n))
    return us[:n]


def thd_check(data):
    """the lossless check byte of each substream in a major sync unit (None for one with no restart header; None for all when it has
    no restart header or is cut short): one per presentation a decoder compares"""
    try:
        subs = [data[a:e] for a, e, _c in thd_substreams(data, data[4 + 16] >> 4)]
    except IndexError:
        return None
    c = [int.from_bytes(s[:32], "big") >> 157 & 0xFF if thd_has_restart(s) else None for s in subs]
    return c if any(x is not None for x in c) else None


def thd_group(kept, key, us, at):
    """us, the (track, tick, unit, ticks long) one block's encode gave a TrueHD track, in time order, with the units from the
    last major sync before tick `at` (where two blocks of a long gap meet) to the next one as the block made first had them
    (kept[key]). A decoder reads a unit against the state the major sync before it set, and two encodes do not give the same
    units (the dither starts anew): a block cut inside the 16 units left the later ones to decode against the other encode's
    state. A sync's check byte covers the units before it, so the two syncs where the encodes meet take the byte of the
    encode those units are from. Unchanged when us lacks the whole group."""
    sync = [i for i, x in enumerate(us) if frame_sync("A_TRUEHD", x[2])]
    a, b = max((i for i in sync if us[i][1] < at), default=None), min((i for i in sync if us[i][1] >= at), default=None)
    if a is None or b is None:
        return us
    # shortcut: kept in memory, so two blocks made before and after a restart still meet as cut; store it if that is ever heard
    grp = kept.setdefault(key, us[a:b + 1])
    if [x[1] for x in grp] != [x[1] for x in us[a:b + 1]]:
        return us

    def checked(x, y):  # unit x with the check byte of y
        c = thd_check(y[2])
        return x if c is None else (*x[:2], thd_restart(x[2], None, c), *x[3:])
    return us[:a] + [checked(grp[0], us[a])] + grp[1:-1] + [checked(us[b], grp[-1])] + us[b + 1:]


def thd8_graph(idx, af, rate, bits):
    """ffmpeg's -filter_complex for 7.1: donor stream idx (after the filter af) as a 5.1(side) encode [a], and a 4.0 encode [b] with the
    back pair in channels 2-3 (silent FL, FR). The layout is set before thd_quant: nothing may convert after the dither"""
    # shortcut: inside a gap the 5.1 presentation has no back channels and the stereo one no centre, only a device that cannot decode 7.1 notices
    pre = ",".join(x for x in (af, thd_quant(bits, 8, rate)) if x)
    return "[0:a:%d]%s,asplit[x][y];[x]pan=5.1(side)|c0=c0|c1=c1|c2=c2|c3=c3|c4=c6|c5=c7[a];[y]pan=4.0|c2=c4|c3=c5[b]" % (idx, pre)


def thd8_crc16(b):
    """ffmpeg's ff_mlp_checksum16: MSB first, polynomial 0x002D, start 0"""
    c = 0
    for x in b:
        c ^= x << 8
        for _ in range(8):
            c = (c << 1 ^ (0x2D if c & 0x8000 else 0)) & 0xFFFF
    return c


def thd8_sync_crc(h):
    """the two bytes that close a major sync, h being the sync without them"""
    return (thd8_crc16(h[:-2]) ^ int.from_bytes(h[-2:], "big")).to_bytes(2, "big")


THD8_PEAK = 6400  # a 7.1 sync's 15-bit peak data rate field, the same in every block: rate / 24 bytes a unit (2000 at 48 kHz, 1300 seen)
THD_71 = 0x4F     # the 13-bit channel assignment of plain 7.1 in a major sync


def thd8_cap(rate):
    """the bytes a unit may take at the peak rate thd8_major declares"""
    return THD8_PEAK * rate // 153600


def thd8_major(orig):
    """the original's major sync (orig: the unit) as a plain 7.1 one of 3 substreams, no object substream, the peak rate of THD8_PEAK"""
    h = bytearray(orig[4:30])
    h[10:12] = b"\0\0"
    h[14:16] = ((orig[18] & 0x80) << 8 | THD8_PEAK).to_bytes(2, "big")
    h[16:18] = b"\x30\x7c"
    h[25] &= 0xFE
    return bytes(h) + thd8_sync_crc(h)


def thd8_tail(s):
    """substream data s with its trailing parity and checksum bytes"""
    c, p = 0x3C, 0xA9
    for x in s[:-1]:
        c = THD_CRC_TAIL[c ^ x]
    for x in s:
        p ^= x
    return bytes(s) + bytes([p, c ^ s[-1]])


def thd8_bits(s):
    """a reader: r(k) is the next k bits of s, r.p the bits read"""
    v, n = int.from_bytes(s, "big"), len(s) * 8

    def r(k):
        r.p += k
        return v >> (n - r.p) & ((1 << k) - 1)
    r.p = 0
    return r


def thd8_head(s):
    """({field: value}, the bit where the channel params start) of a substream's restart header in a major sync unit; a ToolError
    when the header is none or carries presence flags or a matrix"""
    r = thd8_bits(s)
    if r(2) != 3 or r(14) != 0x31EA:
        raise ToolError("no restart header in a substream")
    f = {k: r(w) for k, w in (("out", 16), ("mn", 4), ("mx", 4), ("mm", 4), ("nsh", 4), ("seed", 23), ("shift", 4), ("lsbs", 5), ("bits", 5),
                              ("bits2", 5), ("chk", 1), ("lossless", 8), ("ign", 16))}
    r(6 * (f["mm"] + 1) + 8)
    f["os"], f["qs"], f["size"] = [0] * (f["mm"] + 1), [0] * (f["mx"] + 1), None
    if r(1):
        raise ToolError("a substream with presence flags")
    if r(1):
        f["size"] = r(9)
    if r(1):
        raise ToolError("a substream with a matrix")
    if r(1):
        f["os"] = [r(4) for _ in f["os"]]
    if r(1):
        f["qs"] = [r(4) for _ in f["qs"]]
    return f, r.p


def thd8_third(six, back):
    """substream 2 (channels 6-7) of a major sync unit: substream 1 of the 5.1 encode's unit (six) and of the 4.0 encode's (back,
    FL FR silent, the back pair in channels 2-3), the back pair's header and blocks as the third substream's, matrix-free"""
    a, _ = thd8_head(six)
    b, p = thd8_head(back)
    if (a["mn"], a["mx"], b["mn"], b["mx"]) != (2, 5, 2, 3):
        raise ToolError("the encodes' substreams are not the layouts expected (5.1 and 4.0)")
    out = n = 0
    c, bits = b["lossless"], max(a["bits"], b["bits"])
    for v, k in ((3, 2), (0x31EB, 14), (b["out"], 16), (6, 4), (7, 4), (7, 4), (0, 4), (0, 23), (max(a["shift"], b["shift"]), 4), (b["lsbs"], 5),
                 (bits, 5), (bits, 5), (b["chk"], 1), (a["lossless"] ^ (c << 4 | c >> 4) & 0xFF, 8), (0, 16)) + tuple((i, 6) for i in range(8)):
        out, n = out << k | v, n + k
    k = n  # the header's checksum goes here
    fields = [(0, 8), (0, 1)] + [(1, 1), (b["size"], 9)] * (b["size"] is not None) + [(0, 1)] * (b["size"] is None) + [(0, 1), (1, 1)]
    fields += [(x, 4) for x in a["os"] + b["os"][2:]] + [(1, 1)] + [(x, 4) for x in a["qs"] + b["qs"][2:]]
    for v, w in fields:
        out, n = out << w | v, n + w
    rest = len(back) * 8 - 16 - p  # back's bits after its header, without parity and checksum
    v = int.from_bytes(back[:-2], "big") & ((1 << rest) - 1)
    z = (v & -v).bit_length() - 1  # the last block ends in a 1 bit: the zeros after it pad to 16 bits, and a whole word too many is an error
    v, rest = v >> z, rest - z
    out, n = out << rest | v, n + rest
    pad = -n % 16
    s = bytearray((out << pad).to_bytes((n + pad) // 8, "big"))
    ck = thd_restart_checksum(s[:40], k - 2)
    s[:32] = (int.from_bytes(s[:32], "big") | ck << 256 - k - 8).to_bytes(32, "big")
    return thd8_tail(s)


def thd8_merge(a, b, orig):
    """one 8-channel access unit from the 5.1 encode's unit a and the 4.0 encode's unit b, both major sync units or both not;
    orig: the original's last major sync unit, whose sync the plain 7.1 one is made from"""
    maj = a[4:8] == TRUEHD_MAJOR
    if maj != (b[4:8] == TRUEHD_MAJOR):
        raise ToolError("the two encodes' major syncs differ")
    if maj:
        if a[20] >> 4 != 2 or b[20] >> 4 != 2:
            raise ToolError("this ffmpeg writes 5.1 TrueHD as one substream")
        (a0, _, _), (a1, a2, _) = thd_substreams(a, 2)
        _, (b1, b2, _) = thd_substreams(b, 2)
        s2, h, body, d = thd8_third(a[a1:a2], b[b1:b2]), thd8_major(orig), a[a0:a2], a[32:36]
    else:
        s2, h, body, d = b[8 + (int.from_bytes(b[4:6], "big") & 0xFFF) * 2:], b"", a[8:], a[4:8]
        r = thd8_bits(s2[:3])  # the first block's params: no restart header, presence flags, matrix, output shift or quant step
        if r(1) and (r(2) or (r(9) if r(1) else 0) < 0 or r(3)):
            raise ToolError("the encode's channel fields change inside a group")
    d += ((0x2000 if maj else 0x6000) | (len(body) + len(s2)) // 2).to_bytes(2, "big")
    out = bytearray(a[:4] + h + d + body + s2)
    n = len(out) // 2
    if n > 0xFFF:
        raise ToolError("a merged unit longer than a length word holds")
    out[0], out[1] = n >> 8, n & 0xFF
    p = 0
    for x in out[:4] + d:
        p ^= x >> 4 ^ x & 15
    out[0] |= (p ^ 15) << 4
    return bytes(out)


def thd_sync(ch, pre):
    """(the index in pre (the original's units before the gap, the data third) of its last major sync unit or None, that unit or None);
    a ToolError for 7.1 when there is none to make its sync from, or its channel assignment is not plain 7.1 (the merged substreams
    would play under an Atmos or other layout's sync)"""
    mj = next((i for i in range(len(pre) - 1, -1, -1) if frame_sync("A_TRUEHD", pre[i][2])), None)
    if ch == 8 and mj is None:
        raise ToolError("no major sync of the original in the stretch before the gap to make its 7.1 sync from")
    if ch == 8 and int.from_bytes(pre[mj][2][10:12], "big") & 0x1FFF != THD_71:
        raise ToolError("the original's 8-channel major sync assigns channels %#x, not plain 7.1" % (int.from_bytes(pre[mj][2][10:12], "big") & 0x1FFF))
    return mj, None if mj is None else pre[mj][2]


def thd_units(pk, cnt, ch, sync):
    """the cnt whole units of an encode's packets pk ((track, seconds, key, data, seconds long) each): for 7.1 the 5.1 encode's and the
    4.0 encode's merged unit by unit with the original's major sync unit `sync`, none larger than the peak the sync declares"""
    if ch != 8:
        return thd_whole([x[3] for x in pk], cnt)
    two = [[x[3] for x in pk if x[0] == n] for n in sorted({x[0] for x in pk})]
    if len(two) != 2:
        raise ToolError("the 7.1 encode gave %d tracks, not 2" % len(two))
    us = [thd8_merge(a, b, sync) for a, b in zip(*(thd_whole(x, cnt) for x in two))]
    if us and max(map(len, us)) > thd8_cap(48000 << (us[0][8] >> 4 & 7)):
        raise ToolError("a merged unit of %d bytes is over the peak rate the 7.1 sync declares" % max(map(len, us)))
    return us


def aux_map(t, idx, af, thd):
    """(ffmpeg's input mapping and encoder options that encode donor stream idx as audio track t, the -af left to add): TrueHD 7.1
    is two encodes (thd8_merge), a 5.1 one and a 4.0 one with the back pair in channels 2-3; thd: the TrueHD tracks' runs
    (thd_track's), whose bits are the significant bits of the encode"""
    rate, ch = enc_rate(t), enc_ch(t)
    bits = thd[t["number"]]["bits"] if t["codec"] == "A_TRUEHD" else None
    if t["codec"] == "A_TRUEHD" and ch == 8:
        return ["-filter_complex_threads", "1", "-filter_complex", thd8_graph(idx, af, rate, bits), "-map", "[a]", "-map", "[b]", "-vn", "-sn",
                "-c:a", audio_enc(t)], None
    if t["codec"] == "A_TRUEHD":
        af = ",".join(x for x in (af, thd_quant(bits, ch, rate)) if x)
        return ["-map", "0:a:%d" % idx, "-vn", "-sn", "-c:a", audio_enc(t)], af  # thd_quant's aformat is the rate and layout: no sample changes after the dither (ffmpeg 7.1 only renames 5.1 to 5.1(side))
    return ["-map", "0:a:%d" % idx, "-vn", "-sn", "-c:a", audio_enc(t), "-ar", str(rate), "-ac", str(ch)], af


AUX_SHORT_S = 1.0  # sound that ends this long before the end asked for: no encoder's last frame is that long (0.4 s at most)


DTS_CORE_SYNC = bytes.fromhex("7ffe8001")
DTS_HD_RESET_ID = 5  # the extension substream's hd_stream_id of the reset frame: the films' own (0 as DTS-HD MA is muxed) differs


def _crc16(b):  # CRC-16/CCITT, init 0xFFFF: ffmpeg's AV_CRC_16_CCITT, the extension substream header's check
    r = 0xFFFF
    for x in b:
        r ^= x << 8
        for _ in range(8):
            r = ((r << 1) ^ 0x1021) & 0xFFFF if r & 0x8000 else (r << 1) & 0xFFFF
    return r


def dts_reset_ext(hd_id=DTS_HD_RESET_ID, payload=8):
    """An extension substream (sync 64582025) of one XLL-only audio asset of `payload` zero bytes with stream id hd_id and no
    XLL sync word. Laid behind the last core frame of a rebuilt stretch, it makes ffmpeg's XLL decoder drop its peak-rate
    smoothing state (dca_xll.c ff_dca_xll_parse: another hd_stream_id -> clear_pbr) and, with no sync word, answer EAGAIN
    (logged at VERBOSE) and go on with the core. The lossless sound that follows then starts clean: without it the first XLL frame
    after the stretch is parsed behind the last pre-stretch bytes: "Read past end of XLL band data" (lab 5101).
    Bit order as dca_exss.c reads it: user bits, index, wide flag, header size, exss size, static fields (1 presentation,
    1 asset), asset size, the asset descriptor (lossless only, 6 channels 48 kHz 16 bit), CRC16."""
    def bits(fields):
        v = n = 0
        for val, nb in fields:
            v, n = (v << nb) | (val & ((1 << nb) - 1)), n + nb
        return v, n
    dv, dn = bits([(0, 3), (0, 3), (15, 5), (12, 4), (5, 8), (0, 1), (0, 3), (0, 1), (0, 1), (1, 2), (payload - 1, 16), (0, 1), (hd_id, 3)])
    dbytes = (9 + dn + 7) // 8  # the descriptor: 9 bits of size, then the fields above
    dv, dn = (dbytes - 1 << dn) | dv, 9 + dn
    dsc = dv << (dbytes * 8 - dn)
    nbits = 74 + dbytes * 8  # the header's fixed fields, then the descriptor bit for bit
    hsize = 4 + (nbits + 7) // 8 + 2
    hv, hn = bits([(0, 8), (0, 2), (0, 1), (hsize - 1, 8), (hsize + payload - 1, 16), (1, 1), (0, 2), (0, 3), (0, 1), (0, 3), (0, 3),
                   (1, 1), (1, 8), (0, 1), (payload - 1, 16)])
    assert hn == 74
    body = ((hv << dbytes * 8 | dsc) << ((nbits + 7) // 8 * 8 - nbits)).to_bytes(hsize - 6, "big")
    return bytes.fromhex("64582025") + body + _crc16(body[1:]).to_bytes(2, "big") + bytes(payload)


def dts_exss_xll(ext):
    """(has an XLL asset, its hd_stream_id or None) of the extension substream `ext` (its sync word first), None when it cannot be
    read as ffmpeg reads it: a port of dca_exss.c ff_dca_exss_parse and parse_descriptor (one presentation, one asset)"""
    v, tot, pos = int.from_bytes(ext, "big"), len(ext) * 8, [0]

    def get(n):
        if pos[0] + n > tot:
            raise ValueError("short")
        pos[0] += n
        return v >> (tot - pos[0]) & ((1 << n) - 1)
    cnt = lambda m: bin((m & 0xFFFF) | ((m & 0xAE66) << 16)).count("1")  # noqa: E731  ff_dca_count_chs_for_mask
    pop = lambda m: bin(m).count("1")  # noqa: E731
    try:
        if get(32) != 0x64582025:
            return None
        get(8)
        index, wide = get(2), get(1)
        get(8 + 4 * wide)
        nb = 16 + 4 * wide
        get(nb)
        static = get(1)
        mixon, nmix, nmixch = 0, 0, []
        if static:
            get(2 + 3)  # reference clock, frame duration
            if get(1):
                get(36)
            if get(3) + 1 > 1 or get(3) + 1 > 1:
                return None
            get(pop(get(index + 1)) * 8)
            mixon = get(1)
            if mixon:
                get(2)
                sn = (get(2) + 1) << 2
                nmix = get(2) + 1
                nmixch = [cnt(get(sn)) for _ in range(nmix)]
        get(nb)  # the asset's size
        get(9 + 3)  # descriptor size, asset index
        es = e6 = 0
        nch = 0
        if static:
            if get(1):
                get(4)
            if get(1):
                get(24)
            if get(1):
                get((get(10) + 1) * 8)
            get(5 + 4)  # PCM resolution, maximum sample rate
            nch = get(8) + 1
            if get(1):  # one to one map of channels to speakers
                es = nch > 2 and get(1)
                e6 = nch > 6 and get(1)
                sbits = 0
                if get(1):
                    sbits = (get(2) + 1) << 2
                    get(sbits)
                nsets = get(3)
                if nsets and not sbits:
                    return None
                nspk = [cnt(get(sbits)) for _ in range(nsets)]
                for i in range(nsets):
                    nrc = get(5) + 1
                    for _ in range(nspk[i]):
                        get(pop(get(nrc)) * 5)
            else:
                get(3)
        drc = get(1)
        if drc:
            get(8)
        if get(1):
            get(5)
        if drc and es:
            get(8)
        if mixon and get(1):
            get(1 + 6)  # external mixing flag, gain
            get(8) if get(2) == 3 else get(3)
            if get(1):
                for i in range(nmix):
                    get(6 * nmixch[i])
            else:
                get(6 * nmix)
            ndmix = nch + (6 if e6 else 0) + (2 if es else 0)
            for i in range(nmix):
                if not nmixch[i]:
                    return None
                for _ in range(ndmix):
                    get(pop(get(nmixch[i])) * 6)

        def xll_params():
            get(nb)
            if get(1):
                get(4)
                get(get(5) + 1)
                get(nb)
        mode, mask = get(2), 0
        if mode == 0:
            mask = get(12)
            if mask & 0x010:
                get(14)
                if get(1):
                    get(2)
            if mask & 0x020:
                get(14)
            if mask & 0x040:
                get(14)
            if mask & 0x080:
                get(12)
            if mask & 0x100:
                get(14)
                if get(1):
                    get(2)
            if mask & 0x200:
                xll_params()
        elif mode == 1:
            mask = 0x200
            xll_params()
        elif mode == 2:
            mask = 0x100
            get(14)
            if get(1):
                get(2)
        if mode == 0 and mask & 0x400:
            get(16)
        if mode == 0 and mask & 0x800:
            get(16)
        return (True, get(3)) if mask & 0x200 else (False, None)
    except ValueError:
        return None


def dts_kept_xll(data):
    """(has XLL, hd_stream_id) of the DTS frame `data` (a core frame, its extension substream behind it on a 4-byte boundary),
    None for a core-only frame or one that cannot be read"""
    data = bytes(data)
    if data[:4] != DTS_CORE_SYNC or len(data) < 8:
        return None
    end = ((((int.from_bytes(data[4:8], "big") >> 4) & 0x3FFF) + 1) + 3) & ~3
    return dts_exss_xll(data[end:]) if data[end:end + 4] == bytes.fromhex("64582025") else None


def dts_kept_stream_id(orig, n, cA, cB):
    """hd_stream_id of the XLL asset of the original's own frames of track n next to the stretch (the first behind it, else the
    last before it); None when they carry none (core only, HRA, unreadable): the reset is for lossless sound that starts again"""
    for lo, hi in ((cB, cB + 3.0), (max(0.0, cA - 3.0), cA)):
        try:
            for _t, _k, data, _d in window_packets(orig, lo, hi, want={n}).get(n, []):
                for fr in audunits.unlace(data, getattr(data, "lace", 0)):
                    if (info := dts_kept_xll(fr)) is not None:
                        return info[1] if info[0] else None
        except Exception:  # noqa: BLE001  # damaged bytes there: no reset, never a rebuild that stops
            continue
    return None


def dts_with_reset(data, hd_id=DTS_HD_RESET_ID):
    """the core frame of packet `data` padded to 4 bytes (the extension must start on one) and dts_reset_ext behind it; the
    packet unchanged when it is no single core frame"""
    data = bytes(data)
    if data[:4] != DTS_CORE_SYNC or len(data) < 8:
        return data
    fs = ((int.from_bytes(data[4:8], "big") >> 4) & 0x3FFF) + 1
    end = (fs + 3) & ~3
    return data[:fs].ljust(end, b"\0") + dts_reset_ext(hd_id) if len(data) >= fs else data


def add_dts_reset(rows, tracks):
    """rows: the rebuilt sound packets (track, tick, data, dur) placed per interval (lists), tracks: {DTS-HD MA track: the reset's
    hd_stream_id} whose lossless sound starts again behind the stretch. The last rebuilt packet of each gets the reset extension"""
    for n, hd_id in dict(tracks).items():
        at = max(((i, k) for i, r in enumerate(rows) for k, x in enumerate(r) if x[0] == n), key=lambda ik: rows[ik[0]][ik[1]][1], default=None)
        if at is not None:
            x = rows[at[0]][at[1]]
            rows[at[0]][at[1]] = (x[0], x[1], dts_with_reset(x[2], hd_id), *x[3:])


def aux_whole(t, pk, dur, after):
    """pk, the packets (seconds, data, seconds long or None) an encode of `dur` seconds gave for track t; a ToolError when
    a sound track's end more than AUX_SHORT_S before the end. ffmpeg takes an input that ends early as over and
    returns 0 (the release's sound ends there, or a piece of it could not be read and the answer was cut): the rest of
    the gap or block played silent under a rebuild that said ok. The picture has its frame count, TrueHD thd_whole.
    after: the original's (track, ticks) stored behind the gap. A track that is not there may end inside the gap, in every
    release alike: not checked."""
    end = max((x[0] + (x[2] or 0.0) for x in pk), default=0.0)
    if t["type"] == 2 and end < dur - AUX_SHORT_S and any(tr == t["number"] for tr, _t in after):
        raise ToolError("the encode of audio track %d ends %.1f s into the %.1f s asked for" % (t["number"], end, dur))
    return pk


def aux_trial_spans(gl):
    """(start, seconds) of the trial encodes plan() runs for a sound track made in blocks, in a gap of gl seconds: its
    start, and (a gap over 3 s) its end, where a track that ends inside the gap shows (aux_whole) before a piece is written"""
    return ((0.0, 1.0), (gl - 2.0, 2.0)) if gl > 3.0 else ((0.0, 1.0),)


def aux_est_bps(pk, own_bps):
    """bytes a second of a sound track's trial packets pk, or the original track's own rate when that is higher
    (a variable-rate codec's first second may be quiet)"""
    return max(sum(len(x[1]) for x in pk), own_bps)


def room_left(room, est_bps, secs):
    """the picture's bytes of an interval of `secs` seconds that has `room` after the trials' sound is counted in"""
    return room - est_bps * secs


def text_asis(t, idx, rtr):
    """whether text track t is taken from replacement stream idx as it is (same format), not through ffmpeg"""
    rt = [x for x in rtr if x["type"] == t["type"]]
    return t["type"] == 17 and idx < len(rt) and rt[idx]["codec"] == t["codec"] and not rt[idx].get("enc")


def thd_finish(t, g, pk, j0, cnt):
    """units j0 .. j0+cnt-1 of track t's run g (thd_track's) from the packets pk of its encode: each with the input timing the
    original's units continue, the major syncs with the output timing and the first one's check bytes (g["lc"]) as well"""
    us = thd_units(pk, cnt, t["ch"], g.get("sync"))
    us = [truehd_retime(x, g["tm"](1 + j0 + i)) for i, x in enumerate(us)]
    for i, x in enumerate(us):
        if frame_sync(t["codec"], x):  # output timing runs on from the original's; the first major's check bytes are the original's running ones
            us[i] = thd_restart(x, g["om"](1 + j0 + i) if g["om"] else None, g["lc"] if j0 + i == 0 else None)
    return us


def thd_open(t, pre, g, work, make, notes):
    """g's sync (the original's last major sync unit before the gap, for 7.1) and its first major sync's check bytes: the decoder
    compares each restart header's with the XOR of the samples of its presentation decoded since the last one. make(j0, cnt,
    bits): the units of the encode. A failed probe is no reason to stop the rebuild (the sync's ToolError is a Refuse)"""
    mj, g["sync"] = thd_sync(t["ch"], pre)
    if mj is not None:
        try:  # a decoder only warns of a wrong byte
            with tempfile.TemporaryDirectory(dir=work) as td:
                g["lc"] = thd_running_check(os.path.join(td, "chk.thd"), [x[2] for x in pre[mj:]], [make(0, THD_FIRST_UNITS, THD_BITS[0])[0]])
        except ToolError as e:
            notes.append("TrueHD: the first major sync keeps the encoder's check byte (%s)" % e)


def thd_fit(make, budget):
    """(units, bits) of make(bits) for the first of THD_BITS whose units take no more than `budget` bytes (None: any);
    a ToolError when none does"""
    for bits in THD_BITS:
        us = make(bits)
        if budget is None or sum(map(len, us)) <= budget:
            return us, bits
    raise ToolError("even %d significant bits take %d bytes where the original's units left %d" % (THD_BITS[-1], sum(map(len, us)), budget))


def thd_stamp(g1, j, d, ms):
    """seconds from a block's start (ms whole ms into the gap) of the unit j on the grid. aux_block adds ms back after rounding to
    ms: the tick is rounded from j alone, not from the block's start, or a unit on a half-ms tie gets two ticks from two blocks"""
    return (round((g1 + j * d) * 1000) - ms) / 1000


def truehd_grid(pre, post, g0, d):
    """(units from the original's last stored unit to post[0], input timing of the unit j after that one, output timing of it):
    the unit count by index, as the stamps (whole ms) can be a unit off. Both timings are None-safe functions of j (1 = the first
    lost unit; post[-1], the original's next major sync, is j = n_b + len(post) - 1).
    Output timing steps one unit a unit, so the restart headers of the last major sync before the gap and of post[-1] fix the count
    where the 16 bits allow (a window of 8192 units); the stamps pick among those. Input timing does not step evenly on real
    tracks (it follows the encoder's buffer, a unit's step is not its length in samples): it runs from the last stored unit's value to
    post[-1]'s in even steps, which keeps the delay between the two (output - input) moving between the original's own two delays
    only. out is None when the original's headers give no output timing to continue."""
    n_b = round((post[0][0] - g0) / d)
    p_in = truehd_timing(pre[-1][2])
    mj = next((i for i in range(len(pre) - 1, -1, -1) if frame_sync("A_TRUEHD", pre[i][2])), None)
    o0, o1 = thd_out_timing(pre[mj][2]) if mj is not None else None, thd_out_timing(post[-1][2])
    rate = pre[mj][2][8] >> 4 if mj is not None and len(pre[mj][2]) > 8 else 0  # the major sync's sampling rate code
    u = 40 << (rate & 7) if rate in (0, 1, 2, 8, 9, 10) else 40  # a unit's samples
    out = None
    if o0 is not None and o1 is not None:
        base = len(pre) - 1 - mj + len(post) - 1  # units from that major sync to post[-1], less the n_b between
        k = next((n for n in (n_b, n_b - 1, n_b + 1, n_b - 2, n_b + 2, n_b - 3, n_b + 3) if n >= 1 and (base + n) * u % 65536 == (o1 - o0) % 65536), None)
        if k is not None:
            n_b, out = k, lambda j: (o0 + (j + len(pre) - 1 - mj) * u) & 0xFFFF
    last = n_b + len(post) - 1  # j of post[-1]
    span = (truehd_timing(post[-1][2]) - p_in) % 65536
    span += 65536 * round((u * last - span) / 65536)  # whole turns of the 16 bits, from the units' nominal length
    # the units j <= 0 are the original's own last ones, which a frame copy takes over: their timing stays
    return n_b, lambda j: truehd_timing(pre[len(pre) - 1 + j][2]) if j <= 0 else (p_in + (j * span + last // 2) // last) & 0xFFFF, out


THD_DOWNMIX = ("stereo", "5.1(side)")  # what a decoder is asked for to play substream 0 and 1 of a unit; its last substream plays whole


def thd_running_check(path, run, tail):
    """the lossless check bytes, one per substream with a restart header (None for the others), a decoder holds when it reaches the
    major sync unit `tail[-1]` after the units `run` (the original's from its last major sync to the gap) and `tail[:-1]` (which
    start on a major sync): the check byte of that last unit made to differ from it, a decoder's warning names its own value,
    each substream's from a decode of its own presentation (-downmix). A decoder that warns of none holds 0, proved by one more
    decode with another byte: a decode that never compares the byte is a ToolError (None for a substream before the last), not a silent 0"""
    us = list(tail)
    if len(us) > 1:
        us[0] = thd_restart(us[0], None, 0x5A)  # a warning of its own is not the last one's
    thd_restart(us[-1])  # a ToolError when it has no restart header
    have = thd_check(us[-1])
    last = max(i for i, c in enumerate(have) if c is not None)

    def held(down, stored):
        us[-1] = thd_restart(us[-1], None, stored)
        with open(path, "wb") as f:
            f.write(b"".join(run) + b"".join(us))
        r = audio_run(["ffmpeg", "-nostdin", "-v", "warning", *down, "-f", "truehd", "-i", path, "-map", "0:a:0", "-vn", "-f", "null", "-"], timeout=300)
        return re.findall(rb"expected %02x, calculated ([0-9a-f]{2})" % stored, r.stderr)

    def one(i):
        down = [] if i == last else ["-downmix", THD_DOWNMIX[i]]
        if m := held(down, 0):
            return int(m[-1], 16)
        if (m := held(down, 0x5A)) and m[-1] == b"00":
            return 0
        if i != last:  # one presentation unread leaves its own byte as it is, not the last one's too
            return None
        raise ToolError("the decoder did not compare the check byte of the unit")
    return [one(i) if c is not None and (i == last or i < len(THD_DOWNMIX)) else None for i, c in enumerate(have)]


def thd_seam_checks(path, before, run, after):
    """(run, after) with the lossless check bytes a decoder holds at the two seams of a stretch of whole units that starts on a
    major sync and ends where the original's major sync unit `after` follows: the run's first unit takes the byte that follows
    `before` (the original's units from its last major sync to the stretch; empty: no byte to set), `after` the one that follows
    the run. Same length, as thd_restart"""
    if before:
        run = [thd_restart(run[0], None, thd_running_check(path, before, [run[0]]))] + run[1:]
    # the history matters when the run has fewer substreams than the original: the decoder compares the byte of a substream the run lacks
    return run, thd_restart(after, None, thd_running_check(path, before, run + [after]))


def unlaced(pk):
    """window_packets' packets with each laced block taken apart into its frames, their times spread evenly up to the next block's"""
    out = []
    for i, (t, key, data, dur) in enumerate(pk):
        try:
            fr = audunits.unlace(data, getattr(data, "lace", 0))
        except (ValueError, IndexError):
            raise ToolError("a laced sound block's frame sizes cannot be read")
        if len(fr) == 1:
            out.append((t, key, fr[0], dur))
            continue
        # the last block has no next one: its frames are as long as those before it
        step = (pk[i + 1][0] - t) / len(fr) if i + 1 < len(pk) else out[-1][0] - out[-2][0] if len(out) > 1 else 0
        out += [(t + k * step, key, f, None) for k, f in enumerate(fr)]
    return out


def frame_copy(pre, donor, toff, lo, hi, codec, tk, secs, post=None, rate=None):
    """The donor's frames for the gap [lo, hi) (seconds on the original's clock), each stamped on the original's own frame grid
    (the last frame before the gap plus whole frame periods): ([(t, data, dur)], max stamp error s, frame period s).
    It starts on the first frame that decodes alone. pre: the original's packets before the gap, donor: the donor's, toff:
    donor time minus original time.
    TrueHD decodes on state between major syncs, so both seams run on whole units: the run starts on the donor's last major
    sync at or before the gap's first unit (units before the gap, the original's last ones, are to be voided) and ends on the
    unit before the original's next major sync (hi is not used). post: the original's packets from the gap's end up to and
    including that sync. rate: the track's sampling rate, to snap the period to whole FRAME_UNIT samples.
    The other codecs: the donor's frame nearest the gap's first frame time, then one frame per grid step (each frame to its
    nearest step lets two whole-ms stamps land on one, lab 2891)."""
    truehd = codec == "A_TRUEHD"
    if not truehd:  # mkvmerge laces up to 8 frames into a block: read as one frame it has no sync word and the wrong period (4387)
        pre, donor = unlaced(pre), unlaced(sorted(donor, key=lambda x: x[0]))
    if len(pre) < 8:
        raise ToolError("too few frames before the gap to place the donor's on the original's grid")
    w = pre[-400:]
    # an access unit is 40 samples at 48 kHz; the others: the mean over the window, as ms stamps round (a 10.67 ms DTS frame is 10 or 11)
    d = 1 / 1200 if truehd else (w[-1][0] - w[0][0]) / (len(w) - 1)
    if d <= 0:
        raise ToolError("the original's frames have no period")
    g0, out, err = pre[-1][0], [], 0.0
    if truehd:
        if not post or not frame_sync(codec, post[-1][2]):
            raise ToolError("no major sync of the original after the gap to end the donor's units on")
        # units after the last stored one, by index: the stamps (whole ms) can be a unit off, the input timing (samples, wrapping) is not
        n_b, tm, om = truehd_grid(pre, post, g0, d)
        dn = sorted(donor, key=lambda x: x[0])
        if not dn:
            raise ToolError("the donor has no frame that decodes alone in the gap")
        m_a = min(range(len(dn)), key=lambda i: abs(dn[i][0] - toff - g0 - d))  # the donor's unit for the gap's first
        m_s = next((i for i in range(m_a, -1, -1) if frame_sync(codec, dn[i][2])), None)
        if m_s is None:
            raise ToolError("the donor has no major sync at or before the gap")
        k = m_a - m_s
        run = dn[m_s:m_s + n_b + len(post) - 2 + k]
        if len(run) < n_b + len(post) - 2 + k:
            raise ToolError("the donor ends before the original's next major sync")
        for i, (t, _k, data, du) in enumerate(run):
            g = g0 + (1 - k + i) * d
            err = max(err, abs(g - (t - toff)))
            # another release's units do not continue the original's timing: input timing in every unit, output timing in each restart header
            j = 1 - k + i
            data = truehd_retime(data, tm(j))
            if om and frame_sync(codec, data):
                data = thd_restart(data, om(j))
            out.append((g, data, du if du is not None else d))
    else:
        if rate and codec in FRAME_UNIT:
            u = FRAME_UNIT[codec] / rate
            d = max(1, round(d / u)) * u
            # the grid's phase from the whole window, not one stamp rounded to a whole ms: the copy's stamps round as the original's did
            g0 = statistics.fmean(t - i * d for i, (t, *_r) in enumerate(w)) + (len(w) - 1) * d
        dn = sorted(donor, key=lambda x: x[0])
        # lo and hi are frame stamps (whole ticks): the nearest step, not the next, or a frame goes
        i1 = max(1, round((lo - g0) / d))  # the gap's first frame, in steps after the last stored one
        n_end = max(i1, round((hi - g0) / d))  # the first frame after the gap
        j0 = min(range(len(dn)), key=lambda j: abs(dn[j][0] - toff - g0 - i1 * d)) if dn else 0
        j = next((j for j in range(j0, len(dn)) if frame_sync(codec, dn[j][2])), None)
        if j is not None:
            for i, (t, _k, data, du) in enumerate(dn[j:], i1 + j - j0):
                if i >= n_end:
                    break
                g = g0 + i * d
                err = max(err, abs(g - (t - toff)))
                out.append((g, data, du if du is not None else d))
            if out and i1 + j - j0 + len(out) < n_end:
                raise ToolError("the donor's frames end before the gap does")
    if not out:
        raise ToolError("the donor has no frame that decodes alone in the gap")
    if codec == "A_EAC3" and (og := eac3_traits(pre[-1][2])) and any((tr := eac3_traits(x)) and tr[1] != og[1] for _g, x, _du in out):
        from . import mp4audio  # imports this module
        fixed = [eac3_set_dialnorm(x, og[1]) for _g, x, _du in out]
        # all or none (a run of two levels is worse than one step); Atmos (unknown whether its protection covers the header) keeps today's copy
        if None not in fixed and not mp4audio.eac3_joc(out[0][1]):
            out = [(g, x, du) for (g, _x, du), x in zip(out, fixed)]
    if err > max(d / 2, 0.001) + secs(1) + 1e-6:  # a stamp rounds by up to a tick
        raise ToolError("the donor's frames sit %.1f ms from the grid, over half a frame (%.1f ms)" % (err * 1000, d * 500))
    return out, err, d


def match_offsets(o_pk, r_pk, guess):
    """offsets (repl - orig) of the original's packets found again, byte for byte, in the replacement"""
    idx = {}
    for t, _k, h, _d in r_pk:
        idx.setdefault(h, []).append(t)
    d = []
    for t, _k, h, _d in o_pk:
        c = [x for x in idx.get(h, ()) if abs(x - t - guess) < 2.0]
        if c:
            d.append(min(c, key=lambda x: abs(x - t - guess)) - t)
    return d


# ---------------------------------------------------------------- encoding

AUDIO_ENC = {"A_AC3": "ac3", "A_EAC3": "eac3", "A_AAC": "aac", "A_DTS": "dca", "A_TRUEHD": "truehd",
             "A_OPUS": "libopus", "A_FLAC": "flac", "A_MPEG/L2": "mp2", "A_MPEG/L3": "libmp3lame",
             "A_VORBIS": "libvorbis", "A_ALAC": "alac"}
# A_MS/ACM carries a WAVEFORMATEX: its format tag names the codec
ACM_ENC = {0x160: "wmav1", 0x161: "wmav2", 0x2: "adpcm_ms", 0x11: "adpcm_ima_wav", 0x6: "pcm_alaw", 0x7: "pcm_mulaw"}
# raw PCM by (codec, bit depth): packets are plain samples, so any encode of them splices
PCM_ENC = {("A_PCM/INT/LIT", 8): "pcm_u8", ("A_PCM/INT/LIT", 16): "pcm_s16le", ("A_PCM/INT/LIT", 24): "pcm_s24le",
           ("A_PCM/INT/LIT", 32): "pcm_s32le", ("A_PCM/INT/BIG", 16): "pcm_s16be", ("A_PCM/INT/BIG", 24): "pcm_s24be",
           ("A_PCM/INT/BIG", 32): "pcm_s32be", ("A_PCM/FLOAT/IEEE", 32): "pcm_f32le",
           ("A_PCM/FLOAT/IEEE", 64): "pcm_f64le"}
LOSSLESS = {"A_TRUEHD", "A_FLAC", "A_ALAC"} | {c for c, _ in PCM_ENC}
AC3_KBPS = [32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 448, 512, 576, 640]
# the bitrates these encoders take, by codec: a measured rate goes to the nearest one
FIXED_KBPS = {"A_AC3": AC3_KBPS, "A_EAC3": AC3_KBPS,
              "A_MPEG/L2": [32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384],
              "A_MPEG/L3": [32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320]}
# the DTS core's rates up to its 1536 kbit/s ceiling: a DTS-HD MA track's measured rate (core and lossless extension) is
# beyond it, and dcaenc refuses a rate above 3840 or too low for the channels
DTS_KBPS = [32, 56, 64, 96, 112, 128, 192, 224, 256, 320, 384, 448, 512, 576, 640, 768, 960, 1024, 1152, 1280, 1344, 1408, 1472, 1536]
# MPEG-2 audio (below 32 kHz) takes other, lower rates
LSF_KBPS = [8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]
TEXT_SUBS = {"S_TEXT/UTF8": "srt", "S_TEXT/ASS": "ass"}
TEXT_NAMES = {"subrip", "ass", "ssa", "webvtt", "mov_text", "text"}
PROFILE = {66: "baseline", 77: "main", 100: "high", 110: "high10", 122: "high422", 244: "high444"}


def canon(codec):
    """the CodecID's family: A_AAC/MPEG4/LC, A_AAC/MPEG2/SBR and the other legacy ids are A_AAC"""
    return "A_AAC" if codec.startswith("A_AAC/") else codec


def acm_fmt(t):
    """the WAVEFORMATEX fields (tag, channels, rate, bytes/s, block align, bits) of an A_MS/ACM track, or None"""
    p = t.get("private") or b""
    return struct.unpack("<HHIIHH", p[:16]) if len(p) >= 16 else None


def audio_enc(t):
    """the ffmpeg encoder that makes packets for this audio track, or None"""
    c = canon(t["codec"])
    if c.startswith("A_PCM/"):
        return PCM_ENC.get((c, t.get("bits")))
    if c == "A_MS/ACM":
        return ACM_ENC.get((acm_fmt(t) or (0,))[0])
    return AUDIO_ENC.get(c)


AAC_RATES = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350]


AAC_AOTS = (1, 2, 3, 4, 17, 19, 20, 22, 23, 39, 42)  # what a real config names; anything else is not one


def asc_info(p):
    """(object type, core rate, channel configuration, SBR output rate or None) of an AudioSpecificConfig, or None"""
    n, pos = int.from_bytes(p[:12], "big"), 0
    left = 8 * len(p[:12])

    def bits(k):
        nonlocal pos
        pos += k
        if pos > left:
            raise ValueError("short")
        return (n >> (left - pos)) & ((1 << k) - 1)

    def rate():
        i = bits(4)
        return bits(24) if i == 15 else AAC_RATES[i]
    try:
        aot = bits(5)
        if aot == 31:
            aot = 32 + bits(6)
        r, ch, ext = rate(), bits(4), None
        if aot in (5, 29):  # explicit SBR (29: with PS): the core's own type follows
            ext = rate()
            aot = bits(5)
        return (aot, r, ch, ext) if aot in AAC_AOTS else None
    except (ValueError, IndexError):
        return None


def aac_core(t):
    """(core rate, SBR output rate or None) of an AAC track: its AudioSpecificConfig, else the Matroska rates"""
    a = asc_info(t.get("private") or b"")
    rate = int(t.get("rate") or 0)
    sbr = (a[3] if a else None) or (int(t["orate"]) if t.get("orate") and t["orate"] > rate else None)
    return (a[1] if a else rate), sbr


def sbr_rate(t, prof):
    """the SBR output rate of AAC track t when its header states only the core rate (implicit SBR: the AudioSpecificConfig
    has no extension, and only the probe, from `prof` its ffprobe stream, knows the decoded rate), else None"""
    core, out = aac_core(t)
    try:
        rate = int((prof or {}).get("sample_rate") or 0)
    except ValueError:
        return None
    return float(rate) if canon(t["codec"]) == "A_AAC" and not out and "HE-AAC" in str((prof or {}).get("profile")) and rate > core else None


def fixed_kbps(t):
    """the bitrates (kbit/s) this audio track's encoder takes, or None when any rate goes"""
    if t["codec"] in ("A_MPEG/L2", "A_MPEG/L3") and 0 < t.get("rate", 0) < 32000:
        return LSF_KBPS
    if t["codec"] == "A_DTS":  # dcaenc's frame must hold 132 + 1389 bits per full band channel + 72 for the LFE
        n = enc_ch(t)
        bits = 132 + 1389 * (n - 1 if n == 6 else n) + 72 * (n == 6)
        return [k for k in DTS_KBPS if k * 1000 * 512 >= bits * enc_rate(t)] or DTS_KBPS[-1:]
    return FIXED_KBPS.get(t["codec"])


# samples per packet of ffmpeg's encoders with a fixed frame; FRAME_LCM is a whole number of frames of the
# others as well (TrueHD 40 to 160, FLAC up to 16384). A frame size missed here costs one packet twice or not
# at all where two blocks of that track meet.
ENC_FRAME = {"ac3": 1536, "eac3": 1536, "aac": 1024, "dca": 512, "mp2": 1152, "libmp3lame": 1152, "libopus": 960}
FRAME_LCM = 737280
# samples ffmpeg's encoders and their decoders delay the sound by (7.1.6 on 48 and 44.1 kHz, measured by joining each
# one's packets in under a track that states no delay): a stretch cut in mid-stream has no start to trim them from
ENC_DELAY = {"ac3": 256, "eac3": 256, "aac": 1024, "dca": 512, "mp2": 481, "libmp3lame": 1105}
# ffmpeg's options for a track encoded in blocks (a long gap). An MP3 frame's data may start in the frames before it, and
# the first frames of a block pointed into the other encode's: each stands alone, as avaudio makes them
BLOCK_OPTS = {"A_MPEG/L3": ["-reservoir", "0"]}


def enc_rate(t) -> int:
    """the sample rate an encode of audio track t runs at: an AAC track's core (its SBR doubles it on the way out),
    a DTS track's core (the extensions above it are not made): the rate itself up to 48 kHz, half of 88.2 and 96 kHz, a quarter above"""
    rate = int(t.get("rate") or 0)
    if canon(t["codec"]) == "A_AAC":
        return aac_core(t)[0] or rate
    return rate // 4 if t["codec"] == "A_DTS" and rate > 96000 else rate // 2 if t["codec"] == "A_DTS" and rate > 48000 else rate


FLOAT_ENC = ("ac3", "eac3", "aac", "libopus", "libmp3lame", "libvorbis", "wmav1", "wmav2", "pcm_f32le", "pcm_f64le")  # take float samples


def int_enc(t) -> bool:
    """the encode of track t takes integer samples (by encoder, so A_AAC/MPEG4/LC counts as A_AAC)"""
    return audio_enc(t) not in FLOAT_ENC


def enc_ch(t) -> int:
    """the channels an encode makes: AC-3, E-AC-3 and DTS cores take 5.1 at most (a 7.1 original gets its 5.1 in the
    independent substream; the encoders write no dependent substream or extension)"""
    return min(t["ch"], 6) if t["codec"] in ("A_AC3", "A_EAC3", "A_DTS") else t["ch"]


def eac3_traits(data):
    """(bit/s, dialnorm in dB) of the independent E-AC-3 frame (bsid 11 to 16) the packet `data` opens with, or None: a receiver
    plays a frame of another dialnorm at another loudness (the decoder in ffmpeg ignores it), and a frame of another size is no
    continuation. An AC-3 core (bsid 10 or less, as on a Blu-ray 7.1) has other fields: None, the encode keeps its old options"""
    try:
        f = audunits.unlace(data, getattr(data, "lace", 0))[0]
    except (ValueError, IndexError):
        f = b""
    f = audunits.split("A_EAC3", f)[0] if f[:2] == b"\x0b\x77" else b""
    if len(f) < 7 or not 11 <= f[5] >> 3 <= 16 or f[2] >> 6 or f[4] >> 6 == 3:
        return None
    return int(len(f) * 8 * (48000, 44100, 32000)[f[4] >> 6] / (256 * (1, 2, 3, 6)[f[4] >> 4 & 3])), -(f[5] << 2 & 28 | f[6] >> 6 or 31)


def eac3_opts(data):
    """ffmpeg's options that make E-AC-3 frames of the size and dialnorm of the independent frame of packet `data`"""
    tr = eac3_traits(data)
    return ["-b:a", str(tr[0]), "-dialnorm", str(tr[1])] if tr else []


def eac3_own(n, nxt, pre):
    """eac3_opts of track n's own frames: its first packet from the cluster after the gap (nxt, or None), else, when that
    cluster holds none of the track, its last before it (pre() lists the packets there)"""
    p = next((x[3] for x in nxt[3] if x[0] == n), None) if nxt else None
    return eac3_opts(p) if p is not None else eac3_opts((pre()[-1:] or [(0, 0, b"")])[0][2])


def _crc16_ac3(b):
    c = 0
    for x in b:
        c ^= x << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x8005 if c & 0x8000 else c << 1) & 0xFFFF
    return c


@functools.lru_cache(maxsize=64)
def _dn_crc(n, x5, x6):
    """what changes in the closing CRC of an n-byte E-AC-3 frame when bytes 5 and 6 change by x5, x6 (the CRC is linear)"""
    d = bytearray(n - 4)
    d[3], d[4] = x5, x6
    return _crc16_ac3(d)


def eac3_set_dialnorm(data, dn):
    """the E-AC-3 packet `data` with the dialnorm of each of its frames set to dn dB, or None when it cannot be told that the
    result is right: a laced block, a dual mono frame (a second dialnorm), or frames that do not tile the packet"""
    if getattr(data, "lace", 0):
        return None
    out = []
    for f in audunits.split("A_EAC3", data):
        if len(f) < 9 or f[:2] != b"\x0b\x77" or audunits._eac3_size(f, 0) != len(f) or not 11 <= f[5] >> 3 <= 16 or not f[4] >> 1 & 7:
            return None
        b = bytearray(f)
        b[5], b[6] = b[5] & 0xF8 | -dn >> 2, b[6] & 0x3F | (-dn & 3) << 6
        b[-2:] = (int.from_bytes(f[-2:], "big") ^ _dn_crc(len(f), b[5] ^ f[5], b[6] ^ f[6])).to_bytes(2, "big")
        out.append(bytes(b))
    return b"".join(out)


def aud_rate_opts(t, own, opts, bps):
    """the options that set the rate of the encode of audio track t (opts: its CodecPrivate options, bps: the original's mean rate):
    the original's own (E-AC-3: eac3_own) or, without them, the rate nearest bps"""
    cmd = list(own)
    if t["codec"] not in LOSSLESS and "-q:a" not in opts and "-b:a" not in opts and not own:
        if fixed_kbps(t):
            bps = min(fixed_kbps(t), key=lambda k: abs(k * 1000 - bps)) * 1000
        cmd += ["-b:a", str(int(bps))]
    return cmd + opts


def aux_step_ms(t) -> int:
    """The milliseconds between the times an encode of audio track t may start so that its packets get the
    times of an encode that started at the first of them: whole encoder frames, and whole milliseconds (the
    times ffmpeg writes, each rounded on its own)."""
    rate = enc_rate(t)
    if rate <= 0:
        return 1
    n = math.lcm(ENC_FRAME.get(audio_enc(t), FRAME_LCM), rate // math.gcd(rate, 1000))
    return n * 1000 // rate


def private_key(t, p):
    """what a decoder takes from CodecPrivate p of audio track t, comparable across encoders; None when the codec
    needs none. The rebuilt packets sit under the ORIGINAL's CodecPrivate, so an encode only splices when its own
    gives the same key."""
    c = canon(t["codec"])
    try:
        if c == "A_AAC":
            a = asc_info(p)
            return a and (a[0], a[1], a[2])
        if c == "A_VORBIS":  # three Xiph-laced headers: only the setup (codebooks, floors, modes) matters
            n1 = n2 = 0
            q = 1
            while p[q] == 255:
                n1, q = n1 + 255, q + 1
            n1, q = n1 + p[q], q + 1
            while p[q] == 255:
                n2, q = n2 + 255, q + 1
            n2, q = n2 + p[q], q + 1
            return p[q + n1 + n2:] if p[0] == 2 else None
        if c == "A_OPUS":  # channels and the stream mapping; family 0 is one stream (coupled when stereo)
            ch, fam = p[9], p[18] if len(p) > 18 else 0
            return (ch,) + (tuple(p[19:19 + 2 + ch]) if fam else (1, ch - 1) + tuple(range(ch)))
        if c == "A_ALAC":  # frame length, bit depth, rice parameters, channels, max run: not the rate, size and bit rate fields
            q = p[12:] if p[4:8] == b"alac" else p
            return q[:4] + q[5:12]
        if c == "A_MS/ACM":
            return p[:8] + p[12:]  # all but the average bytes per second
    except IndexError:
        return None
    return None


_PROBED: dict = {}
PROBE_RECHECK_S = 60.0  # a probe the machine failed (a timeout, a full disk, a tool that died) is run again after this


def _probed(key):
    """the kept answer of an encoder probe; None when there is none, or the machine failed it PROBE_RECHECK_S ago"""
    hit = _PROBED.get(key)
    return None if hit is None or (len(hit) > 2 and time.monotonic() - hit[2] >= PROBE_RECHECK_S) else hit[:2]


def _probe_failed(key, why, broke):
    """(None, why) of a probe, kept: for good when the format is why, PROBE_RECHECK_S when a run broke (it says
    nothing of the format, and kept for good every file with this audio was "not rebuildable" until the restart)"""
    _PROBED[key] = (None, why) + ((time.monotonic(),) if broke else ())
    return _PROBED[key][:2]


def flac_bits(t) -> int:
    """bits per sample of FLAC track t: its BitDepth, else the STREAMINFO in its CodecPrivate ("fLaC", a block header, then
    the 5 bits that follow the 3 channel bits), else 16"""
    p = t.get("private") or b""
    return t.get("bits") or (((p[20] & 1) << 4 | p[21] >> 4) + 1 if len(p) > 21 and p[:4] == b"fLaC" else 16)


def enc_lead(t, so):
    """seconds the donor seek of an encode for audio track t moves on, so its sound lands where the original's does: the
    encoder's own delay, less what `so` (the original's negative container start, which muxers write as the delay
    of the track's own encode) already moved it"""
    return -enc_pad(t) if enc_pad(t) else ENC_DELAY.get(audio_enc(t), 0) / enc_rate(t) + min(so, 0.0)


def enc_pad(t):
    """seconds an Opus encode is started early and its packets moved back by: ffmpeg's first packet of an encode starts a
    little after its time 0 and the 20 ms packet before it is not written, which left a hole and lost a packet at seam A.
    The encoder's own 6.5 ms then falls where the content has to move to, so nothing else is added"""
    return ENC_FRAME["libopus"] / 48000 if audio_enc(t) == "libopus" else 0.0


def flac_block(t):
    """largest block size (samples) in the STREAMINFO of FLAC track t's CodecPrivate, 0 when it has none: a frame
    above it stops the decoder ("blocksize 4608 > 4096"), and ffmpeg's encoder writes 4608 at 48 kHz"""
    p = t.get("private") or b""
    return int.from_bytes(p[10:12], "big") if len(p) > 11 and p[:4] == b"fLaC" else 0


def enc_opts(t, run_=None):
    """(ffmpeg options after -c:a/-ar/-ac that make audio track t decode under t's own CodecPrivate, why not): a
    one second tone is encoded with each candidate setting and the CodecPrivate it writes compared with ours. ([], None)
    for a codec that has none to match."""
    enc = audio_enc(t)
    want = private_key(t, t.get("private") or b"")
    if enc is None:
        return None, "no encoder for audio %s" % ("%s/%s" % (t["codec"], t.get("bits")) if t["codec"].startswith("A_PCM/") else t["codec"])
    if fdk_profile(t):  # SBR/PS: fdkaac makes real HE-AAC, or nothing (an LC core in its place errors at the switch back)
        info, why = fdk_info(t, run_)
        return ([], None) if info else (None, why)
    c = canon(t["codec"])
    base = {"A_AAC": ["-profile:a", "aac_low"], "A_ALAC": ["-sample_fmt", "s32p" if (t.get("bits") or 16) > 16 else "s16p"],
            # under -strict -2 flac writes 32-bit frames from float input: other than the track's depth they stop the decoder
            # ("switching bps mid-stream")
            "A_FLAC": (["-sample_fmt", "s32", "-bits_per_raw_sample", str(flac_bits(t))] if flac_bits(t) > 16 else
                       ["-sample_fmt", "s16"]) + (["-frame_size", str(flac_block(t))] if flac_block(t) else [])}.get(c, [])
    if c == "A_MS/ACM" and acm_fmt(t):
        f = acm_fmt(t)
        base = ["-b:a", str(f[3] * 8)] if enc.startswith("wma") else ["-block_size", str(f[4])] if enc.startswith("adpcm") else []
    if want is None:
        return base, None
    cands = [base + ["-q:a", str(q)] for q in (3, 4, 5, 2, 6, 1, 7, 0, 8, -1, 9, 10)] if c == "A_VORBIS" else [base]
    key = (c, enc_rate(t), enc_ch(t), t.get("bits"), t.get("private"))
    if hit := _probed(key):
        return hit
    why, broke = "no %s setting writes the CodecPrivate this track has" % enc, False
    for opts in cands:
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "p.mkv")
            try:
                (run_ or run)(["nice", "-n", "19", "ffmpeg", "-nostdin", "-v", "error", "-y", "-threads", "1", "-f", "lavfi", "-i",
                               "sine=frequency=440:sample_rate=%d:duration=1" % enc_rate(t), "-vn", "-strict", "-2", "-c:a", enc,
                               "-ar", str(enc_rate(t)), "-ac", str(enc_ch(t)), *opts, "-f", "matroska", out], timeout=60)
                m = MkvLayout(out)
                try:
                    got = private_key(t, next(iter(m.tracks.values())).get("private") or b"")
                finally:
                    m.f.close()
            except (ToolError, OSError, ValueError, StopIteration) as e:
                why, broke = "ffmpeg cannot make %s here (%s)" % (enc, str(e)[-120:].replace("\n", " ")), True
                continue
        if got == want:
            _PROBED[key] = (opts, None)
            return _PROBED[key]
    return _probe_failed(key, why, broke)


FDK_LAYOUT = {1: "mono", 2: "stereo", 3: "3.0", 4: "4.0", 5: "5.0", 6: "5.1"}  # the layouts fdkaac maps from a WAV's mask


def fdk_profile(t):
    """fdkaac's -p (5 SBR, 29 SBR+PS) for an AAC track whose original has an SBR/PS extension, else None"""
    p = t.get("private") or b""
    if canon(t["codec"]) != "A_AAC" or not aac_core(t)[1]:
        return None
    a = asc_info(p)
    return 29 if (p and p[0] >> 3 == 29) or (a and a[2] == 1 and t["ch"] == 2) else 5


def adts_frames(b):
    """[(raw frame, (object type, rate, channel configuration))] of an ADTS stream; ValueError when it is not one"""
    out, i = [], 0
    while i + 7 <= len(b):
        if b[i] != 0xFF or b[i + 1] & 0xF0 != 0xF0:
            raise ValueError("lost ADTS sync at %d" % i)
        sfi, n = (b[i + 2] >> 2) & 15, ((b[i + 3] & 3) << 11) | (b[i + 4] << 3) | (b[i + 5] >> 5)
        hdr = 7 if b[i + 1] & 1 else 9
        if sfi >= len(AAC_RATES) or n < hdr or i + n > len(b):
            break  # a cut last frame is dropped
        out.append((bytes(b[i + hdr:i + n]), ((b[i + 2] >> 6) + 1, AAC_RATES[sfi], ((b[i + 2] & 1) << 2) | (b[i + 3] >> 6))))
        i += n
    return out


def fdk_wav_cmd(src, idx, ss, dur, t, wav, af=None):
    """ffmpeg's command that decodes `dur` s of stream idx from `ss` to the WAV fdkaac takes: the SBR output rate, 16 bit,
    the standard layout of that many channels; `af` (donor_filter) runs before the layout is set"""
    return ["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", "%.6f" % ss, "-t", "%.6f" % dur, "-i", src, "-strict", "-2",
            "-map", "0:a:%d" % idx, "-vn", "-sn", "-ar", str(aac_core(t)[1]), "-ac", str(t["ch"]),
            "-af", (af + "," if af else "") + "aformat=channel_layouts=%s" % FDK_LAYOUT[t["ch"]], "-c:a", "pcm_s16le", "-f", "wav", wav]


def fdk_ms(k, core):
    """whole milliseconds at which frame k of 1024 samples at `core` Hz starts (round half up: block encodes shifted by whole
    frames agree)"""
    return (2 * k * 1024 * 1000 + core) // (2 * core)


def aac_mkv(path, t, frames):
    """a one-track Matroska file of AAC `frames` [(ms, data)] under track t's own CodecPrivate: what a player decodes them with"""
    if not t.get("private"):
        raise ToolError("no CodecPrivate to decode the frames under")
    trk = (element(TRACKNUMBER, uint(1)) + element(0x73C5, uint(1)) + element(TRACKTYPE, uint(2)) + element(CODECID, b"A_AAC")
           + element(CODECPRIVATE, t["private"])
           + element(AUDIO, element(SAMPFREQ, struct.pack(">d", float(t["rate"]))) + element(CHANNELS, uint(t["ch"]))))
    seg = (element(INFO, element(TSCALE, uint(1000000))) + element(TRACKS, element(TRACKENTRY, trk))
           + cluster_bytes(0, [block_bytes(1, ms, True, d) for ms, d in frames]))
    with open(path, "wb") as f:
        f.write(element(EBML_HDR, element(0x4282, b"matroska")) + enc_id(SEGMENT) + enc_size(len(seg), 8) + seg)


def fdk_info(t, run_=None):
    """(fdkaac settings for AAC track t with an SBR/PS extension, why not): {"profile", "delay_ms"}. A one second WAV with a click
    on each channel at its own time goes through fdkaac and ffmpeg's decoder: the ADTS must name the original's
    object type, core rate and channels (what the rebuilt packets sit under), every click must come back on its own
    channel, and the encoder-plus-decoder delay it shows is what the packets' times are moved by. ADTS carries no
    AudioSpecificConfig, so there is no signalling mode to pick: fdkaac's -S is its progress output."""
    prof = fdk_profile(t)
    if prof is None:
        return None, None
    key = ("fdk", prof, aac_core(t), t["ch"], t.get("private"))
    if hit := _probed(key):
        return hit
    r_ = run_ or audio_run
    ch, orate = t["ch"], aac_core(t)[1]
    want = private_key(t, t.get("private") or b"")

    def fail(why, broke=False):
        return _probe_failed(key, why, broke)
    if not shutil.which("fdkaac"):
        return fail("HE-AAC needs fdkaac, which is not installed")
    if ch not in FDK_LAYOUT or not orate:
        return fail("HE-AAC with %d channels: no fdkaac layout" % ch)
    if orate > 48000:
        return fail("HE-AAC at %d Hz output: no clean join" % orate)  # an output rate above 48 kHz does not join cleanly
    expr = "|".join("eq(n,%d)*20000" % (orate * (c + 1) // 10) for c in range(ch))
    with tempfile.TemporaryDirectory() as d:
        wav, aac, pcm = (os.path.join(d, x) for x in ("p.wav", "p.aac", "p.pcm"))
        try:
            r_(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                "aevalsrc=exprs='%s':s=%d:d=1.5:c=%s" % (expr, orate, FDK_LAYOUT[ch]), "-map", "0:a:0", "-vn", "-c:a", "pcm_s16le",
                "-f", "wav", wav], timeout=60)
            _bounded(fdk_cmd(prof, min(max(24000 * ch, 32000), 192000), wav, aac), "fdkaac", 60, True)
            fr = adts_frames(open(aac, "rb").read())
            mk = os.path.join(d, "p.mkv")  # decoded as a player does: from Matroska, under the original's own CodecPrivate
            aac_mkv(mk, t, [(fdk_ms(k, aac_core(t)[0]), f) for k, (f, _k) in enumerate(fr)])
            # async=1:first_pts=0 puts back whatever the decoder leaves out at the start (the first frames), so an index is a time
            r_(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", mk, "-map", "0:a:0", "-vn", "-af", "aresample=async=1:first_pts=0",
                "-c:a", "pcm_s16le", "-ar", str(orate), "-f", "s16le", pcm], timeout=60)
            a = array("h")
            a.frombytes(open(pcm, "rb").read())
        except (ToolError, OSError, ValueError) as e:
            return fail("fdkaac cannot encode here (%s)" % str(e)[-120:].replace("\n", " "), True)
    if not fr or want is None or fr[0][1] != want:
        return fail("fdkaac writes %s, the track has %s" % (fr[0][1] if fr else None, want))
    ent = len(a) // ch
    pos = [max(range(c, ch * ent, ch), key=lambda i: abs(a[i])) // ch for c in range(ch)]
    dl = [p - orate * (c + 1) // 10 for c, p in enumerate(pos)]
    lfe = 3 if ch == 6 else -1  # a 120 Hz channel smears its click
    if any(abs(x - dl[0]) > orate // 200 for c, x in enumerate(dl) if c != lfe) or not 0 <= dl[0] < orate // 4:
        return fail("fdkaac's channels do not come back where they went in (delays %s samples)" % dl)
    _PROBED[key] = ({"profile": prof, "delay_ms": round(dl[0] * 1000 / orate), "delay_s": dl[0] / orate}, None)
    return _PROBED[key]


def fdk_encode(t, src, idx, ss, dur, bps, tmpdir, af=None):
    """[(seconds, frame, seconds long)] of `dur` s of stream idx from `ss` encoded as HE-AAC track t, each packet at the time
    its content plays at (the encoder's and the decoder's delay taken off); whole milliseconds, as ffmpeg writes them, so
    the block encodes of a long gap agree on a packet's time"""
    info, why = fdk_info(t)
    if why or info is None:
        raise ToolError(why or "no fdkaac settings")
    wav, aac = os.path.join(tmpdir, "f.wav"), os.path.join(tmpdir, "f.aac")
    core, ch = aac_core(t)[0], t["ch"]
    # packets stay on the original's frame grid: the delay is taken off in whole frames, and the part of a frame left is
    # taken off the audio instead (what fdkaac is given starts that much later), so the content still plays at its own time
    d = info.get("delay_s", info["delay_ms"] / 1000)
    n = round(d * core / 1024)
    ss = max(0.0, ss + d - n * 1024 / core)
    audio_run(fdk_wav_cmd(src, idx, ss, dur, t, wav, af), timeout=AUDIO_TIMEOUT_S[0] + AUDIO_TIMEOUT_S[1] * dur)
    # an HE-AAC rate the encoder takes: about the original's, within what a layout can carry
    bps = int(min(max(bps, 16000 * ch), 80000 * ch)) if bps else 24000 * ch
    for vbr in (False, True):  # a bitrate the layout does not take: the encoder's own VBR level
        r = _bounded(fdk_cmd(info["profile"], bps, wav, aac, vbr), "fdkaac", AUDIO_TIMEOUT_S[0] + AUDIO_TIMEOUT_S[1] * dur, False)
        if not r.returncode:
            break
    else:
        raise ToolError("fdkaac failed: %s" % err_text(r.stderr, 150))
    out = []
    for k, (data, _key) in enumerate(adts_frames(open(aac, "rb").read())):
        out.append(((fdk_ms(k - n, core)) / 1000, data, 1024 / core))
    return out


SEAM_CAP_S = 3.0   # the encoded stretch runs at most this far past B to reach a frame the original decodes cleanly from
# shortcut: after a seek into those seconds the sound starts only at the join; try other encode starts there if that is heard
SEAM_CAP_LACED_S = 12.0  # only each block's first frame can be the join: 8.3 s was the longest of 40 places (job 4335)
SEAM_PRE_S = 1.0   # the encoded audio before such a frame that a decode is given
SEAM_WIN = 24      # original frames after it that a decode is given (about a second)
SEAM_SHIFT = 8     # frames the second history of a candidate lies before the first


def aac_pcm(t, frames, tmpdir):
    """(s16 PCM at the SBR output rate, ffmpeg's error lines) of `frames` [(seconds, data)] decoded as a player does: one fresh
    decoder, from Matroska, under track t's own CodecPrivate; bounded like every audio run"""
    mk, pcm = os.path.join(tmpdir, "s.mkv"), os.path.join(tmpdir, "s.pcm")
    aac_mkv(mk, t, [(round((s - frames[0][0]) * 1000), d) for s, d in frames])
    # measured only (never muxed), up to ~200 decodes per track at plan time: unlocked like envelope
    r = audio_read(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", mk, "-map", "0:a:0", "-vn", "-c:a", "pcm_s16le", "-f", "s16le", pcm],
                   timeout=AUDIO_TIMEOUT_S[0] + 30, check=False)
    a = array("h")
    if os.path.exists(pcm):
        a.frombytes(open(pcm, "rb").read())
    errs = err_lines(r.stderr)
    return a, errs + (["exit %d" % r.returncode] if r.returncode else [])


def pcm_agrees(a, b, fl, last=None, skip=6, tol=0.05):
    """whether two decodes ending in the same frames (fl samples each) agree from their skip-th frame on, to tol of the
    frame's rms (and a few steps of rounding): two decoders that started from other histories agree only where
    their state no longer matters; only the last `last` frames are compared (the rest were not the same frames)"""
    n = min(len(a), len(b)) // fl
    n = min(n, last or n)
    if n - skip < 4:
        return False
    a, b = a[len(a) - n * fl:], b[len(b) - n * fl:]
    for f in range(skip, n):
        x, y = a[f * fl:(f + 1) * fl], b[f * fl:(f + 1) * fl]
        if sum((u - v) ** 2 for u, v in zip(x, y)) > tol * tol * sum(v * v for v in y) + 16 * fl:
            return False
    return True


def fdk_seam(t, enc, orig, tmpdir, cap=SEAM_CAP_S):
    """(k, why): the original's frames from B on, `orig` [(seconds, data)], of which the first k must be replaced by encoded
    frames (`enc`, [(seconds, data)] reaching back before B and `cap` seconds past it) so that the rest decode clean.
    fdkaac's SBR header need not be the original's; the original's frames then decode against fdkaac's envelopes until
    its next SBR header resets them (ffmpeg: env_facs_q 255 is invalid). A frame j qualifies when the original from j on
    decodes with no error and to the same samples after two other histories (the encoded frames before it, and the same
    number of them SEAM_SHIFT frames earlier): its decode no longer depends on what came before. None when no frame
    within `cap` seconds of B does."""
    core, orate = aac_core(t)
    fl = t["ch"] * 1024 * orate // core
    bad = {"errors": 0, "differs": 0}
    first, trail = "", ""
    for j, (sj, _d) in enumerate(orig):
        if sj - orig[0][0] > cap or len(orig) - j < SEAM_WIN // 2:
            break
        pre = [i for i, f in enumerate(enc) if sj - SEAM_PRE_S <= f[0] < sj - 0.002]
        if len(pre) < 4 or pre[0] < SEAM_SHIFT:
            return None, "no encoded audio before %.2f s to decode the seam against" % sj
        win = orig[j:j + SEAM_WIN]
        a, e1 = aac_pcm(t, [enc[i] for i in pre] + win, tmpdir)
        if e1:
            bad["errors"] += 1
            first = first or str(e1[0])[:80]
            trail += "E"
            continue
        b, e2 = aac_pcm(t, [enc[i - SEAM_SHIFT] for i in pre] + win, tmpdir)
        if not e2 and pcm_agrees(a, b, fl, sum(d[0] + 1 if getattr(d, "lace", 0) else 1 for _s, d in win)):
            return j, None
        trail += "D" if not e2 else "e"
        bad["differs" if not e2 else "errors"] += 1
        first = first or str((e2 or ["other samples"])[0])[:80]
    return None, "the original's audio does not decode clean after the encoded stretch within %.0f s of B (%d frames with errors, %d with other samples; first: %s; per frame %s)" % (
        cap, bad["errors"], bad["differs"], first, trail)


HEAD_MAX_FRAMES = 64  # seam A moves at most this many frames before the gap


def block_end(sec, data, f):
    """when the last frame of an audio block at `sec` ends, f seconds a frame: a laced block holds data[0] + 1 of them, and
    whole ticks per frame are up to 4 ms off over eight"""
    return sec + (data[0] + 1 if getattr(data, "lace", 0) else 1) * f


def head_reach(fr, lo, f, have, free):
    """(kmax, M): how many of the blocks fr [(tick, seconds, data, cluster start, cluster end)] before a gap at `lo` s the
    encode may take over, none from a cluster before byte `free` (another rebuilt stretch's), and how many whole frames of
    f s, so that it stays on the original's grid, it starts before the gap: no more than the `have` s the replacement has"""
    if have < 0:
        raise ToolError("the encoded audio would start before the replacement does")
    kmax = min(HEAD_MAX_FRAMES, len(fr) - 4, sum(x[3] >= free for x in fr))
    return kmax, min(round((lo - fr[-max(kmax, 1)][1]) / f) + 8, max(0, int(have / f - 0.5)))


def head_run(fr, enc, cut, f):
    """the frames [(seconds, data)] around a join at `cut` s for the decoder: the original's blocks fr before it, then the
    encode's; None when there are too few, or a hole at the join"""
    pre = [(x[1], x[2]) for x in fr if x[1] < cut - 0.002][-int(1.3 / f):]
    run = [e for e in enc if e[0] >= cut - 0.002][:int(1.0 / f) + 1]
    return pre + run if len(pre) >= 4 and len(run) >= 4 and run[0][0] < cut + f / 2 else None


def head_search(trial, kmax=HEAD_MAX_FRAMES):
    """(k, why): the first k in 0..kmax for which trial(k) (the decoder's error lines when the encode takes over the last k
    original frames before the gap) is empty. The decoder keeps the original's SBR header and parses our header-less frames
    with its tables (env_facs_q 255) until one of ours carries a header: a run that starts on such a frame decodes clean."""
    first = ""
    for k in range(kmax + 1):
        errs = trial(k)
        if not errs:
            return k, None
        first = first or str(errs[0])[:100]
    return None, "HE-AAC seam A: no start within %d frames before the gap decodes clean (first: %s)" % (kmax, first)


def audio_blocker(t):
    """why a lost stretch of audio track t cannot be made again, or None"""
    if t["codec"] == "A_TRUEHD":
        try:
            thd_guard(t)
        except ToolError as e:
            return str(e)
    return enc_opts(t)[1]


_GPU_OPEN: dict = {}  # (encoder, pix_fmt) -> (monotonic time, opened)
GPU_OPEN_RECHECK_S = 60.0  # the GPU is shared (Plex transcodes on it too): look again this often


def gpu_opens(enc, pix_fmt, run=None, now=time.monotonic) -> bool:
    """Whether ffmpeg opens GPU encoder enc on a tiny picture of pix_fmt (livestitch.pick_encoder's test,
    at the file's own picture format), remembered GPU_OPEN_RECHECK_S."""
    if not enc.endswith("_qsv"):
        return False  # no other encoder is ever opened: a graphics card in the host belongs to other work
    k = (enc, pix_fmt)
    hit = _GPU_OPEN.get(k)
    if hit is None or now() - hit[0] >= GPU_OPEN_RECHECK_S:
        # QSV: frames uploaded in that format, as the GPU-frames rebuild feeds them; with system-memory frames
        # ffmpeg converts an unsupported format to nv12 and the open passes (lab 2320: h264_qsv "took" p010le)
        fmt = ["-vf", "format=%s,hwupload,hwmap=derive_device=qsv,format=qsv" % qsv_pix_fmt(pix_fmt)]
        try:
            ok = (run or subprocess.run)(["ffmpeg", "-nostdin", "-v", "error"] + qsv_device_args(True) + [
                "-f", "lavfi", "-i", "color=s=256x144:d=0.2", *fmt, "-c:v", enc, "-f", "null", "-"],
                capture_output=True, timeout=30).returncode == 0
        except (OSError, subprocess.SubprocessError) as e:
            if isinstance(e, NoIntelChip):
                chip_alert(e)
            ok = False
        hit = _GPU_OPEN[k] = (now(), ok)
    return hit[1]


def _off_why() -> str:
    """what the closed GPU door is said to be: the missing built-in chip when that is it, else the CPU rule"""
    if qsv_on():
        try:
            intel_node()
        except NoIntelChip as e:
            chip_alert(e)
            return str(e)
    return CPU_OFF


def _mkv_gpu_blocker(vt):
    """With CPU encodes off: why no GPU encoder opens with this MKV (or MP4) video track's bit depth and chroma
    (Hi10P has none: h264_qsv is 8-bit), or None. AV1 reads them from the av1C's sequence
    header; one that is not there is read off the key frame by av1_blockers."""
    if vt["codec"] == "V_AV1":
        try:
            cp = vt["private"] or b""
            seq = next((p for t, _o, p in split_obus(cp[4:] if cp[:1] == b"\x81" else b"") if t == 1), None)
        except ValueError:
            return None
        f = av1_seq_fields(seq) if seq else {"stop": "no sequence header"}
        if f.get("stop"):
            return None
        pf = av1_pix_fmt(f)
        if not av1_gpu_encs(pf):
            return "no GPU encoder opens av1 %s (%s)" % (pf, _off_why())
        return None
    if vt["codec"] == "V_MPEG2":  # Quick Sync's mpeg2_qsv only (4:2:0, which mpeg2.blockers has checked)
        return None if qsv_on() and gpu_opens("mpeg2_qsv", "yuv420p") else "no GPU encoder opens mpeg2 yuv420p (%s)" % _off_why()
    if vt["codec"] == "V_VP9":
        return None  # vp9_blockers reads the key frame's depth and chroma
    avc = vt["codec"] == "V_MPEG4/ISO/AVC"
    nals = parse_cp(vt["codec"], vt["private"] or b"")["nals"]
    sps = next((n for n in nals if n and ((n[0] & 0x1F) == 7 if avc else (n[0] >> 1) & 0x3F == 33)), None)
    if sps is None:
        return "no SPS in the codec private data"
    if avc:
        i = h264_sps_info(sps)
        chroma, depth = i.get("chroma", 1), i.get("bit_depth", 8)
    else:
        f = hevc_sps_fields(sps)
        chroma, depth = f["chroma_format_idc"], f["bit_depth_luma"]
    pf = "yuv4%sp%s" % ({1: "20", 2: "22", 3: "44"}.get(chroma, "20"), "" if depth == 8 else "%dle" % depth)
    fam = "h264" if avc else "hevc"
    encs = [fam + "_qsv"] if qsv_on() else []
    if any(gpu_opens(e, pf) for e in encs):
        return None
    return "no GPU encoder opens %s %s (%s)" % (fam, pf, _off_why())


VC1_WHY = "VC-1 has no encoder (no GPU one, none in ffmpeg): a lost stretch cannot be rebuilt, it needs a replacement release"
_VC1_TAGS = (b"WVC1", b"WMV3", b"WMVA", b"VC-1")
_ASF_GUID = bytes.fromhex("3026b2758e66cf11")


def _vc1(why):
    """The gate's own words for VC-1 (Matroska VFW, AVI or MP4 tag) in place of a bare codec name."""
    if why and re.search(r"video codec (avi:(WVC1|WMV3|WMVA)|mp4:vc-1)", why, re.I):
        return VC1_WHY
    return why


def rebuild_blockers(path, walk=True, middle=True):
    """Why a live rebuild could not fill a lost stretch of this file, or None when it can: the
    offload keeps such a file local. `middle=False`: a stub, zeros between its head and tail."""
    from . import avistitch, mp4stitch
    try:
        if mp4stitch.is_mp4(path):
            return _vc1(mp4stitch.blockers(path) if cpu_encode() else mp4stitch.blockers(path, gpu=True))
        if avistitch.is_avi(path):
            return _vc1(avistitch.blockers(path)) or (
                None if cpu_encode() else "MPEG-4 ASP has no GPU encoder (%s)" % CPU_OFF)
    except OSError as e:
        return "unreadable (%s)" % type(e).__name__
    try:
        m = MkvLayout(path)
    except Exception as e:  # noqa: BLE001  # mp4, avi, damaged: none of them can be rebuilt
        try:
            with _open_ro(path)[0] as f:
                if f.read(8) == _ASF_GUID:
                    return "ASF/WMV (VC-1 or older WMV): " + VC1_WHY
        except OSError as oe:
            return "unreadable (%s)" % type(oe).__name__
        return "not Matroska stitch can read (%s)" % (str(e)[:80] or type(e).__name__)
    try:
        tr = list(m.tracks.values())
        vt = [t for t in tr if t["type"] == 1]
        if not vt:
            return "0 video tracks"
        if vt[0]["codec"] == "V_MS/VFW/FOURCC" and vt[0]["private"][16:20].upper() in _VC1_TAGS:
            return VC1_WHY
        if vt[0]["codec"] not in ("V_MPEG4/ISO/AVC", "V_MPEGH/ISO/HEVC", "V_AV1", "V_MPEG2", "V_VP9"):
            return "video codec %s" % vt[0]["codec"]
        if vt[0]["codec"] == "V_MPEG2":  # no software path: the GPU's encoder or nothing, whatever TIERING_CPU_ENCODE says
            from . import mpeg2
            if why := mpeg2.blockers(vt[0]) or _mkv_gpu_blocker(vt[0]):
                return why
        for x in vt[1:]:  # each further video track is encoded like the first, on the GPU
            if x["codec"] not in ("V_MPEG4/ISO/AVC", "V_MPEGH/ISO/HEVC"):
                return "video codec %s on video track %d" % (x["codec"], x["number"])
        other = sorted({t["type"] for t in tr if t["type"] not in (1, 2, 17)})
        if other:
            return "track type %s" % ",".join(map(str, other))
        audio = sorted({why for t in tr if t["type"] == 2 and (why := audio_blocker(t))})
        if audio:
            return "; ".join(audio)
        if (end := m.sound_end_s()) is not None and m.duration > 0 and end < m.duration * m.scale / NS * SOUND_MIN_FRAC:
            return f"first sound track ends at {end:.0f} s of {m.duration * m.scale / NS:.0f} s"
        if len(m.vcues()) < 2:  # a stretch needs a cue on each side; seam_cut punches the whole middle below two
            return "fewer than 2 video cues"
        # a rebuild needs a video cue on each side of the lost stretch; an index that stops early leaves the rest unrebuildable
        for x in vt:
            if why := dv_blocker(x["codec"], x["dv"], base_colour(x), carry=True):
                return why
            if not cpu_encode() and (why := _mkv_gpu_blocker(x)):
                return why
        if any((x["dv"] or (0,))[0] == 7 for x in vt[1:]):
            return "Dolby Vision profile 7 on a further video track"
        # the checks below sample the file by its cue list: walk an index that stops early first (keep_cues keeps it)
        walk_err = ""
        gap, at, last, dur = cue_hole_kept(m)
        if gap > CUE_HOLE_MAX_S and len(vt) == 1 and not isinstance(path, RangeFile):  # (fetches all of it) the walk finds the first video track's cues only; extra_video needs each track's
            if not walk:  # the format watch runs on the runner's main pass: a short index is no format, asked again later
                return "unreadable (index stops early, not walked)"
            try:
                from . import substitute
                m.walk_cues(substitute.STOP.is_set)
                gap, at, last, dur = cue_hole_kept(m)  # also when nothing new: the walk may only have shortened the duration
            except (Unsupported, OSError) as e:
                if isinstance(e, OSError) or substitute.STOP.is_set():  # temporary, not a final refusal
                    return "unreadable (%s)" % type(e).__name__
                walk_err = str(e)
        if gap > CUE_HOLE_MAX_S:
            return (f"video cues stop at {last:.0f} s of {dur:.0f} s" if at == last and dur > 0 and gap == dur - last
                    else f"video cue gap of {gap:.0f} s at {at:.0f} s") + (f" (cluster walk failed: {walk_err})" if walk_err else "")
        if walk:  # lost_blocker asks this again with the real cut, but only after the whole qualify; a file's state, no format (walk=False)
            cues = m.vcues()
            try:
                MkvLayout(path, hole=(cues[len(cues) // 2][1], cues[-1][1])).f.close()
            except OSError as e:
                return "unreadable (%s)" % type(e).__name__
            except Exception:  # noqa: BLE001
                return "index not named in the header: its stub could not be opened"
        for t in tr:  # a 7.1 sync the plan cannot make ours from: the file's first major sync says the layout (after the cue checks: the read stops at a cue)
            if t["codec"] == "A_TRUEHD" and t["ch"] == 8 and (
                    pre := [x for x in window_packets(m, 0, 2, want={t["number"]}).get(t["number"], []) if frame_sync(t["codec"], x[2])]):
                try:
                    thd_sync(8, pre)
                except ToolError as e:
                    return str(e)
        if middle and vt[0]["codec"] == "V_MPEGH/ISO/HEVC" and (vt[0]["dv"] or (0,))[0] == 7 and dv7_layers(m, vt[0])[1]:
            return "Dolby Vision profile 7 with a full enhancement layer (FEL): its residual cannot be rebuilt on the GPU"
        if middle and vt[0]["codec"] == "V_MPEGH/ISO/HEVC" and (why := hevc_il_blocker(m, vt[0])):  # ilprobe reads the first video track
            return why
        if why := av1_blockers(m, vt[0]) if vt[0]["codec"] == "V_AV1" else vp9_blockers(m, vt[0]) if vt[0]["codec"] == "V_VP9" else None:
            return why
        return None
    finally:
        m.f.close()


def _is_comment(s) -> bool:
    """A commentary stream: flagged by its disposition or named by its title."""
    return bool((s.get("disposition") or {}).get("comment")) \
        or "comment" in str((s.get("tags") or {}).get("title") or "").lower()


def _is_lossless(s) -> bool:
    """A lossless sound stream as ffprobe lists it (DTS-HD MA is codec dts, profile "DTS-HD MA")."""
    c = s.get("codec_name") or ""
    return c in ("truehd", "mlp", "flac", "alac", "wavpack", "tta") or c.startswith("pcm_") \
        or (c == "dts" and "MA" in str(s.get("profile") or ""))


def pick_stream(streams, kind, lang, used, ocodec=None, text_only=False, och=None, ocomment=False,
                olossless=False):
    """index within `kind` of the replacement stream for a track of language `lang`, plus a note.
    Of that language, for sound: a commentary for a commentary of ours (`ocomment`) and a main track
    for a main track, then one with at least our `och` channels, then a lossless one for a lossless
    one of ours (`olossless`); for every kind: then one not used yet, then our codec.
    One stream may feed two of ours: its DTS-HD MA 5.1 makes our E-AC3 5.1 copy of the same mix,
    not its stereo track."""
    cand = [(i, s) for i, s in enumerate(x for x in streams if x.get("codec_type") == kind)
            if not text_only or s.get("codec_name") in TEXT_NAMES]
    same = [(i, s) for i, s in cand if lang_key(s.get("tags", {}).get("language")) == lang]
    aud = kind == "audio"
    same.sort(key=lambda c: (aud and _is_comment(c[1]) != bool(ocomment),
                             aud and bool(och) and int(c[1].get("channels") or 0) < och,
                             aud and bool(olossless) and not _is_lossless(c[1]),
                             c[0] in used, c[1].get("codec_name") != ocodec))
    if same:
        return same[0][0], ""
    if cand and aud:
        if lang in ("eng", "und"):  # else the donor's first: which of its tracks is ours cannot be told
            cand.sort(key=lambda c: (_is_comment(c[1]) != bool(ocomment),
                                     lang_key(c[1].get("tags", {}).get("language")) not in ("eng", "und")))
        return cand[0][0], "no %s track in the replacement, used the best fit" % lang
    return None, "no %s track in the replacement" % lang


def x264_params(pv, sps_id):
    sp = h264_sps_info(next((n for n in pv["nals"] if n and n[0] & 0x1F == 7), b"\0\0\0\0"))
    pp = h264_pps_info(next((n for n in pv["nals"] if n and n[0] & 0x1F == 8), b"\0\0"))
    p = ["open-gop=0", "scenecut=0"]
    if "ref" in sp:
        p.append("ref=%d" % sp["ref"])
    if "cabac" in pp:
        p.append("cabac=%d" % pp["cabac"])
    if "t8x8" in pp or sp.get("profile") in (66, 77):
        p.append("8x8dct=%d" % pp.get("t8x8", 0))
    if "weighted" in pp:
        p.append("weightp=%d" % (2 if pp["weighted"] else 0))
    if sps_id is not None:
        p.append("sps-id=%d" % sps_id)
    return p, sp


def qsv_pix_fmt(pf):
    """QSV takes system-memory frames as nv12 or p010le"""
    return {"yuv420p": "nv12", "yuv420p10le": "p010le"}.get(pf, pf)


def chunk_ranges(durs, chunk_s, ramp=(), ramp_from=0):
    """consecutive interval index ranges [i0, i1), each closed once it holds its target seconds (piece n after the
    ramp start at interval ramp_from: ramp[n], then chunk_s); a short tail joins the chunk before it when that one is
    a full chunk"""
    out, i0, acc, nb = [], 0, 0.0, 0
    for i, d in enumerate(durs):
        if i == ramp_from and i0 < i:  # the ramp starts on a piece boundary
            if out and acc < chunk_s / 2:
                out[-1] = (out[-1][0], i)
            else:
                out.append((i0, i))
            i0, acc = i, 0.0
        if i == ramp_from:
            nb = len(out)
        acc += d
        if acc >= (ramp[len(out) - nb] if i >= ramp_from and len(out) - nb < len(ramp) else chunk_s):
            out.append((i0, i + 1))
            i0, acc = i + 1, 0.0
    if i0 < len(durs):
        if len(out) - nb > len(ramp) and acc < chunk_s / 2:
            out[-1] = (out[-1][0], len(durs))
        else:
            out.append((i0, len(durs)))
    return out


AUX_LIVE_S = 60.0  # a live rebuild's sound blocks stay this long: a 300 s block took ~35 s at the logged 8.5x, as long as the picture's lead (25-39 s)


def aux_ranges(chunks, cd, ramp_i, live=False):
    """the chunk ranges of a long gap's other-track blocks: AUX_PIECE_S long, but from the chunk with interval ramp_i on
    (a live ramp: None without one) they start on AUX_RAMP_S, so the viewer's first piece waits for a short block"""
    return chunk_ranges(cd, AUX_LIVE_S if live else AUX_PIECE_S, tuple(x for x in AUX_RAMP_S if x <= AUX_LIVE_S) if live and ramp_i is not None else AUX_RAMP_S if ramp_i is not None else (), next((c for c, ch in enumerate(chunks) if ch["i1"] > (ramp_i or 0)), 0))


def ramp_start(ivs, at):
    """index of the cue interval that holds byte `at` (where the viewer waits); 0 without one"""
    return next((n for n, iv in enumerate(ivs) if at is not None and iv["end_pos"] > at), 0)


def sound_by_blocks(a, ramp) -> bool:
    """a live rebuild's sound is made block by block with short first blocks, at any width and whether or not the viewer
    has reached the stretch yet (a page open starts the plan first: 42 s of whole-gap sound made a viewer wait, 5695g-88f1)"""
    return bool(ramp) or getattr(a, "at", None) is not None


def live_ramp(a, vt):
    # a viewer waiting inside the stretch gets the short first piece at any width
    return LIVE_RAMP_S if getattr(a, "at", None) is not None and (
        vt["w"] >= LIVE_RAMP_MIN_W or getattr(a, "ramp_at", None) is not None) else ()


def x265_threads() -> list:
    try:
        n = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        n = os.cpu_count() or 1
    return ["pools=%d" % max(1, min(X265_POOL, n)), "frame-threads=%d" % X265_FRAME_THREADS]


def donor_tags(ovs, rv):
    """v's "donor": the matrix and range of a replacement's pictures. None of them for a Dolby Vision profile 5 pair: its
    IPT samples are right only as they are, so they get our tags and never a conversion"""
    p5 = any(sd.get("dv_profile") == 5 for sd in ovs.get("side_data_list") or [])
    return {k: None if p5 or rv.get(f) == "unknown" else rv.get(f) for k, f in (("space", "color_space"), ("range", "color_range"))}


def tag_gap(v):
    """(setparams filter, bool): our matrix and range where the donor has none, without which ffmpeg guesses and converts;
    and whether it has another one than ours (BT.601 has two names). A tone map, before or after the scaling, sets them all"""
    d = {} if "tonemap" in "%s%s" % (v.get("pre_vf"), v.get("post_vf")) else v.get("donor") or {}
    gap = [k for k in d if v.get(k) not in (None, "unknown", d[k]) and {v[k], d[k]} != {"bt470bg", "smpte170m"}]
    fill = ":".join("%s=%s" % ({"space": "colorspace"}.get(k, k), v[k]) for k in gap if not d[k])
    return "setparams=" * bool(fill) + fill, any(d[k] for k in gap)


def video_filter(v):
    """fps and our picture size; a donor of another size or HDR adds donor_fit's filters around them"""
    w, h = v.get("fit") or (v["w"], v["h"])
    core = "fps=%s,scale=%d:%d:flags=lanczos" % (v["fps"], w, h)
    return ",".join(x for x in (tag_gap(v)[0], "setfield=mode=prog" * (v.get("fake_il") is not None), v.get("pre_vf"), core, v.get("post_vf")) if x)


GPU_FLOOR_SMALL = "scale_vaapi=w=32:h=18"  # the driver refuses below 32 wide in the 12-20 lab; a lab picks the smallest it takes
GPU_TONE = re.compile(r"zscale=tin=[^,]*,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
                      r"zscale=t=bt709:m=bt709:r=limited,format=[^,]*")


def gpu_frames(v) -> bool:
    # scale_vaapi converts some matrix and range pairs wrongly or not at all (12-25 lab): swscale does those
    return v["enc"].endswith("_qsv") and bool(hw_dec()) and not tag_gap(v)[1]


def gpu_video_filter(v, pf):
    """video_filter's form for frames that stay on the GPU (VA-API) from decode to the QSV encoder"""
    fmt = "p010" if pf.startswith("p010") else "nv12"
    tone = False
    gpu = {FLOORS[0]: "scale_vaapi=w=32:h=-2", FLOORS[1]: GPU_FLOOR_SMALL,
           FLOORS[2]: "drawbox_vaapi=x=0:y=0:w=iw:h=ih:color=black:t=fill"}

    def tr(f):
        nonlocal tone
        f, n = GPU_TONE.subn("", f or "")
        tone = tone or bool(n)
        out = []
        for x in filter(None, f.split(",")):
            m = re.fullmatch(r"pad=(\d+):(\d+):(\d+):(\d+):black", x)
            if m:
                x = "pad_vaapi=w=%s:h=%s:x=%s:y=%s" % m.groups()
                if v.get("primaries") == "bt2020" or v.get("trc") in HDR_TRC:  # under bt2020 primaries the fill is 0/0/0, green (lab)
                    x = "setparams=color_primaries=bt709,%s,setparams=color_primaries=%s" % (x, v.get("primaries") or "unknown")
            elif x in gpu:
                x = gpu[x]
            elif not (x.startswith("crop=") or x == FREEZE):
                raise Refuse("no GPU form for filter %s" % x.split("=")[0])
            out.append(x)
        return out
    pre, post = tr(v.get("pre_vf")), tr(v.get("post_vf"))
    w, h = v.get("fit") or (v["w"], v["h"])
    # the tone map is Quick Sync's VPP, last: tonemap_vaapi refuses frames without mastering-display data (lab 2289,
    # EINVAL); vpp_qsv tone maps them too. vpp_qsv leaves the
    # frames tagged PQ (lab 2291): setparams gives them our tags, else the encoder writes PQ and ffmpeg converts on the CPU
    tags = "setparams=color_primaries=%s:color_trc=%s:colorspace=%s:range=%s" % tuple(
        v.get(k) if v.get(k) not in (None, "unknown") else d for k, d in
        (("primaries", "bt709"), ("trc", "bt709"), ("space", "bt709"), ("range", "tv")))
    # pad_vaapi's fill follows the primaries tag, not the pixel format: bt2020 frames get zeros (grey bars of 69-75 after
    # the tone map, lab). Behind the tone map and its SDR tags it fills limited-range black, so the post filters run there
    qsv = ["hwmap=derive_device=qsv", "format=qsv"]
    head = ["hwupload"] + list(filter(None, tag_gap(v)[:1])) + ["setfield=mode=prog"] * (v.get("fake_il") is not None) + pre + [
        "fps=%s" % v["fps"], "scale_vaapi=w=%d:h=%d:format=%s" % (w, h, "p010" if tone else fmt)]
    if not tone:
        return ",".join(head + post + qsv)
    return ",".join(head + qsv + ["vpp_qsv=format=%s:tonemap=1" % fmt, tags] + (["hwmap=derive_device=vaapi", "format=vaapi"] + post + qsv) * bool(post))


def video_cmd(v, src, ss, dur, bps, maxrate, bufsize, keys, out, frames=None):
    if is_cpu_enc(v["enc"]) and not cpu_encode():  # the last stop: no path starts a software video encode
        raise OrigRefuse(CPU_OFF)
    qsv = v["enc"].endswith("_qsv")
    if qsv:
        # ffmpeg sizes a QSV encoder's output buffer from -bufsize; a picture bigger than it comes out empty ("Invalid
        # FrameType:0"; lab 2362: one near-empty second held a 31 s piece to 20155 bits). One bit per pixel holds any
        # picture at the coarsest quantizer; the room checks after the encode still hold every interval to its bytes
        w, h = v.get("fit") or (v["w"], v["h"])
        bufsize = max(bufsize, w * h)
        # ffmpeg hands QSV its rates in whole kbps: a floor or retry rate under 2000 b/s (1 kbps) failed the encode
        # with "device failed (-17)", one under 1000 b/s (0 kbps) with -15 (q17 replay of row 85f09e32). The coarsest
        # quantizer already spends more than QSV_MIN_BPS, so the floor costs no bytes
        bps, maxrate = max(bps, QSV_MIN_BPS), max(maxrate, QSV_MIN_BPS)
    svt = v["enc"] == "libsvtav1"
    pf = qsv_pix_fmt(v["pix_fmt"]) if qsv else v["pix_fmt"]
    gf = gpu_frames(v)
    dec = ["-hwaccel", "vaapi", "-hwaccel_device", "va", "-hwaccel_output_format", "vaapi"] if gf else hw_dec()
    a = ["ffmpeg", "-nostdin", "-v", "error", "-y"] + (qsv_device_args(gf) if qsv else []) + dec + [
         "-ss", "%.6f" % ss, "-t", "%.6f" % dur, *(src if isinstance(src, list) else coded_in(src)),
         "-map", "0:v:%d" % v.get("vidx", 0), "-an", "-sn", "-dn",
         "-vf", gpu_video_filter(v, pf) if gf else video_filter(v),
         "-c:v", v["enc"], *([] if gf else ["-pix_fmt", pf]),  # hw frames: -pix_fmt breaks format negotiation
         # libsvtav1 holds a rate only as the cap of a CRF encode: its one-pass VBR ran 2 to 3 times over on
         # the first GOP (1080p labs), the cap with no overshoot allowed (av1_params) stayed within 1.3 times
         *(["-crf", "20", "-maxrate", str(int(bps))] if svt else ["-b:v", str(int(bps)), "-maxrate", str(int(maxrate))]),
         "-bufsize", str(int(bufsize)), "-g", "100000"]
    if not svt and v["enc"] != "libaom-av1":  # the two take a forced key frame as one without the option
        a += ["-forced_idr" if qsv else "-forced-idr", "1"]
    if keys:
        a += ["-force_key_frames", "expr:" + "+".join("eq(n,%d)" % k for k in keys)]
    for flag, k in (("-color_primaries", "primaries"), ("-color_trc", "trc"), ("-colorspace", "space"),
                    ("-color_range", "range")):
        if v.get(k) and v[k] != "unknown":
            a += [flag, v[k]]
    hdr = v["hdr"]
    if v.get("preset") and v["enc"] in ("libx264", "libx265"):
        a += ["-preset", v["preset"]]
    if v["enc"] == "libx264":
        p = list(v["x264"])
        if hdr["master"]:
            p.append("master-display=" + hdr["master"])
        if hdr["cll"]:
            p.append("cll=" + hdr["cll"])
        if v.get("profile"):
            a += ["-profile:v", v["profile"]]
        if v.get("level"):
            a += ["-level", v["level"]]
        a += ["-x264-params", ":".join(p)]
    elif v["enc"] == "libx265":
        p = ["open-gop=0", "scenecut=0", "log-level=error"] + x265_threads() + list(v.get("x265") or [])
        if hdr["master"]:
            p.append("master-display=" + hdr["master"])
        if hdr["cll"]:
            p.append("max-cll=" + hdr["cll"])
        a += ["-x265-params", ":".join(p)]
    elif svt:
        a += ["-preset", v["preset"], "-svtav1-params", ":".join(av1_params(v))]
    elif v["enc"] == "libaom-av1":
        a += ["-usage", "realtime", "-lag-in-frames", "0", "-cpu-used", "6", "-row-mt", "1",
              "-aom-params", ":".join(av1_params(v))]
    elif v["enc"] == "mpeg2_qsv":  # P pictures only: the display order is the decode order (mpeg2.fix); no adaptive_i/b options
        a += ["-preset", "veryfast", "-bf", "0"]
    elif v["enc"] == "vp9_qsv":  # no B pictures: a hidden frame, if it writes one, is merged with the shown one after it
        a += ["-preset", "veryfast", "-bf", "0", "-bsf:v", "vp9_superframe"]
    elif qsv:  # v["nvenc"] holds the QSV_SHARE entry of the GPU's encoder, whichever it is
        lv = v.get("qsv_level")
        own = ["-preset", QSV_OWN_PRESET] + (["-bf", str(v["bf"])] if v.get("bf") is not None else []) + (
            ["-level", str(lv)] + (["-tier", "high"] if lv >= 40 else []) if lv else [])
        a += (qsv_args(v["nvenc"]) if v.get("nvenc") else own) + ["-adaptive_i", "0", "-adaptive_b", "0"]
    else:
        raise ToolError("no encoder settings for %s" % v["enc"])
    if frames:
        a += ["-frames:v", str(frames)]
    return a + ["-f", "matroska", out]


def read_stream(path, kinds=(1,)):
    """(MkvLayout, [(track, seconds, key, data, dur_sec)]) of a temp file written by ffmpeg"""
    m = MkvLayout(path)
    sc = m.scale / NS
    pk = []
    for _p, _e, _ts, blocks in m.clusters(m.first_cluster or m.seg, m.end, strict=False):
        pk += [(tr, t * sc, key, data, None if d is None else d * sc) for tr, t, key, data, d in blocks]
    return m, pk


# ---------------------------------------------------------------- the proof

def find_cue(cues, t_ticks):
    return next((c for c in cues if c[0] >= t_ticks), None)


def gap_stats(m, A, B):
    st, n = {}, 0
    for _p, _e, _ts, blocks in m.clusters(A, B):
        n += 1
        for tr, _t, _k, data, _d in blocks:
            s = st.setdefault(tr, [0, 0])
            s[0] += len(data)
            s[1] += 1
    return st, n


def aux_layout(iv_blocks, after, vtrack, ivt, end_t):
    """Where the original keeps each non-video track in the gap: {track: (lo, hi, starts)}.
    iv_blocks[i] holds interval i's (track, ticks), `after` those of the cluster at B. The track's packets
    with lo <= t < hi belong in the gap, and interval i takes them from starts[i] on.
    mkvmerge stores audio a few frames ahead of the keyframe that opens a cluster, so a split by cue time
    drops those frames at A, repeats them at B and overfills a copied interval."""
    firsts, last = {}, {}
    for i, blocks in enumerate(iv_blocks):
        for tr, t in blocks:
            if tr == vtrack:
                continue
            f = firsts.setdefault(tr, [None] * len(ivt))
            f[i] = t if f[i] is None else min(f[i], t)
            last[tr] = max(last.get(tr, t), t)
    out = {}
    for tr, f in firsts.items():
        starts = []
        for x, it in zip(f, ivt):
            v = it if x is None else x
            starts.append(v if not starts else max(starts[-1], v))
        nxt = [t for tr2, t in after if tr2 == tr and t > last[tr]]
        out[tr] = (min(x for x in f if x is not None), min(nxt) if nxt else max(last[tr] + 1, end_t), starts)
    return out


STD_FPS = (Fraction(24000, 1001), Fraction(24), Fraction(25), Fraction(30000, 1001), Fraction(30), Fraction(50),
           Fraction(60000, 1001), Fraction(60))


def std_fps(period_ns):
    """the standard frame rate whose frame period is within 0.03% of period_ns, else None. Whole-millisecond
    times over a minute give the period to about 0.002%, and 24 and 24000/1001 are 0.1% apart."""
    if not period_ns:
        return None
    f = min(STD_FPS, key=lambda x: abs(NS / x - period_ns))
    return f if abs(float(NS / f) - period_ns) <= period_ns * 3e-4 else None


def rate_of(s):
    """an ffprobe rate ("24000/1001") as a Fraction; 0 for none, "0/0" (ffprobe's no rate) or junk"""
    try:
        return Fraction(s) if s else Fraction(0)
    except (ValueError, ZeroDivisionError):
        return Fraction(0)


def mean_period(ticks, sc):
    """mean frame period in ns of these frame times (ticks), or 0"""
    ts = sorted(set(ticks))
    return (ts[-1] - ts[0]) * sc / (len(ts) - 1) if len(ts) > 1 else 0


def grid_fit(times, dd, sc):
    """(phase_ns, dd) when every tick time is round((phase + k * dd) / sc) for some integer k, else None: the
    frames do not follow one constant rate. A muxer that floors instead fits too, with the phase half a tick
    lower."""
    ts = sorted(set(times))
    if len(ts) < 2 or not dd:
        return None
    lo, hi = -math.inf, math.inf
    for t in ts:
        b = t * sc - round((t - ts[0]) * sc / dd) * dd
        lo, hi = max(lo, b - sc / 2), min(hi, b + sc / 2)
    return ((lo + hi) / 2, dd) if lo <= hi else None


def frame_grid(times, periods, sc):
    """grid_fit with the first of these periods (ns) that fits, else with a period fitted on the times
    themselves when it is a standard frame rate's. 12-19 (2186): a muxer whose times drift a
    nanosecond a frame off 24000/1001 (0.04 ms every 20 min) fits each side of a 42-min gap alone but no
    exact grid over both; every cue inside the gap still has to land on the grid found."""
    for dd in periods:
        fit = grid_fit(times, dd, sc)
        if fit:
            return fit
    ts = sorted(set(times))
    if len(ts) < 3:
        return None
    # the gap is the widest step between the frames seen; the side before it fixes the period on its own
    i = max(range(1, len(ts)), key=lambda j: ts[j] - ts[j - 1])
    if (ts[i] - ts[i - 1]) * sc < 2 * NS or i < 3:
        return None

    def slope(xs, p):
        ks = [round((t - ts[0]) * sc / p) for t in xs]
        if len(set(ks)) != len(ks):
            return 0  # two frames a period apart at most: not one rate
        mk, mt = sum(ks) / len(ks), sum(t - ts[0] for t in xs) * sc / len(xs)
        den = sum((k - mk) ** 2 for k in ks)
        return sum((k - mk) * ((t - ts[0]) * sc - mt) for k, t in zip(ks, xs)) / den if den else 0
    # 12-21 (3221): a TV capture's period sits some 1e-5 off the header's (90 kHz stamps: 3754 for 3753.75), a
    # frame or more across a 40-min gap, so the far side's frame numbers come from the near side's own period
    pb = slope(ts[:i], mean_period(ts[:i], sc))
    dd = slope(ts, pb) if pb else 0
    return grid_fit(ts, dd, sc) if dd and std_fps(dd) else None


def grid_ticks(fit, sc, lo, hi):
    """the grid's tick times in [lo, hi)"""
    ph, dd = fit
    k0, k1 = math.floor((lo * sc - sc - ph) / dd), math.ceil((hi * sc + sc - ph) / dd)
    return [t for t in (math.floor((ph + k * dd) / sc + 0.5) for k in range(k0, k1 + 1)) if lo <= t < hi]


def lost_layout(before, after, vtrack, ivt, end_t, dur, audio):
    """aux_layout for a gap that cannot be read. The gap holds each track's packets after the last one stored
    before A and before the first one stored at B. Interval i takes them from its cue time moved by the
    track's shift at B (mkvmerge stores audio a little ahead of a keyframe), when that shift is small.
    before: (track, ticks, frames) in storage order, after: (track, ticks); dur: ticks per frame of the audio tracks."""
    last, first = {}, {}
    for tr, t, nf in before:
        if tr != vtrack:
            # a laced block's later frames are stored at its time too (12-13: 7 AC-3 frames written twice)
            t += (nf - 1) * dur.get(tr, 0)
            last[tr] = max(last.get(tr, t), t)
    for tr, t in after:
        if tr != vtrack:
            first[tr] = min(first.get(tr, t), t)
    out = {}
    for tr in set(last) | set(first):
        if tr not in last:
            lo = ivt[0]
        elif tr in audio:
            lo = last[tr] + dur.get(tr, 1)  # audio stored after A may start a little before the cue
        else:
            lo = max(ivt[0], last[tr] + 1)
        hi = first.get(tr, end_t)
        sh = hi - end_t if tr in audio and abs(hi - end_t) <= 10 * max(dur.get(tr, 1), 1) else 0
        starts = [lo]
        for it in ivt[1:]:
            starts.append(max(starts[-1], it + sh))
        out[tr] = (lo, max(hi, lo + 1), starts)
    return out


def ended_audio(otr, lay, kept):
    """the original's sound tracks with no packet in the gap while others have (the track ended before it, or is silent for
    the whole of it): they have nothing to fill, and a default of the whole gap would fill them with the donor's sound.
    An empty layout says nothing about any track."""
    return {t["number"] for t in otr if t["type"] == 2 and lay and t["number"] not in lay and t["number"] not in kept}


def lost_copy(src, dst, A, B):
    """a copy of src with [A, B) zeroed: the proof's stand-in for an original whose middle is gone"""
    with open(src, "rb") as f, open(dst, "wb") as g:
        while True:
            b = f.read(8 << 20)
            if not b:
                break
            g.write(b)
    fd = os.open(dst, os.O_WRONLY)
    try:
        for p in range(A, B, 8 << 20):
            os.pwrite(fd, bytes(min(8 << 20, B - p)), p)
    finally:
        os.close(fd)


def packet_ticks(dd, sc, ts, nf=None):
    """whole ticks per frame of an audio track: its default duration, else the median step between its
    stored packets over the frames each holds (nf; a laced block holds several) (a median of an even count can
    fall between two ticks; packet times are whole ticks)"""
    if dd:
        return max(1, round(dd / sc))
    tn = sorted(zip(ts, nf or [1] * len(ts)))
    diffs = [(b - a) / n for (a, n), (b, _m) in zip(tn, tn[1:]) if b > a]
    return max(1, round(statistics.median(diffs))) if diffs else 1


def gap_ticks(fit, sc, vbefore, vafter, t_a, end_t):
    """The frame times of a gap that cannot be read: the grid's ticks up to B less the frames stored
    on either side, from just after the last frame stored before A (the gap's leading pictures
    display after the GOP before it). A tick missing earlier in the intact minute is a frame the
    original never had (a dropped frame); taken as a gap frame it timed the rebuilt keyframe up to a
    minute early, past what a cluster can hold."""
    lo = min(t_a, max(vbefore) + 1) if vbefore else t_a
    skip = set(vbefore) | {t for t in vafter if t < end_t}
    return [t for t in grid_ticks(fit, sc, lo, end_t) if t not in skip]


def gap_frames(fit, sc, vbefore, vafter, ivt, end_t):
    """gap_ticks with each cue of the gap (ivt) and B's (end_t) on a frame. A cue a tick off the grid takes
    the place of the grid frame next to it; one further off is refused (the rate changed). 12-19 (2229): a
    Blu-ray remux's ms times jitter, so 72 of 1267 cues of a 68-min gap round a tick off the one grid that
    fits both sides."""
    on = set(grid_ticks(fit, sc, ivt[0] - 1, end_t + 2))
    snap = {}
    for t in ivt + [end_t]:
        if t not in on:
            near = [g for g in (t - 1, t + 1) if g in on]
            if len(near) != 1:
                raise OrigRefuse("a cue inside the gap is off the frame grid")
            snap[near[0]] = t
    return [x for x in (snap.get(t, t) for t in gap_ticks(fit, sc, vbefore, vafter, ivt[0], end_t)) if x < end_t]


ANCHOR_STEP_MAX = 0.125  # of a frame period, past a tick: a step this small is a stream's segment join, a frame is not


def anchor_frames(dd, sc, vbefore, vafter, ivt, end_t):
    """gap_frames when no one grid fits (frame_grid, or a cue off it): every frame stored next to the gap and every
    cue in it is an anchor, and between two anchors the frames are spaced evenly, as many as the period dd (ns)
    gives, so each cue keeps its own time and no error builds up from one cue to the next. 12-22 (3316): WEB-DL frame
    times step 0.25-0.85 ms at irregular joins (25 of 678 H.264 files, 2 of 400 HEVC), so no grid fits a 40-min gap.
    A step of over ANCHOR_STEP_MAX of a period between two anchors (more than a segment join's clock step), or
    frames after the gap off the period, is refused."""
    vb, va = sorted(set(vbefore)), sorted(set(vafter) | {end_t})
    if not vb:
        raise OrigRefuse("no frame stored before the gap")
    if len(va) > 1 and not grid_fit(va, dd, sc):
        raise OrigRefuse("the frames after the gap do not follow the period before it")
    lo = min(ivt[0], vb[-1] + 1)
    stored = set(vb) | {t for t in va if t < end_t}
    tol = ANCHOR_STEP_MAX * dd + sc  # two whole-tick times are up to a tick off their frames' real distance
    keys = sorted(set(vb) | set(ivt) | set(va))
    out = set(ivt)
    for a, b in zip(keys, keys[1:]):
        if b < lo or a >= end_t:
            continue  # stored on one side: the near side may hold a frame the original dropped, the far side is fitted above
        m = round((b - a) * sc / dd)
        if m < 1 or abs((b - a) * sc - m * dd) > tol:
            raise OrigRefuse("the frame times step %.2f ms off the frame period between %.3f s and %.3f s"
                             % (((b - a) * sc - max(m, 1) * dd) / 1e6, a * sc / NS, b * sc / NS))
        out.update(a + round(j * (b - a) / m) for j in range(1, m))
    return sorted(t for t in out if lo <= t < end_t and t not in stored)


def lost_model(orig, otr, vt, ovs, vcues, ca, A, ivt, end_t, after, after_v, gap_s, rep):
    """(stats, video frame times, aux layout) for a gap whose bytes cannot be read: rates from the intact
    minute before it, frame times from a constant-rate grid fitted on both sides (else anchored on every cue:
    anchor_frames), packet ranges from the packets stored next to it"""
    sc, vtn = orig.scale, vt["number"]
    w = [(t, p) for t, p in vcues if p < A and t >= ca[0] - round(60 * NS / sc)]
    if not w:
        raise OrigRefuse("no intact video cue in the minute before the gap")
    t_w0, w0 = w[0]
    before, wst = [], {}
    for _p, _e, _ts, bl in orig.clusters(w0, A):
        for tr, t, _k, d, _du in bl:
            before.append((tr, t, d[0] + 1 if getattr(d, "lace", 0) and d else 1))
            x = wst.setdefault(tr, [0, 0])
            x[0] += len(d)
            x[1] += 1
    win_s = (ca[0] - t_w0) * sc / NS
    if win_s < 5:
        raise OrigRefuse("less than 5 s of intact file before the gap")
    stats = {tr: [x[0] * gap_s / win_s, x[1] * gap_s / win_s] for tr, x in wst.items()}
    vbefore = [t for tr, t, _n in before if tr == vtn]
    rf = rate_of(ovs.get("r_frame_rate"))
    # 12-13: a 24 fps file with a 24000/1001 header and a 42 ms DefaultDuration (its ms times step 42, 42, 41)
    sf = std_fps(mean_period(vbefore, sc))
    vafter = [t for t, _d in after_v]
    fit = frame_grid(vbefore + vafter,
                     ([float(NS / rf)] if rf else []) + ([vt["dd"]] if vt["dd"] else []) + ([float(NS / sf)] if sf else []), sc)
    ovid, model = None, "grid"
    if fit:
        try:
            ovid = gap_frames(fit, sc, vbefore, vafter, ivt, end_t)
        except OrigRefuse:
            pass
    if ovid is None:
        if not sf:
            raise OrigRefuse("the frames around the gap do not follow one constant rate")
        fit, model = (None, float(NS / sf)), "anchors"
        ovid = anchor_frames(fit[1], sc, vbefore, vafter, ivt, end_t)
    audio = {t["number"] for t in otr if t["type"] == 2}
    dur = {}
    for n in audio:
        mine = [(t, k) for tr, t, k in before if tr == n]
        dur[n] = packet_ticks(orig.tracks[n]["dd"], sc, [t for t, _k in mine], [k for _t, k in mine])
    lay = lost_layout(before, after, vtn, ivt, end_t, dur, audio)
    rep["lost"] = {"window_s": round(win_s, 1), "frame_ns": round(fit[1], 3), "frames": len(ovid), "model": model}
    return stats, ovid, lay


def lost_blocker(path, A, B):
    """why the live rebuild of this Matroska file's [A, B) (seam_cut's punch) would refuse its frame times once those
    bytes are gone, or None: the plan's own dead-range model (lost_model), run at demote on the whole file, so a file
    it refuses stays local and is never refused mid-stream (12-22, 3316: 2 of 400 allowlisted HEVC files)"""
    try:
        m = open_layout(path)
    except Exception as e:  # noqa: BLE001 - what the plan cannot open stays local
        return "layout: %s" % type(e).__name__
    try:
        sc = m.scale
        otr = list(m.tracks.values())
        vt = next((t for t in otr if t["type"] == 1), None)
        if vt is None:
            return "no video track"
        if any(t.get("enc") for t in otr if t["type"] in (1, 2)):
            # a rebuilt block is written plain, and a player undoes the track's encoding on it too (the stripped header
            # put in front of a whole frame): the stretch would not decode
            # shortcut: such a file stays local, until the block reader and writer apply the track's encoding
            return "a video or audio track stored with a content encoding (header stripping, compression)"
        vcues = m.vcues()
        ca = next((c for c in vcues if c[1] == A), None)
        cb = next((c for c in vcues if c[1] == B), None)
        if not ca or not cb or cb[1] <= ca[1]:
            return "no video cue pair around the gap"
        # take() and the plan open the stub: an index found only by walking the clusters (no SeekHead entry for the Cues,
        # a damaged Cues indexed from the block headers) reads zeros in the hole, and no lost chunk would ever be taken
        try:
            p = MkvLayout(path, hole=(A, B))
        except Exception as e:  # noqa: BLE001
            return "layout once punched: %s" % type(e).__name__
        p.f.close()
        if (p.vcues(), p.tracks) != (vcues, m.tracks):
            return "layout once punched: other cues or tracks"
        pos = [c for c in vcues if A <= c[1] <= B]  # plan(): the cue intervals of the gap
        ivt, end_t = [t for t, _p in pos[:-1]], pos[-1][0]
        nxt = next(m.clusters(B, m.end, strict=False), None)
        after = [(tr, t) for tr, t, *_ in nxt[3]] if nxt else []
        after_v = [(t, d) for tr, t, _k, d, _du in nxt[3] if tr == vt["number"]] if nxt else []
        ovs = (ffprobe_json(path, "-select_streams", "v:0", "-show_entries", "stream=r_frame_rate").get("streams") or [{}])[0]
        lost_model(m, otr, vt, ovs, vcues, ca, A, ivt, end_t, after, after_v, (cb[0] - ca[0]) * sc / NS, {})
    except OrigRefuse as e:
        return str(e)
    except Exception as e:  # noqa: BLE001 - what the plan would trip on stays local too
        return "dead-range model: %s: %s" % (type(e).__name__, str(e)[:120])
    finally:
        m.f.close()
    return None


UNIT_EDGE = 3  # units at either end of a gap not checked: the original's audio sits in its cluster a little off the donor's


def kept_units(ahash, n, pos0, B):
    """the hashes, in order, of audio track n's codec units the offload recorded for clusters [pos0, B)
    (subkeep.HashTap, loaded: (tracks, records)), or None when it recorded none"""
    if not ahash:
        return None
    rec = sorted((r for r in ahash[1] if r[1] == n and pos0 <= r[0] < B), key=lambda r: r[0])
    return [r[4][i:i + audunits.HASH_LEN] for r in rec for i in range(0, len(r[4]), audunits.HASH_LEN)] or None


def units_blocker(want, codec, pk):
    """why the donor's packets pk [(t, key, data, dur)] are not the original's audio, or None when every unit of
    `want` (kept_units) but UNIT_EDGE at each end is found, in order and in one run, in them; None too when
    nothing was recorded (the packets before the gap were the only proof)"""
    if want is None:
        return None
    got = []
    for _t, _k, d, _du in pk:
        h = audunits.unit_hashes(codec, d, getattr(d, "lace", 0))
        got += [h[i:i + audunits.HASH_LEN] for i in range(0, len(h), audunits.HASH_LEN)]
    core = want[UNIT_EDGE:len(want) - UNIT_EDGE]
    if not core:
        return "the recorded gap holds only %d units" % len(want)
    for j in (i for i, h in enumerate(got) if h == core[0]):
        if got[j:j + len(core)] == core:
            return None
    return "the donor's units are not the original's (%d recorded, %d read)" % (len(want), len(got))


def kept_subs(otr, subs, ivs, B):
    """The subtitle packets the offload kept (subkeep: subkeep.load's result, or None) go back as
    they were: a picture subtitle cannot be made from another release, and another release's text
    may be timed or worded otherwise. Returns (tracks kept, per interval [(track, ticks, data,
    duration)]), each packet in the interval that held its cluster; only a track whose codec matches."""
    by = [[] for _ in ivs]
    if not subs:
        return set(), by
    ktr, krec = subs
    keep = {t["number"] for t in otr if t["type"] == 17 and ktr.get(t["number"]) == t["codec"]}
    ivpos = [iv["pos"] for iv in ivs]
    for pos, tr, t, dur, data in krec:
        if tr in keep and ivpos[0] <= pos < B:
            by[bisect.bisect_right(ivpos, pos) - 1].append((tr, t, data, dur))
    return keep, by


def place(tr, t, lay, ivt, end_t, tol, data=None, edge=None):
    """interval index for a non-video packet at tick t, or None when the original keeps it outside the gap.
    edge (seam_edges): tracks whose frames are too short for the tick tolerance to tell them apart."""
    lo, hi, starts = lay.get(tr) or (ivt[0], end_t, ivt)
    e = edge.get(tr, False) if edge else False
    if e is False:
        if not lo - tol <= t < hi - tol:
            return None
    elif e is None:  # strictly inside the gap
        if not lo <= t < hi:
            return None
    elif not lo - 3 * tol <= t < hi + 3 * tol or (t in e and hashlib.sha1(data).digest() in e[t]):
        return None
    return max(0, bisect.bisect_right(starts, t + tol) - 1)


def seam_edges(orig, vcues, A, nxt, lay, audio, strat, tol, rm, rmap, toffs, tk, secs):
    """{track: None or {tick: {sha1}}} for the audio tracks with frames of 2 tolerances or less, which
    place() cannot cut by tick: TrueHD's 1/1200 s frames on 1 ms ticks share and skip ticks. 12-20 (2415):
    the 2 ms tolerance put 2 TrueHD frames back in at A (dts 80 samples back) and left 2 out at B.
    A copied track is cut by bytes: the replacement's copy of the last frame stored before A and of the
    first stored at B, and every frame of its on the far side of them, are left out ({tick: {sha1}});
    without both copies (or encoded) the track is cut strictly at the layout's ticks (None)."""
    p0 = max((p for _t, p in vcues if p < A), default=None)
    last, first, ts = {}, {}, {}
    for _p, _e, _ts, bl in (orig.clusters(p0, A) if p0 is not None else ()):
        for tr, t, _k, d, _du in bl:
            if tr in audio:
                last[tr] = (t, d)
                ts.setdefault(tr, []).append(t)
    for tr, t, _k, d, _du in (nxt[3] if nxt else ()):
        if tr in audio and tr not in first:
            first[tr] = (t, d)
    out = {}
    for tr in audio:
        if tr not in lay or packet_ticks(orig.tracks[tr]["dd"], orig.scale, ts.get(tr, [])) > 2 * tol:
            continue
        out[tr] = None
        if (strat.get(tr) or {}).get("strategy") != "copy" or tr not in rmap or tr not in last or tr not in first:
            continue
        ex = {}
        for (t0, d0), after in ((last[tr], False), (first[tr], True)):
            h0 = hashlib.sha1(d0).digest()
            pk = window_packets(rm, secs(t0) + toffs[tr] - 0.25, secs(t0) + toffs[tr] + 0.25, want={rmap[tr]}).get(rmap[tr], [])
            pk = [(tk(t - toffs[tr]), hashlib.sha1(d).digest()) for t, _k, d, _du in pk]
            hit = [i for i, (t, h) in enumerate(pk) if h == h0 and abs(t - t0) <= 3 * tol]
            if not hit:
                ex = None
                break
            j = min(hit, key=lambda i: abs(pk[i][0] - t0))
            for t, h in (pk[j:] if after else pk[:j + 1]):
                ex.setdefault(t, set()).add(h)
        out[tr] = ex
    return out


def loses_text(kind, t, prof, v=None, hdr=None):
    """what an encode of this track cannot carry over"""
    out = []
    if kind == 1:
        out.append("encode: picture is re-compressed (not bit-identical)")
        if hdr and hdr.get("dv"):
            out.append("encode: Dolby Vision RPU missing in gap")
        if hdr and hdr.get("hdr10plus"):
            out.append("encode: HDR10+ dynamic metadata missing in gap")
        if hdr and hdr.get("cc"):
            out.append("encode: closed captions (A/53 SEI) missing in gap")
        # AV1 keeps them: every rebuilt key frame carries the original's metadata OBUs; VP9's are the container's
        if v and v["enc"] not in ("libx264", "libx265") + AV1_ENCS + VP9_ENCS and hdr and (hdr["master"] or hdr["cll"]):
            out.append("encode: HDR10 static metadata not passed to this encoder")
    elif kind == 2:
        p = (prof or "")
        if "Atmos" in p:
            out.append("encode: Atmos objects -> plain %s" % ("E-AC3 5.1" if t["codec"] == "A_EAC3" else "bed channels"))
        if t["codec"] == "A_DTS" and ("HD" in p or "DTS:X" in p):
            out.append("encode: DTS-HD / DTS:X extension -> DTS core only")
        if t["codec"] in LOSSLESS:
            out.append("encode: lossless stream re-encoded (not the master's samples)")
        if fdk_profile(t):
            out.append("encode: HE-AAC re-encoded with fdkaac (same profile; not the original's bits)")
        if t["codec"] in ("A_EAC3", "A_DTS") and t["ch"] > 6:
            out.append("encode: %d channels -> 5.1 (no dependent substream or extension)" % t["ch"])
        if audio_enc(t) is None:
            out.append("none: no encoder for %s" % t["codec"])
    else:
        out.append("none: bitmap subtitles cannot be rebuilt" if t["codec"] not in TEXT_SUBS
                   else "encode: styling and positions of the original events may change")
    return out


ROOM_MIN = 2000    # video bytes under which no normal picture fits a cue interval: it gets floor_v's picture
ROOM_WANT = 4000   # what balance_aux gives an interval under ROOM_MIN, when a neighbour can spare it


def room_bytes(ivs, i, aux_i, kidx, N, ps_est, pid, fb=0):
    """(bytes the other tracks' packets aux_i take in cue interval i, bytes left there for its picture);
    fb: bytes of metadata every frame carries besides its picture"""
    iv = ivs[i]
    nfr = (kidx[i + 1] if i + 1 < len(kidx) else N) - kidx[i]
    base = len(cluster_bytes(iv["t"], [ax_block(iv["t"], z) for z in sorted(aux_i, key=ax_order)]))
    return base, iv["end_pos"] - iv["pos"] - base - ps_est - nfr * ((12 if pid else 8) + fb) - 16


def balance_aux(ivs, aux_by, kidx, N, ps_est, pid, early_depth=8, fb=0):
    """Move other-track packets out of an interval with under ROOM_MIN bytes left for video: its earliest into
    the interval before (stored ahead of their time, as mkvmerge stores audio), else its latest into the one
    after, until it has ROOM_WANT and while the neighbour keeps ROOM_WANT. A neighbour short of that passes its
    own earliest on the same way, up to early_depth intervals back (one forward): a silent fade to black is
    several tight seconds in a row. 12-13: a near-silent second whose original audio took 4.8 kB got 16 kB of
    our constant-rate audio; a black second's original video took 2.4 kB. Packets only cross the boundary
    between two intervals, so each track's stay in time order. Returns the number moved."""
    moved = 0

    def room(j):
        return room_bytes(ivs, j, aux_by[j], kidx, N, ps_est, pid, fb)[1]

    def free(j, early, depth):
        nonlocal moved
        k = j - 1 if early else j + 1
        while room(j) < ROOM_WANT:
            if depth == 0 or not aux_by[j] or not 0 <= k < len(ivs):
                return False
            x = (min if early else max)(aux_by[j], key=lambda z: z[1])
            if not -32768 <= x[1] - ivs[k]["t"] <= 32767:
                return False
            aux_by[j].remove(x)
            aux_by[k].append(x)
            # a neighbour too small for ROOM_WANT even when empty passed x on with its own: x left j, the
            # neighbour holds no more than before, so there is nothing to take back (and x is not there to take)
            if room(k) < ROOM_WANT and not free(k, early, depth - 1) and x in aux_by[k]:
                aux_by[k].remove(x)
                aux_by[j].append(x)
                return False
            moved += 1
        return True
    for i in range(len(ivs)):
        if room(i) < ROOM_MIN and not free(i, True, early_depth):
            free(i, False, 1)
    return moved


def video_room(ivs, i, aux_i, kidx, N, ps_est, pid, secs, fb=0):
    """(bytes the other tracks' packets aux_i take in cue interval i, bits per second its picture may use;
    None under ROOM_MIN bytes: only floor_v's picture fits there, and it must not hold the chunk's rate down)"""
    iv = ivs[i]
    dur_i = secs(iv["end_t"] - iv["t"])
    base, vb = room_bytes(ivs, i, aux_i, kidx, N, ps_est, pid, fb)
    # no room for a picture still builds (build_chunk: the keyframe alone, then none); only other tracks that
    # overfill the interval on their own refuse (census 1482: a 4K second 159 bytes short of any picture)
    if dur_i <= 0 or base > iv["end_pos"] - iv["pos"]:
        raise Refuse("interval %d has no room for its other tracks (%d bytes)" % (i, iv["end_pos"] - iv["pos"] - base))
    return base, (vb * 8 / dur_i if vb >= ROOM_MIN else None)


# floor_v's pictures, tried in turn, dearest first: the interval's first frame held (every later frame a skip),
# smeared through 32 pixels, then 8, then black. 12-14 labs, 1 s of 1080p: 1903, 1619 and 1472 bytes
FLOORS = ("scale=32:-2", "scale=8:-2", "lutyuv=y=minval:u=(maxval+minval)/2:v=(maxval+minval)/2")
FREEZE = "split[flra][flrb];[flra][flrb]freezeframes=first=1:last=2147483647:replace=0"  # freezeframes takes two inputs


def floor_v(v, rung=0):
    """v for the last resort of an interval no normal picture fits (12-14: 1678 bytes where the original's
    picture, a near-black second, took about that): the donor's first frame of it held, smeared as FLOORS[rung]
    says, at the coarsest quantizer the encoder keeps its rate control at (the SPS does not change with any of
    it, and each keyframe carries its own encode's PPS). A still where the original was all but empty, never a stall."""
    f = dict(v, pre_vf=",".join(x for x in (v.get("pre_vf"), FLOORS[rung], FREEZE) if x))
    if v.get("enc") == "libx265":
        # wpp is a PPS flag (each keyframe sends its own encode's PPS): off, a skip frame costs ~40 bytes, not ~77
        f["x265"] = list(v.get("x265") or []) + ["qpmin=51", "wpp=0"]
    elif v.get("enc") == "libx264":
        f["x264"] = list(v["x264"]) + ["qpmin=51"]
    return f


def chunk_rate(ivs, i0, i1, tight, secs):
    """(bitrate, maxrate) of the video chunk of cue intervals [i0, i1); tight: video_room's rate of each (None:
    left to floor_v's picture, so not counted)"""
    rs = [(i, r) for i, r in zip(range(i0, i1), tight) if r is not None]
    if not rs:
        return 8.0 * ROOM_MIN, 8.0 * ROOM_MIN  # every interval takes floor_v's picture
    room = sum(r * secs(ivs[i]["end_t"] - ivs[i]["t"]) for i, r in rs)
    dur_c = secs(ivs[i1 - 1]["end_t"] - ivs[i0]["t"])
    maxr = 0.95 * min(r for _i, r in rs)
    # the chunk's own room: one static stretch no longer holds a long gap to its rate
    return min(0.9 * room / dur_c, 0.85 * maxr), maxr


def rate_runs(ivs, i0, i1, tight, secs):
    """[(a, b, bitrate, maxrate)]: chunk [i0, i1) cut into runs of consecutive intervals whose rooms stay within
    RUN_RATIO of each other, each with chunk_rate's rate of its own. One rate for the whole chunk is capped by its
    smallest room (12-21 phone test: a quiet second held 30 s of busy picture to 20-30% of the original's bytes);
    every interval starts with its own IDR, so a run is encoded on its own at no cost but an encoder start"""
    runs, a, lo, hi = [], i0, None, None
    for i, r in zip(range(i0, i1), tight):
        if r is not None and lo is not None and min(lo, r) < RUN_RATIO * max(hi, r):
            runs.append((a, i))
            a, lo, hi = i, None, None
        if r is not None:
            lo, hi = min(lo or r, r), max(hi or r, r)
    runs.append((a, i1))
    return [(a, b) + chunk_rate(ivs, a, b, tight[a - i0:b - i0], secs) for a, b in runs]


def chunk_report(ivs, ch, secs):
    return {"s": round(secs(ivs[ch["i1"] - 1]["end_t"] - ivs[ch["i0"]]["t"]), 1), "bps": int(ch["bps"]),
            "maxrate": int(ch["maxr"])}


def aux_block(S, i0, i1):
    """The other tracks' packets of cue intervals [i0, i1) of a long gap, a list per interval: one block.
    A copied track's are read from the replacement around the block. An encoded track's come from an
    encode that starts at least PRE_ROLL_S before the block, a whole number of encoder frames and of
    milliseconds (aux_step_ms) after the track's first packet of the gap. Every block's packets then get
    the times one encode of the whole gap gives them, and place() keeps each in the block of its
    interval only: the blocks join with no packet lost and none twice.
    A text subtitle track whose first block cannot be encoded is left out, as in a short gap. A sound track,
    or one that was encoded before, raises instead: the piece is tried again, the stretch never plays silent
    and the track gets no hole in the middle."""
    ivt, end_t, lay, tol, tk, secs = S.ivt, S.end_t, S.lay, S.tol, S.tk, S.secs

    def span(n):
        """(first tick of the block, tick after its last, first tick of the gap) of track n: what place() takes"""
        lo_n, hi_n, starts = lay.get(n) or (ivt[0], end_t, ivt)
        return (lo_n if i0 == 0 else starts[i0] - tol), (hi_n if i1 == len(ivt) else starts[i1] - tol), lo_n
    aux = []
    if S.rmap:
        sp = {n: span(n) for n in S.rmap}
        gp = window_packets(S.rm, min(secs(x[0]) + S.toffs[n] for n, x in sp.items()) - 1,
                            max(secs(x[1]) + S.toffs[n] for n, x in sp.items()) + 1, want=set(S.rmap.values()))
        for n, rn in S.rmap.items():
            if S.otracks[n]["type"] != 1 and (why := units_blocker(
                    kept_units(S.ahash, n, S.ivs[i0]["pos"], S.ivs[i1 - 1]["end_pos"]), S.otracks[n]["codec"], gp.get(rn, []))):
                raise ToolError("the donor's audio is refused for track %d: %s" % (n, why))  # as the short gap's copy is
            aux += [(n, tk(t - S.toffs[n]), d, None if du is None else tk(du)) for t, _k, d, du in gp.get(rn, [])]
    for t, idx in S.aux_enc:
        n, s = t["number"], S.strat[t["number"]]
        if s["strategy"] == "none":
            continue
        lo_b, hi_b, lo_n = span(n)
        step = aux_step_ms(t) if t["type"] == 2 else 1
        ms = max(0, int((secs(lo_b - lo_n) - PRE_ROLL_S) * 1000)) // step * step
        # a second past a block with another after it: its last packet is whole, the next block's are left out below
        over = 0.1 if i1 == len(ivt) else 1.0
        out = S.tmp("aux_%d_%d.mkv" % (n, i0))
        try:
            pk, differs = S.aux_make(t, idx, secs(lo_n) + S.off + ms / 1000, secs(hi_b - lo_n) - ms / 1000 + over, out)
        except ToolError as e:
            if n in S.aux_made or t["type"] == 2:  # plan()'s trials passed: this block's encode failed, not the track
                raise ToolError("the donor's track %d fails in its block: %s" % (n, e)) from e  # the donor's fault: the next release
            s["strategy"] = "none"
            S.rep.setdefault("unmatched", []).append(
                {"track": n, "codec": t["codec"], "lang": t["lang"], "why": [str(e)[:200]]})
            continue
        finally:
            _rm_quiet(out)
        S.aux_made.add(n)
        note = "AudioSpecificConfig differs from the original's"
        if differs and note not in s["notes"]:
            s["notes"].append(note)
        # ffmpeg's times are whole milliseconds from the encode's start: the same packet gets the same tick
        # whichever block's encode made it
        # shortcut: an HE-AAC block after the first starts from a rounded tick, so about 1 gap in 100 of over 15 minutes
        # (estimated for 300 s blocks; the start ramp adds up to 5 block edges per gap, about twice as many for 20 min)
        # loses or doubles one 43 ms frame between two blocks; start each on the first one's grid if it is ever heard
        us = [(n, lo_n + tk((ms + round(ts_ * 1000)) / 1000), data, None if du is None else tk(du))
              for ts_, data, du in pk]
        if t["codec"] == "A_TRUEHD":
            for i, at in ((i0, lo_b), (i1, hi_b)):
                if 0 < i < len(ivt):  # another block meets this one there
                    us = thd_group(S.thd_edges, (n, i), us, at)
        aux += us
    by = [[] for _ in range(i0, i1)]
    for x in aux:
        i = place(x[0], x[1], lay, ivt, end_t, tol, x[2], S.edge)
        if i is not None and i0 <= i < i1:
            by[i - i0].append(x)
    if i1 == len(ivt):  # the block that ends the gap: its last packet of a DTS-HD MA track carries the reset
        add_dts_reset(by, getattr(S, "dts_reset", ()))
    for i in range(i0, i1):
        by[i - i0] += S.kept_by[i]
    return by


def aux_fill(S, c):
    """long gap, or short with a live ramp: the block of chunk c is in S.aux_by, made now when it is not there. The AUX_KEEP blocks
    used last stay (S.aux_have, oldest first): a viewer who seeks leaves a block half built and comes
    back to it. Returns the block's index."""
    b = S.aux_of[c]
    if b in S.aux_have:
        S.aux_have.remove(b)
    else:
        t0 = time.time()
        seen = S.__dict__.setdefault("aux_seen", set())
        while True:
            i0, i1 = S.aux_blocks[b][:2]
            with live_audio(getattr(S, "live", False)):
                S.aux_by[i0:i1] = by = aux_block(S, i0, i1)
            # a long gap's packets are known only now (the plan balanced a short gap's): move some next door where an
            # interval has no room for a picture (12-14, 1464: 1678 bytes for 1 s of 1080p left by its audio)
            kx, nn = S.kidx[i0:i1], S.kidx[i1] if i1 < len(S.kidx) else S.N
            balance_aux(S.ivs[i0:i1], by, kx, nn, S.ps_est, S.pid, fb=S.fb)
            nb = S.aux_blocks[b + 1] if b + 1 < len(S.aux_blocks) else None
            # an interval still short of room has no neighbour inside this block to borrow from (a ramp block can be one
            # chunk): the next block, when none has been made, joins it and the two are balanced as one
            # shortcut: a next block made first (a viewer who seeked) stays apart, its edge tight as a 300 s block's was
            if not nb or nb[0] != i1 or nb[2] == nb[3] or b + 1 in seen or all(
                    room_bytes(S.ivs, i, by[i - i0], S.kidx, S.N, S.ps_est, S.pid, S.fb)[1] >= ROOM_MIN for i in range(i0, i1)):
                break
            S.aux_by[i0:i1] = [[] for _ in range(i0, i1)]
            S.aux_blocks[b], S.aux_blocks[b + 1] = (i0, nb[1], S.aux_blocks[b][2], nb[3]), (nb[1], nb[1], nb[3], nb[3])
            for c in range(nb[2], nb[3]):
                S.aux_of[c] = b
        seen.add(b)
        if getattr(S, "clock", None) is not None:
            S.clock["aux_wall"] = S.clock.get("aux_wall", 0.0) + time.time() - t0  # the piece line shows what a block cost
    S.aux_have.append(b)
    if not getattr(S, "aux_keep", False):
        for old in S.aux_have[:-AUX_KEEP]:
            aux_drop(S, old)
    return b


def aux_drop(S, b):
    i0, i1 = S.aux_blocks[b][:2]
    S.aux_by[i0:i1] = [[] for _ in range(i0, i1)]
    S.aux_have.remove(b)


def cue_index(refs, video, index, keys=()):
    """the entries of a block index (in file order) that cue_patches reads: the blocks at a time a cue
    names, and each cluster's first block and first picture. The rest of a long gap's index is millions
    of entries nobody reads."""
    want = {(r["track"], r["t"]) for r in refs} | {(video, t) for t in keys}
    out, last, last_v = [], None, None
    for e in index:
        cp, tr = e[0], e[3]
        if (tr, e[4]) in want or cp != last or (tr == video and cp != last_v):
            out.append(e)
        last = cp
        if tr == video:
            last_v = cp
    return out


def share_ids(of, nf, refs, codec, nals, pid, lat=None):
    """(ids for set_ids, why not as a list) of an encode whose SPS fields nf the original's SPS fields of decodes"""
    w = sps_share_why(of, nf, refs, lat)
    ids = dict(pid, sps=of.get("sps_id"), share=True)
    if not w and nf["num_st_rps"] < of["num_st_rps"]:
        ids.update(rps=of["log2_max_poc_lsb"], pps2=next((k for k in PPS_RPS_IDS if k not in ps_ids(codec, nals)[2]), None))
        if ids["pps2"] is None:
            w = ["the original uses every PPS id of 7..14"]
    return ids, w


def og_open_why(o, ifr, N, k_last):
    """(n, plan, why): what og_setup needs of the original's SPS `o` and its non-IDR I `ifr` alone (no encode), and why a
    stretch of N pictures with k_last in front of the last cue cannot end at that I; known before the sound is encoded"""
    n = h264_open_n(ifr, o["fn_bits"], 1)
    last = N - k_last
    if n > last:
        return n, None, ("the I at the end of the gap has frame_num %d: our last IDR must lie %d pictures before it, the last cue "
                         "interval holds %d (a gap with no frame_num break needs a longer last interval)" % (ifr["frame_num"], n, last))
    plan = h264_open_plan(n, o["fn_bits"], o["poc_type"], o.get("poc_bits", 0), ifr)
    if plan is None:
        return n, None, ("the I at the end of the gap (frame_num %d, POC lsb %s) cannot follow %d of our pictures in picture order count" % (
            ifr["frame_num"], ifr.get("poc_lsb"), n))
    return n, plan, None


def og_setup(v, pv, h264c, ifr, repl, r_start, tmp, N, k_last, notes, run=None):
    """(ids, og dict, xkey) of an H.264 stretch that ends at a non-IDR I picture (h264c: h264_ctx of it, ifr: h264_open_i):
    our frame pictures run under the original's SPS (our SPS is dropped, our PPS points at it: see og_au), every one a
    reference picture (-bf 0), with a forced IDR xkey (a slot, None when the last cue's own IDR is the one) so
    that the frame_num run ends one short of the I's. OrigRefuse (JoinRefuse) when it cannot."""
    run = run or globals()["run"]
    o = h264c["sps"]
    v.update(bf=0, nvenc=None)
    probe_out = tmp("og_probe.mkv")
    try:
        run(video_cmd(v, repl, r_start, 1.0, 2e6, 4e6, 4e6, [], probe_out, frames=3))
        ours = parse_cp("V_MPEG4/ISO/AVC", next(iter(MkvLayout(probe_out).tracks.values()))["private"])
    except (ToolError, IndexError, ValueError, StopIteration) as e:
        raise ToolError("the open-GOP probe encode failed: %s" % str(e)[-120:]) from None
    finally:
        _rm_quiet(probe_out)
    sp = next((x for x in ours["nals"] if x and x[0] & 0x1F == 7), None)
    pp = next((x for x in ours["nals"] if x and x[0] & 0x1F == 8), None)
    if sp is None or pp is None:
        raise ToolError("the open-GOP probe encode wrote no SPS and PPS")
    our_sp, our_pp = h264_sps_info(sp), fake_il_pps_try(pp)
    if our_pp is None:
        raise ToolError("our PPS cannot be read")
    why = og_share_why(o, our_sp, our_pp, h264_pps_info(pp).get("t8x8", 0))
    if why:
        raise JoinRefuse("the picture at the end of the gap is not an IDR and our stretch cannot run under the original's SPS: " + why)
    n, plan_ok, why = og_open_why(o, ifr, N, k_last)
    if why:
        raise JoinRefuse(why)
    sps_id = h264_sps_info(h264c["sps_nal"]).get("sps_id")
    pps_ids = ps_ids("V_MPEG4/ISO/AVC", pv["nals"])[2]
    ids = {"sps": sps_id, "pps": free_id(pps_ids, PPS_REWRITE_IDS), "share": True}
    notes.append("the original's SPS (non-IDR I at the end, frame_num %d: IDR %d pictures before it)" % (ifr["frame_num"], n))
    og = {"o": o, "ours": our_sp, "pps": our_pp, "n": n, "i": ifr}
    return ids, og, (N - n if n < N - k_last else None)


def og_au(S, data: bytes, fn: int, lsb):
    """a length-prefixed access unit of our encode under the original's SPS: our SPS is dropped, our PPS gets the free id
    and the original's SPS id, each slice its PPS id, frame_num and POC lsb (h264_restamp)"""
    og, n, out = S.v["og"], S.nal_len, []
    for x in split_nals(data, n):
        if not x:
            continue
        t = x[0] & 0x1F
        if t == 7:
            continue
        if t in (1, 5):
            out.append(h264_restamp(x, og["ours"], og["pps"], og["o"], S.pid["pps"], fn, lsb))
        elif t not in (6, 8):  # our SEI belongs to our own stream, our PPS goes in front of every keyframe (og_pre)
            out.append(x)
    return length_prefixed(out, n)


def share_sps(v, vt, pv, pid, repl, r_start, tmp, notes, run=None, gpu=None):
    """(ids, shared, bytes our sets take at a keyframe) of an HEVC stretch: when a 3-frame probe writes slices
    the original's SPS decodes, the stretch keeps that encode and sends no VPS or SPS (ids["share"]); else it
    is encoded as before, with its own sets under other ids. `gpu`, the GPU's encoder when one may be used,
    is tried first with the QSV_SHARE settings for an original it may have written (it is fast, and
    libx265 never puts reference sets in an SPS); then libx265, when v["enc"] is it, with what x265_match
    reads off the original's SPS. v's enc, preset, x265 and nvenc are left as the encode that keeps the SPS,
    or as they came with no parameter lists."""
    run = run or globals()["run"]
    osps = [n for n in pv["nals"] if (n[0] >> 1) & 0x3F == 33]
    est = 250
    try:
        of = hevc_sps_fields(osps[0]) if len(osps) == 1 else {"stop": "%d SPSs in the original" % len(osps)}
    except (IndexError, ValueError):
        of = {"stop": "the original's SPS cannot be read"}
    enc0, preset0 = v["enc"], v.get("preset")
    v.pop("bf", None)
    v.pop("qsv_level", None)
    tries, whys, key = [], [], None
    gpus = (gpu,) if isinstance(gpu, str) else tuple(gpu or ())  # every GPU that opens, fastest first
    gpus = tuple(g for g in gpus if g == "hevc_qsv")  # the only GPU encoder there is
    kit = {g: (QSV_SHARE, _QSV_SHARED, qsv_may_share) for g in gpus}
    for g in gpus:
        sets, cache, may = kit[g]
        if may(of):
            key = (osps[0], v["w"], v["h"], v["pix_fmt"])
            known = cache.get(key, False)
            if known is None:
                whys.append("no GPU setting writes it")
            tries += [(g, None, [], s) for s in ((known,) if known else sets if known is False else ())]
        elif not of.get("stop"):
            whys.append("the GPU's encoder cannot write it (%d-pixel trees, %d reference sets)" % (
                1 << (of["log2_min_cb"] + of["log2_diff_max_min_cb"]), of.get("num_st_rps", 0)))
    if enc0 == "libx265":
        x, why = x265_match(of)
        if why:
            whys.append(why)
        else:
            tries.append(("libx265", preset0, x, None))
    elif of.get("stop"):
        whys.append(of["stop"])
    nv_compared, nv_failed = dict.fromkeys(gpus, 0), dict.fromkeys(gpus, False)
    last_nv = {g: max(i for i, t in enumerate(tries) if t[0] == g and t[3] is not None) for g in gpus
               if any(t[0] == g and t[3] is not None for t in tries)}
    for i, (enc, preset, x, s) in enumerate(tries):
        if s is not None and nv_failed[enc]:
            continue  # the GPU did not encode (its sessions taken, a driver fault): the others fail so too
        v.update(enc=enc, preset=preset, x265=x, nvenc=s)
        nf, ours = probe_sps(v, vt, repl, r_start, tmp, run)
        ids, w = share_ids(of, nf, next((int(p[4:]) for p in x if p.startswith("ref=")), None), vt["codec"], pv["nals"], pid,
                           lat=s[1] if enc == "hevc_qsv" and s is not None else None)  # hevc_qsv: a picture waits for at most its -bf
        if not w:
            try:
                est = len(set_ids(vt["codec"], length_prefixed(ours["nals"], pv["nal_len"]), pv["nal_len"], ids))
            except (ToolError, ValueError) as e:
                w = ["our sets cannot point at the original's SPS: %s" % e]
        if s is not None:
            sets, cache, _ = kit[enc]
            nv_failed[enc] = nv_failed[enc] or bool(nf.get("failed"))
            nv_compared[enc] += not nf.get("failed")
            if w and nv_compared[enc] == len(sets):
                cache[key] = None  # every setting compared and none kept it: not probed again for this format
        if not w:
            if s is not None:
                kit[enc][1][key] = s
            notes.append("the original's SPS" + (" (GPU %s)" % " ".join(map(str, s)) if s else ""))
            return ids, True, est
        if s is None or i == last_nv[enc] or nv_failed[enc]:  # the CPU's try or the last GPU one: its reason stands
            whys.append(("GPU: " if s is not None else "") + "; ".join(w[:6]))
    v.update(enc=enc0, preset=preset0, x265=[], nvenc=None)
    if enc0 == "hevc_qsv":
        whys.append(qsv_level_fit(v, of, vt, repl, r_start, tmp, run))
        if not of.get("stop"):
            whys.append(qsv_own_fit(v, of, vt, repl, r_start, tmp, run))
    notes.append("own SPS: " + "; ".join(whys))
    return pid, False, est


def probe_sps(v, vt, repl, r_start, tmp, run):
    """(SPS fields, codec private or None) of a 3-frame encode of the stretch under v"""
    probe_out = tmp("sps_probe.mkv")
    try:
        run(video_cmd(v, repl, r_start, 1.0, 2e6, 4e6, 4e6, [], probe_out, frames=3))
        ours = parse_cp(vt["codec"], next(iter(MkvLayout(probe_out).tracks.values()))["private"])
        nsps = [n for n in ours["nals"] if (n[0] >> 1) & 0x3F == 33]
        return (hevc_sps_fields(nsps[0]) if len(nsps) == 1 else {"stop": "%d SPSs" % len(nsps)}), ours
    except ToolError as e:  # the encoder refused the parameters, or the GPU is busy: the next try
        return {"stop": "the matched encode failed: %s" % str(e)[-120:], "failed": True}, None
    except (IndexError, ValueError, KeyError, StopIteration):
        return {"stop": "its SPS cannot be read"}, None
    finally:
        _rm_quiet(probe_out)


def qsv_level_fit(v, of, vt, repl, r_start, tmp, run) -> str:
    """set v["qsv_level"] to the original's level when hevc_qsv writes it (with the high tier from level 4), and
    say which. Left to itself the encoder picks the tier by each piece's maxrate (main under the level's limit),
    so one stretch carried two SPSs and a decoder reinitialised at every switch (lab F6 3690: 5 switches where 2
    are needed, Plex stopped at 651 of 804 frames); -level 51 -tier high wrote high/153 at 26-50 Mbps alike"""
    li = of.get("level_idc") or 0
    lv = li // 3 if li % 3 == 0 and li // 3 in HEVC_LEVELS else None
    if lv is None:
        return "level as the encoder sets it (the original's level_idc %d)" % li
    key = (lv, v["w"], v["h"], v["pix_fmt"])
    ok = _QSV_LEVEL_OK.get(key)
    if ok is None:
        v["qsv_level"] = lv
        nf, _ = probe_sps(v, vt, repl, r_start, tmp, run)
        ok = nf.get("level_idc") == li and (lv < 40 or nf.get("tier") == 1)
        if not nf.get("failed"):  # a busy GPU's failed probe is not kept
            _QSV_LEVEL_OK[key] = ok
    if not ok:
        v.pop("qsv_level", None)
        return "level as the encoder sets it (it would not write %d.%d)" % (lv // 10, lv % 10)
    v["qsv_level"] = lv
    return "level %d.%d%s" % (lv // 10, lv % 10, ", high tier" if lv >= 40 else "")


def qsv_own_fit(v, of, vt, repl, r_start, tmp, run) -> str:
    """set v["bf"] to the deepest hevc_qsv B-picture setting whose reorder and picture buffer the original's SPS
    allows, and say which. A demuxer sizes its reorder delay from the stream's first SPS (the original's, in the
    codec private): a stretch reordering deeper makes ffmpeg guess a decode time past a presentation time and
    rewrite that frame's time, so a stream copy (Plex's direct stream) shows one frame twice and drops the next
    (gate 2576: reorder 3 under an original's 2; lab 2602: -bf 2 writes 1, -bf 0 writes 0)"""
    key = (of["reorder"], of["dpb"], _latency(of), v["w"], v["h"], v["pix_fmt"], v.get("qsv_level"))
    bf = _QSV_OWN_FIT.get(key, False)
    if bf is False:
        bf, probed = 0, False  # no B-picture fits any original that has P-pictures
        for b in QSV_OWN_BF:
            v["bf"] = b
            nf, _ = probe_sps(v, vt, repl, r_start, tmp, run)
            probed = probed or not nf.get("failed")
            # hevc_qsv writes no latency bound; with -bf b (adaptive B off) a picture waits for at most the b before it
            if not nf.get("stop") and not reorder_why(of, nf, lat=b):
                bf = b
                break
        if probed:  # a busy GPU's failed probes are not kept
            _QSV_OWN_FIT[key] = bf
    v["bf"] = bf
    return "B-pictures %s (original's reorder %d, picture buffer %d)" % (bf, of["reorder"], of["dpb"])


def release(S):
    """close what a plan left open after its rebuild (the replacement an MP4 plan reads its samples from); None or a plan without any: nothing"""
    lay = getattr(getattr(S, "nal", None), "lay", None)
    if lay is not None:
        lay.f.close()


def plan(a, rep, work):
    """decide everything the chunks of one rebuild share (alignment, per-track strategy, the other tracks'
    packets, the video's byte room and rate per chunk); no video is encoded here.

    A gap longer than AUX_BLOCK_S (or a short one with a live ramp: `fast` below) is not read or encoded here at all: its first piece must not wait for
    work that grows with the gap. The other tracks' packets are made block by block and each chunk's rate
    with its block, when build_chunk first needs them (aux_block). Its picture is encoded: a copy needs
    every keyframe of the gap checked against the cues before the first piece."""
    from . import avistitch, mp4stitch
    if mp4stitch.is_mp4(a.orig):
        return mp4stitch.plan(a, rep, work)
    if avistitch.is_avi(a.orig):
        return avistitch.plan(a, rep, work)
    due = []  # the steps started early whose own turn has come: their failure goes before that of any later step
    try:
        with live_audio(getattr(a, "at", None) is not None), ThreadPoolExecutor(2) as ex:
            return _plan(a, rep, work, ex.submit, due)
    except Exception:
        for f in due:
            f.result()
        raise


def _plan(a, rep, work, beside, due):
    """plan() for a Matroska original. beside(f, *args) starts f in a thread and returns its future: a step that only
    waits for ffmpegs of its own runs beside the rest, since a viewer waits. due: see plan()."""
    from . import copied
    orig = open_layout(a.orig)
    sc = orig.scale
    tk = lambda s: round(s * NS / sc)  # noqa: E731
    secs = lambda t: t * sc / NS  # noqa: E731
    otr = list(orig.tracks.values())  # in file order, as ffprobe and ffmpeg count them
    vt = next((t for t in otr if t["type"] == 1), None)
    if vt is None or vt["codec"] not in ("V_MPEG4/ISO/AVC", "V_MPEGH/ISO/HEVC", "V_AV1", "V_MPEG2", "V_VP9"):
        raise Unsupported("video codec %s" % (vt or {}).get("codec"))
    ramp = live_ramp(a, vt)
    vcues = orig.vcues()
    if getattr(a, "at", None) is not None:
        # a live rebuild names the byte range: both ends must be video cue clusters
        ca = next((c for c in vcues if c[1] == a.at), None)
        cb = next((c for c in vcues if c[1] == a.to), None)
    else:
        ca, cb = find_cue(vcues, tk(a.t0)), find_cue(vcues, tk(a.t0 + a.len))
        if cb:  # an end whose picture cannot be joined (open GOP) moves on to a cue whose picture can
            cb = next((c for c in vcues if cb[0] <= c[0] <= cb[0] + tk(JOIN_CAP_S) and not join_why(orig, c[1])), cb)
    if not ca or not cb or cb[1] <= ca[1] or cb[0] <= ca[0]:  # cues at one time: a gap of no length, divided by below
        raise OrigRefuse("no video cue pair around the requested gap")
    A, B = ca[1], cb[1]
    gap_s = secs(cb[0] - ca[0])
    long_gap = gap_s > AUX_BLOCK_S
    cA, cB = secs(ca[0]), secs(cb[0])
    pos = [p for p in vcues if A <= p[1] <= B]
    ivs = [dict(pos=p, t=t, end_pos=pos[i + 1][1], end_t=pos[i + 1][0]) for i, (t, p) in enumerate(pos[:-1])]
    if not ivs:
        raise OrigRefuse("gap holds no cue interval")
    lost = bool(a.lost or a.synth_lost)
    src = a.orig
    if a.synth_lost:
        src = os.path.join(work, "lost.mkv")
        lost_copy(a.orig, src, A, B)
        orig = open_layout(src)
    truth = None if a.lost else orig if not a.synth_lost else open_layout(a.orig)  # the same file: one parse; when lost, the real gap is only used for the report
    vtn = vt["number"]
    ivt = [iv["t"] for iv in ivs]
    end_t = ivs[-1]["end_t"]
    nxt = next(orig.clusters(B, orig.end, strict=False), None)
    after = [(tr, t) for tr, t, *_ in nxt[3]] if nxt else []
    after_v = [(t, d) for tr, t, _k, d, _du in nxt[3] if tr == vtn] if nxt else []
    ogap = {}
    if truth:
        for _p, _e, _ts, bl in truth.clusters(A, B):
            for tr, t, _k, d, _du in bl:
                ogap.setdefault(tr, []).append((t, hashlib.sha1(d).digest()))

    def layout_of(m):
        return aux_layout([[(tr, t) for _p, _e, _ts, bl in m.clusters(iv["pos"], iv["end_pos"]) for tr, t, *_ in bl]
                           for iv in ivs], after, vtn, ivt, end_t)
    rep.update({"result": "running", "A": A, "B": B, "gap_seconds": round(gap_s, 3), "cue_count": len(ivs),
                "tracks": [{k: (v if k != "private" else len(v)) for k, v in t.items()} for t in otr],
                "original_clusters_in_gap": sum(1 for _ in truth.clusters(A, B)) if truth else None})
    laps, t_lap = rep.setdefault("plan_laps", {}), [time.monotonic()]

    def lap(name):  # seconds per plan step, for the live rebuild's log (f3: 17 s planned with no breakdown)
        t_lap.append(time.monotonic())
        laps[name] = round(t_lap[-1] - t_lap[-2], 1)
        log.info("plan lap %s %.1f s", name, laps[name])
    lap("layout")
    tail = min(20.0, secs(orig.duration) - cB - 1.0) if orig.duration else 0.0
    find = beside(functools.partial(find_offset, early=getattr(a, "fit_pre", None)), src, a.repl, cA, cB, tail, rep) if a.repl and a.synth_shift is None else None
    ostreams = ffprobe_json(src, "-show_streams").get("streams", [])
    lap("probe_orig")
    okind = {1: "video", 2: "audio", 17: "subtitle"}
    oprof = {}
    for ty in (1, 2, 17):
        for s, t in zip([x for x in ostreams if x.get("codec_type") == okind[ty]], [x for x in otr if x["type"] == ty]):
            oprof[t["number"]] = s
    ovs = oprof.get(vtn, {})
    for t in otr:  # implicit HE-AAC is encoded as HE-AAC too (a plain AAC stretch decodes at the core rate, 19 ms late, under it)
        if t["type"] == 2 and (r := sbr_rate(t, oprof.get(t["number"]))):
            t["orate"] = r
    if lost:
        stats, ovid, lay = lost_model(orig, otr, vt, ovs, vcues, ca, A, ivt, end_t, after, after_v, gap_s, rep)
        if truth:
            tv = {t for t, _h in ogap.get(vtn, [])}
            tl = layout_of(truth)
            tst, _n = gap_stats(truth, A, B)
            rep["lost"]["vs_truth"] = {
                "frames_missing": len(tv - set(ovid)), "frames_extra": len(set(ovid) - tv),
                "layout_ms": {tr: [round((lay[tr][0] - tl[tr][0]) * sc / 1e6), round((lay[tr][1] - tl[tr][1]) * sc / 1e6)]
                              for tr in tl if tr in lay},
                "bytes": {tr: [int(stats.get(tr, [0])[0]), x[0]] for tr, x in tst.items()}}
    else:
        stats, _n = gap_stats(orig, A, B)
        ovid = [t for t, _h in ogap.get(vtn, [])]
        lay = layout_of(orig)
    tol = max(1, tk(0.002))
    rep["aux_lead_ms"] = {tr: round((ivt[0] - lo) * sc / 1e6) for tr, (lo, _h, _s) in lay.items()}

    # ---- replacement
    repl = a.repl
    if a.synth_shift is not None:
        repl = os.path.join(work, "synth.mkv")
        dur = cB - a.synth_shift + 60
        if not a.synth_copy and not cpu_encode():  # a lab-only proxy of the original, encoded in software
            raise OrigRefuse(CPU_OFF)
        if a.synth_copy:
            cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", str(a.synth_shift), "-i", a.orig, "-t", "%.3f" % dur,
                   "-map", "0:v", "-map", "0:a", "-map", "0:s?", "-c", "copy", "-avoid_negative_ts", "make_zero", repl]
        else:
            cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", str(a.synth_shift), "-i", a.orig, "-t", "%.3f" % dur,
                   "-map", "0:v:0", "-map", "0:a:0", "-vf", "scale=-2:720", "-c:v", "libx264", "-crf", "23",
                   "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "2", "-b:a", "128k", repl]
        run(cmd, timeout=ENC_TIMEOUT_S[0] + ENC_TIMEOUT_S[1] * dur)
        rep["synth"] = {"shift": a.synth_shift, "copy": bool(a.synth_copy)}
    if not repl:
        raise Refuse("--repl is required without --synth-shift")
    lap("orig_rest")
    rstreams = ffprobe_json(repl, "-show_streams").get("streams", [])
    lap("probe_donor")
    rm = None
    try:
        rm = MkvLayout(repl)
    except Unsupported:
        pass
    lap("donor_layout")

    # ---- align
    off = find.result() if find else find_offset(src, repl, cA, cB, tail, rep)
    lap("audio_offset")
    log.info("align reads (s): %s", " ".join("%.1f" % r[3] for r in (rep.get("align") or {}).get("reads", [])))
    # the packet hashes need only `off`: they run beside video_align (ffmpeg, by path; each layout handle has one reader)
    rvs = [s for s in rstreams if s.get("codec_type") == "video"]
    rv = rvs[0] if rvs else {}
    alike = getattr(a, "pictures", False) and rm and all(rv.get(k) == ovs.get(k) for k in ("codec_name", "width", "height", "pix_fmt"))
    far, waits = None, getattr(a, "waits", None)  # why its pictures are not tried, known before anything is read for them
    if alike:
        far = "a viewer waits in the stretch" if waits and waits() else copied.too_far(copied.span(rm, cA + off, cB + off), None)
    (voff, vmargin), looks, *hs = side_by_side(
        lambda: video_align(src, repl, clear_end(cA), off, big=vt["w"] > GPU_SHRINK_W),
        lambda: copied.looks(src, repl, cA, cB, tail, off, vt["w"] > GPU_SHRINK_W) if alike and not far else ([], []),
        *([lambda: window_packets(orig, cA - HASH_WINDOW_S, cA, hashed=True),
           lambda: window_packets(rm, cA - HASH_WINDOW_S + off - 3, cA + off + 3, hashed=True)] if rm else []))
    ohash, rhash = hs or ({}, {})
    lap("video_align")
    rep["video_align"] = {"offset_s": None if voff is None else round(voff, 4), "margin": round(vmargin, 3),
                          "audio_minus_video_ms": None if voff is None else round((off - voff) * 1000, 1)}
    if copied.clear(voff, vmargin, off):
        looks[0].append(voff)
    if not (voff is not None and abs(voff - off) <= 0.25):  # else the offset was measured on the pictures themselves
        rep.setdefault("warnings", []).append("video alignment unusable; using the audio offset for video")
        voff = off
    fit = fit_beside(a, beside, (repl, A, round(voff, 3), (vt["w"], vt["h"])),
                     (src, repl, cA, voff, (vt["w"], vt["h"]), ovs, rv, rep))
    # off and voff pair the files' times as ffmpeg's -ss counts them, from each file's start; the original's own (block)
    # times run its start later, so a seek into the donor for one of them takes it off (lab 2891, 2896: 84 ms)
    so = _mkv_start(orig)

    # ---- per track: choose the replacement track and the strategy
    kept, kept_by = kept_subs(otr, getattr(a, "subs", None), ivs, B)
    ended = ended_audio(otr, lay, kept)
    for n in ended:  # nothing of it in the gap: an empty range, so no default takes the whole gap
        lay[n] = (ivt[0], ivt[0], [ivt[0]] * len(ivt))
    rsel, used = {}, {2: set(), 17: set()}
    for t in otr:
        ty = t["type"]
        if ty == 1:
            rsel[t["number"]] = (0, "")
        elif t["number"] in kept or t["number"] in ended:  # an ended track takes no donor stream from a track that has a gap to fill
            rsel[t["number"]] = (None, "")
        elif ty == 2:
            op = oprof.get(t["number"]) or {}
            i, note = pick_stream(rstreams, "audio", t["lang"], used[2], op.get("codec_name"),
                                  och=int(op.get("channels") or 0) or None,
                                  ocomment=_is_comment(op), olossless=_is_lossless(op))
            rsel[t["number"]] = (i, note)
            if not note:  # a stand-in for a language the donor lacks does not take that track from ours of its language
                used[2].add(i)
        elif ty == 17:
            i, note = pick_stream(rstreams, "subtitle", t["lang"], used[17], text_only=t["codec"] in TEXT_SUBS)
            rsel[t["number"]] = (i, note)
            used[17].add(i)
    rtr = list(rm.tracks.values()) if rm else []  # in file order too: the picked indexes are ffprobe's
    strat = {t["number"]: {"track": t["number"], "type": okind.get(t["type"], t["type"]), "codec": t["codec"],
                           "lang": t["lang"], "strategy": "none", "loses": [], "notes": []} for t in otr}
    copy_pk = {}
    lap("hashes")
    rmap, toffs, rframes = {}, {}, {}
    raud = [x for x in rstreams if x.get("codec_type") == "audio"]
    for t in otr:
        n, s = t["number"], strat[t["number"]]
        if n in kept:
            s["strategy"] = "keep"
            continue
        if n in ended:
            s["notes"].append("the track ended before the gap: nothing to fill")
            continue
        idx, note = rsel[n]
        if note:
            s["notes"].append(note)
        if idx is None:
            continue
        rt = [x for x in rtr if x["type"] == t["type"]]
        if t["type"] == 1 and getattr(a, "video_copy", True) is False:
            s["notes"].append("copy not tried: the pieces written before are encoded")
        elif t["type"] == 1 and n != vtn:
            s["notes"].append("copy not tried: a further video track is encoded")
        elif t["type"] == 1 and long_gap:
            s["notes"].append("copy not tried: a gap this long is built piece by piece, and a copy needs all of "
                              "its keyframes read first")
        elif rm and idx < len(rt) and rt[idx]["codec"] == t["codec"] and n in ohash and not getattr(a, "no_hash_copy", False):
            rn = rt[idx]["number"]
            d = match_offsets(ohash[n], rhash.get(rn, []), off)
            if len(ohash[n]) >= COPY_MIN_PKTS[t["type"]] and d:
                m = statistics.median(d)
                good = sum(1 for x in d if abs(x - m) < 0.002)
                s["match"] = round(good / len(ohash[n]), 3)
                if good / len(ohash[n]) >= COPY_MIN_MATCH:
                    rmap[n], toffs[n] = rn, m
                    s["strategy"] = "copy"
                    continue
        if (t["type"] == 2 and rm and not long_gap and idx < len(rt) and idx < len(raud)
                and frame_donor_ok(t, rt[idx], oprof.get(n), raud[idx])):
            rframes[n] = rt[idx]["number"]  # rung 1b, once the alignment is known
            s["strategy"] = "frames"
            continue
        s["strategy"] = "encode"
    # copy: read the replacement's packets for the gap, check the video keyframes line up
    # (a long gap: the other tracks' packets are read block by block, see aux_block)
    if rmap and not long_gap:
        lo = min(toffs.values()) + cA - 1
        hi = max(toffs.values()) + cB + 1
        gp = window_packets(rm, lo, hi, want=set(rmap.values()))
        for n, rn in rmap.items():
            toff, pk = toffs[n], gp.get(rmap[n], [])
            if orig.tracks[n]["type"] == 1:
                keys = [i for i, p in enumerate(pk) if p[1]]
                bounds = [t for t in [iv["t"] for iv in ivs] + [ivs[-1]["end_t"]]]
                cut = []
                for bt in bounds:
                    c = [i for i in keys if abs(pk[i][0] - toff - secs(bt)) <= 0.002]
                    cut.append(c[0] if c else None)
                if None in cut:
                    strat[n]["strategy"] = "encode"
                    strat[n]["notes"].append("copy impossible: replacement has no keyframe at every cue time")
                    continue
                copy_pk[n] = [[(tk(pk[i][0] - toff), pk[i][1], pk[i][2]) for i in range(cut[j], cut[j + 1])]
                              for j in range(len(ivs))]
            else:
                if (why := units_blocker(kept_units(getattr(a, "ahash", None), n, ivs[0]["pos"], B), orig.tracks[n]["codec"], pk)):
                    strat[n]["strategy"] = "encode"
                    strat[n]["notes"].append("copy not used: " + why)
                    continue
                copy_pk[n] = [(n, tk(t - toff), d, None if du is None else tk(du)) for t, _k, d, du in pk]
    for n, s in strat.items():
        if s["strategy"] == "copy" and n not in copy_pk and not long_gap:
            s["strategy"] = "encode"

    # ---- video spec and encode-side facts
    lap("tracks")
    hdr = hdr_meta(src)
    lap("hdr")
    vt = stretch_ps(orig, vt, A, after_v[0][1] if after_v else b"")
    pv = parse_cp(vt["codec"], vt["private"])
    nal_len = pv["nal_len"]
    h264c = h264_ctx(pv["nals"], after_v[0][1], nal_len) if vt["codec"] == "V_MPEG4/ISO/AVC" and after_v else None
    dropped, kept_lead, bpatch, why_b = junction_at_b(vt["codec"], nal_len, after_v, h264c)
    og_i = None  # a non-IDR I at the end of an H.264 stretch (an open GOP): its frame_num and POC
    if vt["codec"] == "V_MPEG4/ISO/AVC" and not why_b and after_v and first_picture_nal(vt["codec"], after_v[0][1], nal_len) != 5:
        og_i = h264_open_i(after_v[0][1], nal_len, h264c)
    target = sorted(set(ovid) | set(dropped))
    slot_of = {t: i for i, t in enumerate(target)}
    if any(t not in slot_of for t in ivt[1:]):
        raise ToolError("a cue time inside the gap is not a frame time")
    kidx = [0] + [slot_of[t] for t in ivt[1:]]
    if kept_lead and not why_b and min(kept_lead) < target[-1]:
        why_b = "leading pictures after the gap display between rebuilt ones"
    N = len(target)
    pics = None  # the other release's own pictures, when they can fill the stretch without an encode (copied.py)
    if strat[vtn]["strategy"] == "encode" and getattr(a, "pictures", False) and rm and not long_gap:
        try:
            if far:
                raise Refuse(far)
            pics = copied.choose(a, orig, rm, vt, pv, ovs, rv, hdr, looks, _mkv_start(rm) - so, ivs, A, B, target, not why_b and not og_i,
                                 sum(x[0] for tr, x in stats.items() if tr != vtn) / gap_s)
            strat[vtn]["strategy"] = copied.ENC
        except copied.MoveEnds:
            raise
        except Exception as e:  # noqa: BLE001  # whatever it stumbles on: the stretch is encoded as without it
            a.refused = str(e)[:200]
            strat[vtn]["notes"].append("its pictures not taken as they are: %s" % a.refused)
        lap("pictures")
    if strat[vtn]["strategy"] == "encode":  # the video is encoded for certain: a refusal that needs no encode comes now, not after the sound's (13 s a try)
        if why_b:
            raise JoinRefuse(why_b)
        if og_i and (why_og := og_open_why(h264c["sps"], og_i, N, kidx[-1])[2]):
            raise JoinRefuse(why_og)
    rep["video_target"] = {"frames": N, "lead_at_A": sum(1 for t in ovid if t < ivt[0]), "rasl_dropped_at_B": len(dropped),
                           "radl_kept_at_B": len(kept_lead)}
    enc, av1, mp2, vp9 = a.video_encoder, vt["codec"] == "V_AV1", vt["codec"] == "V_MPEG2", vt["codec"] == "V_VP9"
    if pics:
        enc = copied.ENC
    elif enc == "auto" and (not cpu_encode() or mp2 or vp9):  # the GPU encoder of the codec's family that opened, if any
        fam = "av1" if av1 else "mpeg2" if mp2 else "vp9" if vp9 else "h264" if vt["codec"] == "V_MPEG4/ISO/AVC" else "hevc"
        enc = next((g for g in getattr(a, "video_gpus", None) or () if g.startswith(fam + "_")), "")
    if is_cpu_enc(enc) and not cpu_encode() and enc != "auto" and not pics:
        raise OrigRefuse(CPU_OFF + (": no GPU encoder is open" if not enc else ""))
    if vp9 and enc not in VP9_ENCS:
        raise OrigRefuse("no GPU encoder for VP9 is open (a VP9 rebuild has no CPU encoder)")
    if enc == "auto":
        enc = "libsvtav1" if av1 else "libx264" if vt["codec"] == "V_MPEG4/ISO/AVC" else "libx265"
    if mp2 != (enc == "mpeg2_qsv"):  # shortcut: no software MPEG-2 encode (CPU video rule), no mpeg2_vaapi path
        raise Refuse("encoder %s does not match %s" % (enc, vt["codec"]))
    if not pics and (vt["codec"] == "V_MPEG4/ISO/AVC") != (enc in ("libx264", "h264_qsv")) and not mp2 or av1 != (enc in AV1_ENCS) or vp9 != (enc in VP9_ENCS):
        raise Refuse("encoder %s does not match %s" % (enc, vt["codec"]))
    if enc == "h264_qsv" and fake_il_order(h264_sps_info(next((n for n in pv["nals"] if n and n[0] & 0x1F == 7), b"\0\0\0\0")),
                                           ovs.get("field_order")) is not None:
        target = field_frames(target, ivt[1:], orig.scale)
        slot_of = {t: i for i, t in enumerate(target)}
        kidx, N = [0] + [slot_of[t] for t in ivt[1:]], len(target)
        rep["video_target"]["frames"] = N
    fps = std_fps(mean_period(target, orig.scale)) or (
        Fraction(NS, vt["dd"]).limit_denominator(1001) if vt["dd"] else rate_of(ovs.get("r_frame_rate")) or Fraction(24))
    v = dict(enc=enc, w=vt["w"], h=vt["h"], fps=fps, pix_fmt=ovs.get("pix_fmt", "yuv420p"),
             primaries=ovs.get("color_primaries"), trc=ovs.get("color_transfer"), space=ovs.get("color_space"),
             range=ovs.get("color_range"), donor=donor_tags(ovs, rv), hdr=hdr, x264=[], x265=[], preset=getattr(a, "video_preset", None))
    due.append(fit)
    if mp2:
        from . import mpeg2
        v["m2"] = dict(mpeg2.stretch(orig, vcues, vtn, A, after_v, target), o=mpeg2.seq_header(vt["private"]))
        strat[vtn]["notes"].append("MPEG-2 field flags carried on from before the gap (top_field_first, repeat_first_field, progressive_frame)")
    if enc == "h264_qsv":  # Quick Sync has no field coding: an interlaced original's stretch is faked (fake_il_sps)
        v["fake_il"] = fake_il_order(h264_sps_info(next((n for n in pv["nals"] if n and n[0] & 0x1F == 7), b"\0\0\0\0")),
                                     ovs.get("field_order"))
        if v["fake_il"] is not None:
            strat[vtn]["notes"].append("marked interlaced (%s field first), each frame coded as a frame picture" % ("top" if v["fake_il"] else "bottom"))
    ps_identical = None
    sps_id = None
    sps_shared = None  # HEVC: whether the stretch decodes with the original's SPS (see SPS_SAME)
    xkey = None
    if og_i and enc != "h264_qsv":
        raise JoinRefuse("the picture at the end of the gap is not an IDR and only Quick Sync (h264_qsv, -bf 0) writes the stretch "
                         "that joins it (encoder %s)" % enc)
    if enc == "libx264":
        v["x264"], sp = x264_params(pv, None)
        if sp.get("profile") in PROFILE:
            v["profile"] = PROFILE[sp["profile"]]
        if sp.get("level"):
            v["level"] = "%d.%d" % (sp["level"] // 10, sp["level"] % 10)
    tmp = lambda name: os.path.join(work, name)  # noqa: E731
    r_start = cA + off - so
    if r_start < 0:
        raise Refuse("replacement starts after the gap start")
    fr_r = float(rate_of(rv.get("avg_frame_rate")) or rate_of(rv.get("r_frame_rate")) or 24)
    v_start = lambda k: secs(target[k]) + voff - so - 0.3 / fr_r  # noqa: E731

    clock, clock_lock = {"enc_wall": 0.0}, threading.Lock()

    def timed(cmd):  # encodes of one chunk's intervals run side by side (enc_intervals): their seconds add up
        t = time.time()
        dur = float(cmd[cmd.index("-t") + 1]) if "-t" in cmd else None
        if "-vn" in cmd:  # audio and text: the CPU, niced, within the audio slots
            audio_run(cmd, timeout=None if dur is None else AUDIO_TIMEOUT_S[0] + AUDIO_TIMEOUT_S[1] * dur)
        else:
            run(cmd, timeout=None if dur is None else ENC_TIMEOUT_S[0] + ENC_TIMEOUT_S[1] * dur)
        with clock_lock:
            clock["enc_wall"] += time.time() - t

    # ---- audio and subtitles: encode what could not be copied
    aux = []  # (orig track, ticks, data, dur_ticks)
    for n, pk in copy_pk.items():
        if orig.tracks[n]["type"] != 1:
            aux += pk
    unmatched = []
    aux_enc = []  # a long gap, or a short one with a live ramp: (track, replacement stream) of the tracks encoded block by block
    # each encoded sound track's own offset, when its pair of streams is not the first pair `off` was measured on
    adj, oaud = {}, [t["number"] for t in otr if t["type"] == 2]
    for t in otr:
        n = t["number"]
        if t["type"] != 2 or strat[n]["strategy"] in ("copy", "keep") or rsel[n][0] is None or (rsel[n][0], oaud.index(n)) == (0, 0):
            continue
        d_, c_ = track_shift(src, oaud.index(n), repl, rsel[n][0], cA, off)
        strat[n]["align_ms"] = {"shift": round(d_ * 1000), "confidence": round(c_, 3)}
        if c_ >= MIN_CONF and abs(d_) > MAX_DRIFT_S / 2:
            adj[n] = d_
            rep.setdefault("warnings", []).append("track %d: its donor stream sits %+d ms from the first one's" % (n, round(d_ * 1000)))

    tvoids = []  # byte patches (file offset, new byte) outside [A, B): the original's TrueHD units a frame copy replaces
    # `off` counts from each file's start time, as ffmpeg's -ss does; the frames carry block times (lab 2891: 84 ms late)
    st_shift = _mkv_start(rm) - so if rframes else 0.0
    for n, rn in rframes.items():  # rung 1b: the donor's own frames, on the original's frame grid
        s, t = strat[n], orig.tracks[n]
        lo_n, hi_n, _s = lay.get(n) or (ivt[0], end_t, None)
        toff = off + adj.get(n, 0.0) + st_shift
        if t["codec"] != "A_TRUEHD" and (g := donor_gain_db(  # copied frames cannot take a gain: 1 dB or more off is a step
                src, oaud.index(n), repl, rsel[n][0], cA, cB, off + adj.get(n, 0.0), None,
                secs(orig.duration) if orig.duration else None, s["notes"])):
            s["strategy"] = "encode"
            s["notes"].append("frame copy not used: the donor is %+.1f dB from the original, the encode matches the level" % -g)
            continue
        try:
            pre = window_packets(orig, cA - 3, cA, want={n}).get(n, [])
            post, tv = None, []
            if t["codec"] == "A_TRUEHD":  # the original's units at B up to its first major sync (read in file order)
                post = []
                for x in nxt[3] if nxt else ():  # no cluster at B: frame_copy says so and the track is encoded
                    if x[0] == n:
                        post.append((secs(x[1]), x[2], x[3], None))
                        if frame_sync(t["codec"], x[3]):
                            break
            fr, err, per = frame_copy(pre, window_packets(rm, secs(lo_n) + toff - 1, secs(hi_n) + toff + 1, want={rn}).get(rn, []),
                                      toff, secs(lo_n), secs(hi_n), t["codec"], tk, secs, post, rate=t.get("rate"))
            if post is not None:  # the original's units the donor's run replaces: the first of B's cluster and the last before A
                k = sum(1 for g, _d, _du in fr if g <= pre[-1][0] + per / 2)
                p0 = max((p for _t, p in vcues if p < A), default=None)
                if p0 is None:
                    raise ToolError("no video cue before the gap to read the units before it from")
                tv = seam_voids(orig._read(nxt[0], nxt[1] - nxt[0]), nxt[0], n, first=len(post) - 1) + \
                    seam_voids(orig._read(p0, A - p0), p0, n, last=k)
                # the donor's units carry the check bytes of their own track: set the run's first and the original's next major sync's
                cut = len(pre) - k
                mj = next((i for i in range(cut - 1, -1, -1) if frame_sync(t["codec"], pre[i][2])), None)
                buf = orig._read(nxt[0], nxt[1] - nxt[0])
                at = buf.find(post[-1][2])
                if at >= 0 and len(post[-1][2]) > 32:
                    try:
                        with tempfile.TemporaryDirectory(dir=work) as td:
                            fixed_run, fixed = thd_seam_checks(os.path.join(td, "chk.thd"), [x[2] for x in pre[mj:cut]] if mj is not None else [],
                                                         [x[1] for x in fr], post[-1][2])
                        fr = [(g, d_, du) for (g, _d, du), d_ in zip(fr, fixed_run)]
                        tv += [(nxt[0] + at + i, fixed[i]) for i in range(len(fixed)) if fixed[i] != post[-1][2][i]]
                    except ToolError as e:  # a decoder only warns of a wrong byte: the run still plays
                        s["notes"].append("TrueHD frame copy: the check bytes at its seams stay the donor's (%s)" % e)
        except ToolError as e:
            s["strategy"] = "encode"
            s["notes"].append("frame copy not used: %s" % e)
            continue
        copy_pk[n] = [(n, tk(g), d_, tk(du)) for g, d_, du in fr]
        aux += copy_pk[n]
        # place() takes the units on both sides of the gap too, and a first frame ahead of an edge worked out from a laced block's rounded times
        lay[n] = (min(lo_n, copy_pk[n][0][1]), max(hi_n, copy_pk[n][-1][1] + 1), (lay.get(n) or (0, 0, ivt))[2])
        if post is not None:
            tvoids += tv
            s["notes"].append("frame copy seams: the run starts on the donor's major sync %d units before the gap and ends on the "
                              "original's, %d units after it; %d of the original's units voided" % (k, len(post) - 1, len(tv)))
        s["notes"].append("frame copy: %d frames of the donor's own, the largest stamp error %.2f ms (half a frame is %.2f ms); "
                          "the first starts %.0f ms after the gap's start" % (len(fr), err * 1000, per * 500, (fr[0][0] - secs(lo_n)) * 1000))
        s["frame_err_ms"] = round(err * 1000, 3)
        s["loses"] = ["frame copy: the donor release's own mix, not the original's (frames of the same format, other bytes)"]

    thd = {}  # TrueHD track -> its run's grid and bit depth (thd_track)
    level = {}  # audio track -> the donor filter its encodes run first (measured once)

    def donor_af(t, idx):
        """donor_filter for track t's donor stream idx: the centre-filled upmix and the level match against the original"""
        n = t["number"]
        if n not in level:
            notes = strat[n]["notes"]
            try:
                dch = int(raud[idx].get("channels") or 0)
            except (IndexError, ValueError):
                dch = 0
            level[n], info = donor_level(src, oaud.index(n), repl, idx, enc_ch(t), dch, cA, cB, off + adj.get(n, 0.0),
                                         secs(orig.duration) if orig.duration else None, notes, int_enc=int_enc(t), oc=t["ch"])
            if info:
                strat[n]["level"] = info
        return level[n]

    own_of = {}  # track -> eac3_own, read once

    def aux_cmd(t, idx, ss, dur):
        """ffmpeg's command, less its output, that encodes `dur` seconds of replacement stream idx from `ss`
        as original track t"""
        ss += adj.get(t["number"], 0.0) - so
        if t["type"] == 2:
            ss += enc_lead(t, so)
        cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", "%.6f" % ss, "-t", "%.6f" % dur, "-i", repl,
               "-strict", "-2"]
        if t["type"] == 2:  # one thread each, as everywhere audio is made on the CPU
            cmd[1:1] = ["-threads", "1", "-filter_threads", "1"]
            bps = stats.get(t["number"], [0, 0])[0] * 8 / gap_s
            opts = enc_opts(t)[0] or []
            af = donor_af(t, idx)
            m, af = aux_map(t, idx, af, thd)
            cmd += m
            if af:
                cmd += ["-af", af]
            # E-AC-3: the size and dialnorm of the original's own frames (the average over both substreams of a 7.1 track is no size)
            if t["codec"] == "A_EAC3" and t["number"] not in own_of:
                own_of[t["number"]] = eac3_own(t["number"], nxt, lambda: window_packets(orig, cA - 3, cA, want={t["number"]}).get(t["number"], []))
            cmd += aud_rate_opts(t, own_of.get(t["number"], []), opts, bps) + (BLOCK_OPTS.get(t["codec"], []) if long_gap else [])
        else:
            cmd += ["-map", "0:s:%d" % idx, "-vn", "-an", "-c:s", TEXT_SUBS[t["codec"]]]
        return cmd

    def aux_make(t, idx, ss, dur, out):
        """encode `dur` seconds of replacement stream idx from `ss` as original track t into `out`:
        ([(seconds, data, seconds long or None)] of its packets, whether its CodecPrivate differs from the original's)"""
        if t["codec"] == "A_TRUEHD" and t["number"] in thd:
            return thd_block(t, idx, ss, dur), False
        rt = [x for x in rtr if x["type"] == t["type"]]
        if text_asis(t, idx, rtr):
            # as they are: ffmpeg reads on to the track's next line, past the window, with few lines the rest of the film
            # shortcut: other text formats still go through ffmpeg, until a release with one is seen to be slow
            lo = ss + adj.get(t["number"], 0.0) - so + _mkv_start(rm)
            return [(x[0] - lo, x[2], x[3]) for x in window_packets(rm, lo, lo + dur, want={rt[idx]["number"]}).get(rt[idx]["number"], [])], False
        if t["type"] == 2 and fdk_profile(t):  # HE-AAC: fdkaac, its packets split from the ADTS (they fit the original's config)
            t0 = time.time()
            with tempfile.TemporaryDirectory(dir=os.path.dirname(out)) as d:
                he = head_enc.get(t["number"])
                lead = secs(lay[t["number"]][0]) - he[1] if he and abs(ss - he[0]) < 1e-4 else 0.0  # seam A moved early: the encode runs from its pre-roll
                pk = fdk_encode(t, repl, idx, ss - lead + adj.get(t["number"], 0.0) - so, dur + lead,
                                stats.get(t["number"], [0, 0])[0] * 8 / gap_s, d, donor_af(t, idx))
                if lead:
                    pk = [(x[0] - lead, x[1], x[2]) for x in pk if x[0] >= lead - 0.002]
            with clock_lock:
                clock["enc_wall"] += time.time() - t0
            return aux_whole(t, pk, dur, after), False
        timed(aux_cmd(t, idx, ss, dur) + ["-f", "matroska", out])
        m2, pk = read_stream(out)
        tn = sorted(x["number"] for x in m2.tracks.values())[0]
        pad = enc_pad(t) if t["type"] == 2 else 0.0
        return (aux_whole(t, [(ts_ - pad, data, du) for tr, ts_, _k, data, du in pk if tr == tn and ts_ - pad >= -0.002], dur, after),
                canon(t["codec"]) == "A_AAC" and any(x["private"] != t["private"] for x in m2.tracks.values()))

    free = getattr(a, "free", None) or (0, orig.end)  # the bytes around the stretch up to the next rebuilt ones
    aud_drop = {}  # HE-AAC track -> (ticks of the original's frames after B that the encode takes over, file position where the last ends)

    def he_splice(t, idx, hi_n):
        """fdk_seam for track t, whose gap ends at tick hi_n: the encoded stretch is made to reach the first frame of the
        original that decodes clean after it, the original's frames before it become Voids (end_patches), the layout's end
        moves to it"""
        n, frames = t["number"], []
        for _p, e, _ts, bl in orig.clusters(B, orig.end, strict=False):
            frames += [(x[1], x[3], e) for x in bl if x[0] == n and x[1] >= hi_n]
            laced = any(getattr(f[1], "lace", 0) for f in frames[:SEAM_WIN])
            cap = SEAM_CAP_LACED_S if laced else SEAM_CAP_S
            if frames and frames[-1][0] > hi_n + tk(cap + (8.0 if laced else 2.0)):  # fdk_seam wants SEAM_WIN // 2 blocks after a join
                break
        if not frames:
            return
        ours = sum(f[2] <= free[1] for f in frames)
        if ours < len(frames):  # the rest lies in another rebuilt stretch: no byte there may be patched
            cap = min(cap, secs(frames[ours][0] - frames[0][0]))
        base = secs(hi_n) - SEAM_PRE_S - SEAM_SHIFT * 1024 / aac_core(t)[0] - 0.1
        if base + off - so < 0:
            raise ToolError("the encoded audio would start before the replacement does")
        with tempfile.TemporaryDirectory(dir=work) as d:
            pk = fdk_encode(t, repl, idx, base + off + adj.get(n, 0.0) - so, secs(hi_n) - base + cap + 0.2,
                            stats.get(n, [0, 0])[0] * 8 / gap_s, d, donor_af(t, idx))
            k, why = fdk_seam(t, [(base + x[0], x[1]) for x in pk], [(secs(f[0]), f[1]) for f in frames], d, cap)
        if k is None:
            raise ToolError(why)
        strat[n]["notes"].append("HE-AAC: encoder-plus-decoder delay %.1f ms (%d frames off the packets, the rest off the audio)" % (
            fdk_info(t)[0]["delay_s"] * 1000, round(fdk_info(t)[0]["delay_s"] * aac_core(t)[0] / 1024)))
        if k:
            lo_, _h, st_ = lay[n]
            lay[n] = (lo_, frames[k][0], st_)
            aud_drop[n] = ({f[0] for f in frames[:k]}, frames[k - 1][2])
            strat[n]["notes"].append("HE-AAC: the encode runs %d ms past B (%d frames of the original), where the original's SBR decodes clean"
                                     % (round(secs(frames[k][0] - hi_n) * 1000), k))

    def thd_make(t, idx, j0, cnt, bits):
        """units j0 .. j0+cnt-1 of track t's run (unit 0 follows the original's last unit before the gap), encoded from donor
        stream idx at `bits` significant bits, each with the input timing the original's units continue. j0 is a multiple of
        THD_MAJOR_UNITS: the encode starts on a major sync and its later ones fall where a whole-gap encode's would"""
        g = thd[t["number"]]
        g["bits"] = bits
        out = tmp("aux_%d_%d.mkv" % (t["number"], j0))
        try:
            timed(aux_cmd(t, idx, g["g1"] + j0 * g["d"] + off, (cnt + 2) * g["d"]) + ["-f", "matroska", out])
            m2, pk = read_stream(out)
            m2.f.close()
        finally:
            _rm_quiet(out)
        return thd_finish(t, g, pk, j0, cnt)

    def thd_block(t, idx, ss, dur):
        """a long gap's block for aux_block: [(seconds from ss, unit, seconds long)] of the units from the grid unit at or
        before ss, up to dur seconds on. Each unit's time comes from its index alone, so every block's encode gives it the same"""
        n = t["number"]
        g, lo_s = thd[n], secs(lay[n][0])
        j0 = int((ss - off - lo_s) / g["d"] + 1e-6) // THD_MAJOR_UNITS * THD_MAJOR_UNITS
        cnt = min(g["N"] - j0, math.ceil((ss - off - lo_s + dur) / g["d"]) - j0)
        if cnt < 1:
            return []
        us = thd_make(t, idx, j0, cnt, g["bits"])
        if "last" in g and j0 + cnt == g["N"]:  # the last block ends on the group the plan made (the original's check byte was set to it)
            k = len(us) - len(g["last"])
            c = thd_check(us[k])
            us[k:] = [g["last"][0] if c is None else thd_restart(g["last"][0], None, c)] + g["last"][1:]
        ms = round((ss - off - lo_s) * 1000)  # aux_block's block start, whole milliseconds
        return [(thd_stamp(g["g1"] - lo_s, j0 + i, g["d"], ms), x, g["d"]) for i, x in enumerate(us)]

    thd_ctx = {}  # TrueHD track -> (the original's units at B up to its next major sync, bytes a unit took, units voided)

    def thd_track(t, idx, lo_n, hi_n):
        """a TrueHD track rebuilt from whatever donor there is: its audio encoded to TrueHD in the original's layout and rate (the
        donor filter up- or downmixes), cut to whole access units on the original's own grid, the first a major sync at the
        gap's first unit, each with the input timing the original's continue. The original resumes at its next major sync (a
        decoder needs the state a sync gives; the units before it, in the cluster at B, become Voids), so the run ends on the unit
        before it. A short gap is encoded here (thd_put), at the first of THD_BITS that fits the bytes the original's units took;
        a long gap's, or a short one's with a live ramp (`fast`) and over three probes, bit depth is chosen from encodes spread over
        it and its blocks are made as the viewer reaches them (thd_block). Returns the bytes a second the probes took (0: whole)."""
        n, s = t["number"], strat[t["number"]]
        thd_guard(t)
        if secs(lo_n) + off < 0:
            raise ToolError("the replacement starts after the gap start")
        pre = window_packets(orig, cA - 3, cA, want={n}).get(n, [])
        if len(pre) < 9:
            raise ToolError("too few units before the gap to place the encode on the original's grid")
        post = []  # the original's units at B up to its first major sync (read in file order)
        for x in nxt[3] if nxt else ():
            if x[0] == n:
                post.append((secs(x[1]), x[2], x[3], None))
                if frame_sync(t["codec"], x[3]):
                    break
        if not post or not frame_sync(t["codec"], post[-1][2]):
            raise ToolError("no major sync of the original after the gap to end the encode on")
        d, g0 = 1 / 1200, pre[-1][0]
        n_b, tm, om = truehd_grid(pre, post, g0, d)
        N = n_b + len(post) - 2
        if N < 1:
            raise ToolError("no unit of the original is lost")
        thd[n] = g = dict(g1=g0 + d, d=d, tm=tm, om=om, lc=None, N=N, bits=THD_BITS[0])
        thd_open(t, pre, g, work, lambda *a: thd_make(t, idx, *a), s["notes"])
        tv = seam_voids(orig._read(nxt[0], nxt[1] - nxt[0]), nxt[0], n, first=len(post) - 1)
        per_unit = stats.get(n, [0, 0])[0] / max(gap_s / d, 1)  # bytes the original's units took, a unit on average
        thd_ctx[n] = (post, per_unit, len(tv))
        est = 0  # bytes a second of the probes' units: what the room check counts of a block track
        if long_gap or fast and N > 3 * THD_PROBE_UNITS:  # a gap under three probes is encoded whole: they would cost more than it
            pts = [min(N - THD_PROBE_UNITS, int(N * f)) // THD_MAJOR_UNITS * THD_MAJOR_UNITS for f in (0.0, 1 / 3, 2 / 3)]
            pts = sorted({max(0, x) for x in pts})
            cnt = min(THD_PROBE_UNITS, N)

            def make(bits):
                return [x for j in pts for x in thd_make(t, idx, j, cnt, bits)]
            us, bits = thd_fit(make, per_unit * cnt * len(pts) if per_unit else None)
            g["bits"] = bits
            est = max(sum(map(len, us)) / (len(us) * d), stats.get(n, [0, 0])[0] / gap_s)
            g["bps"] = est
            # the gap's last group is made here: a donor whose sound ends inside it refuses in the plan, not in the last block, and
            # its units (kept for that block) give the original's next major sync its check byte now
            jl = (N - 1) // THD_MAJOR_UNITS * THD_MAJOR_UNITS
            j2 = max(0, jl - 1200)  # from a second before: an encode of a few units alone comes out silent
            g["last"] = thd_make(t, idx, j2, N - j2, bits)[jl - j2:]
            g["seal"] = thd_seal(t, g["last"])
            tvoids.extend(g["seal"])
            aux_enc.append((t, idx))
            blk = True
        else:
            bits, blk = thd_put(t, idx), False
        lo_, hi_ = tk(g["g1"]), tk(g["g1"] + (N - 1) * d) + 2  # a block rounds from the gap start: a half-ms tie can land one tick late
        lay[n] = (min(lo_n, lo_), max(hi_n, hi_), (lay.get(n) or (0, 0, ivt))[2])
        tvoids.extend(tv)
        thd_note(s, bits, N, post, len(tv), blk)
        return est

    def thd_note(s, bits, N, post, nv, blk):
        s["notes"][:] = [x for x in s["notes"] if not x.startswith("TrueHD encode")]  # the whole-gap fallback replaces the blocks' note
        s["notes"].append("TrueHD encode of the donor at %d significant bits (%d units on the original's grid from a major sync, ending on the "
                          "original's next major sync %d units after the gap; %d of its units voided)%s" % (
                              bits, N, len(post) - 1, nv, "; blocks made as played" if blk else ""))
        if bits < THD_BITS[0]:
            s["notes"].append("TrueHD encode kept to the bytes the original's units took: %d of 24 significant bits, dithered" % bits)

    def thd_seal(t, tail):
        """the Void patches that set the check byte of the original's major sync after the stretch (it carries the byte of the samples
        it had before) to ours: tail, our units from the stretch's last major sync on"""
        n = t["number"]
        post = thd_ctx[n][0]
        buf = orig._read(nxt[0], nxt[1] - nxt[0])
        at = buf.find(post[-1][2])
        if at < 0 or len(post[-1][2]) <= 32:
            return []
        try:
            with tempfile.TemporaryDirectory(dir=work) as td:
                fixed = thd_restart(post[-1][2], None, thd_running_check(os.path.join(td, "chk.thd"), [], tail + [post[-1][2]]))
            return [(nxt[0] + at + k, fixed[k]) for k in range(len(fixed)) if fixed[k] != post[-1][2][k]]
        except ToolError as e:  # a decoder only warns of the wrong byte: the stretch still plays
            strat[n]["notes"].append("TrueHD: the original's next major sync keeps its check byte (%s)" % e)
            return []

    def thd_put(t, idx):
        """track t's whole gap encoded now (thd_track's run), its units into aux, the check byte of the original's next major sync
        set to ours (a Void patch). Returns the significant bits"""
        n = t["number"]
        g, (_post, per_unit, _nv) = thd[n], thd_ctx[n]
        N, d = g["N"], g["d"]
        us, bits = thd_fit(lambda b: thd_make(t, idx, 0, N, b), per_unit * N if per_unit else None)
        for j, x in enumerate(us):
            aux.append((n, tk(g["g1"] + j * d), x, tk(d)))
        for x in g.pop("seal", ()):  # the blocks' patch: this encode's is the one that stays
            tvoids.remove(x)
        tvoids.extend(thd_seal(t, us[max(j for j, x in enumerate(us) if frame_sync(t["codec"], x)):]))  # the byte covers no more: a long gap is not decoded whole
        return bits

    head_enc = {}   # HE-AAC track -> (ss of the first block, seconds the encode runs before the gap start, ticks voided)
    head_drop = {}  # HE-AAC track -> (ticks of the original's frames before A that the encode takes over, file range of their clusters)

    def he_head(t, idx, lo_n):
        """seam A: the encode takes over the original's last k frames before the gap, k from head_search, so that the first
        frame of the encode that is played decodes clean after the original's frames (see head_search)"""
        n = t["number"]
        f = 1024 / aac_core(t)[0]
        vc, sc = orig.vcues(), orig.scale / NS
        for back in (1, 8):  # a laced block holds up to 8 frames: as many blocks then lie that much further back
            start = orig.first_cluster
            for ctk, cp in vc:
                if ctk * sc <= secs(lo_n) - back * (HEAD_MAX_FRAMES + 12) * f - 2:
                    start = cp
            fr = []  # (tick, seconds, data, cluster start, cluster end) of the original's blocks before the gap
            for p_, e_, _ts, bl in orig.clusters(start, A, strict=False):
                fr += [(x[1], secs(x[1]), x[3], p_, e_) for x in bl if x[0] == n and x[1] < lo_n]
            if len(fr) >= 40:
                break
        if len(fr) < 8:  # never untried: the first encoded frame may be one the decoder cannot parse there
            raise OrigRefuse("HE-AAC seam A: only %d blocks before the gap to try the join on" % len(fr))
        end = tk(block_end(fr[-1][1], fr[-1][2], f))
        if abs(secs(end - lo_n)) < f / 2:  # the encode's frames fall on the ticks of the blocks it takes over
            lo_n = end
            lay[n] = (lo_n, *lay[n][1:])
        fr = fr[-(HEAD_MAX_FRAMES + 40):]
        kmax, M = head_reach(fr, secs(lo_n), f, secs(lo_n) + off - so + adj.get(n, 0.0), free[0])
        ss0 = secs(lo_n) - M * f
        with tempfile.TemporaryDirectory(dir=work) as d:
            pk = fdk_encode(t, repl, idx, ss0 + off - so + adj.get(n, 0.0), M * f + 1.5, stats.get(n, [0, 0])[0] * 8 / gap_s, d, donor_af(t, idx))
            enc = [(ss0 + x[0], x[1]) for x in pk if x[0] >= 0]

            def trial(k):
                cut = secs(lo_n) if k == 0 else fr[-k][1]
                run = head_run(fr, enc, cut, f)
                return aac_pcm(t, run, d)[1] if run else ["too few frames to decode"]
            k, why = head_search(trial, kmax)
        if k is None:
            raise ToolError(why)
        strat[n]["notes"].append("HE-AAC seam A moved %d frames early: first encode frame the decoder parses clean" % k)
        head_enc[n] = (secs(fr[-k][0] if k else lay[n][0]) + off, ss0, k)  # also at k 0: an encode started at the gap is not the one tried
        if k:
            lo_, hi_, st_ = lay[n]
            drop = fr[-k:]
            lay[n] = (drop[0][0], hi_, st_)
            head_drop[n] = ({x[0] for x in drop}, min(x[3] for x in drop), max(x[4] for x in drop))

    def put_whole(t, idx, lo_n, hi_n):  # all of the track's gap, now
        n, out = t["number"], tmp("aux_%d.mkv" % t["number"])
        try:
            if t["codec"] == "A_TRUEHD":  # the fallback of blocks: the track's whole-gap encode
                thd_note(strat[n], thd_put(t, idx), thd[n]["N"], thd_ctx[n][0], thd_ctx[n][2], False)
                return
            pk, differs = aux_make(t, idx, secs(lo_n) + off, secs(hi_n - lo_n) + 0.1, out)
            if differs:
                strat[n]["notes"].append("AudioSpecificConfig differs from the original's")
            for ts_, data, du in pk:
                aux.append((n, tk(ts_) + lo_n, data, None if du is None else tk(du)))
        except ToolError as e:
            if t["type"] == 2:  # lab 2891: the gap played silent and the rebuild said ok
                raise Refuse("audio track %d (%s) cannot be encoded: %s" % (n, t["codec"], str(e)[:200]))
            strat[n]["strategy"] = "none"
            unmatched.append({"track": n, "codec": t["codec"], "lang": t["lang"], "why": [str(e)[:200]]})

    # a short gap with a viewer waiting on a ramp: its plain sound and text are made as blocks too, as a long gap's are
    # (copies, frames, HE-AAC, MP3 and text of another format stay whole: bit depth, edges and reservoir differ between blocks;
    # TrueHD goes to blocks as a long gap's does, but a gap of under three probes is encoded whole)
    fast = sound_by_blocks(a, ramp) and not long_gap and strat[vtn]["strategy"] == "encode" and sum(x["type"] == 1 for x in otr) == 1
    est_bps = 0  # bytes per second the 1 s trials of the block tracks made
    for t in otr:
        n, s = t["number"], strat[t["number"]]
        if t["type"] == 1 or s["strategy"] in ("copy", "keep", "frames") or n in ended:
            continue
        idx = rsel[n][0]
        prof = (oprof.get(n) or {}).get("profile")
        s["loses"] = loses_text(t["type"], t, prof)
        if t["type"] == 2 and idx is not None and fdk_profile(t) and (why := fdk_info(t)[1]):  # left out, the gap would play silent
            raise Refuse("audio track %d (%s) cannot be encoded: %s" % (n, t["codec"], why[:200]))
        if t["type"] == 2 and t["codec"] == "A_TRUEHD" and idx is not None:
            lo_n, hi_n, _s = lay.get(n) or (ivt[0], end_t, None)
            try:  # no other path: a TrueHD encode that fails stops the rebuild, the gap must not play silent
                est_bps += thd_track(t, idx, lo_n, hi_n)
            except ToolError as e:
                raise Refuse("audio track %d (%s) cannot be encoded: %s" % (n, t["codec"], str(e)[:300]))
            continue
        if idx is None or (t["type"] == 2 and audio_enc(t) is None) or (t["type"] == 17 and t["codec"] not in TEXT_SUBS):
            s["strategy"] = "none"
            unmatched.append({"track": n, "codec": t["codec"], "lang": t["lang"], "why": s["notes"] or ["no encoder"]})
            continue
        out = tmp("aux_%d.mkv" % n)
        lo_n, hi_n, _s = lay.get(n) or (ivt[0], end_t, None)
        if secs(lo_n) + off < 0:
            raise Refuse("replacement starts after the gap start")
        if t["type"] == 2 and fdk_profile(t) and n in lay:
            try:
                he_head(t, idx, lo_n)
                lo_n = lay[n][0]
                he_splice(t, idx, hi_n)
            except ToolError as e:  # left out, the gap would play silent (lab 2891)
                raise Refuse("audio track %d (%s): %s" % (n, t["codec"], str(e)[:900]))
            hi_n = lay[n][1]
        if long_gap or fast and (text_asis(t, idx, rtr) if t["type"] == 17 else not fdk_profile(t) and t["codec"] != "A_MPEG/L3"):
            if t["type"] == 2:  # its blocks are made as the viewer reaches them: an encode that fails, fails here, not as silence then
                gl = secs(hi_n - lo_n)
                try:  # the start and (a gap over 3 s) the end of the gap: a track that ends inside it refuses here, not as a block later
                    for st, d in aux_trial_spans(gl):
                        pk, _d = aux_make(t, idx, secs(lo_n) + off + st, d, out)  # the encoder its blocks use (fdkaac for HE-AAC)
                        if st == 0.0:  # a variable-rate codec: the original's own rate counts when higher
                            est_bps += aux_est_bps(pk, stats.get(n, [0, 0])[0] / gap_s)
                        elif not pk:
                            raise ToolError("the encode of audio track %d ends before the end of the gap" % n)
                except ToolError as e:
                    raise Refuse("audio track %d (%s) cannot be encoded: %s" % (n, t["codec"], str(e)[:200]))
                finally:
                    _rm_quiet(out)
            aux_enc.append((t, idx))
            continue
        put_whole(t, idx, lo_n, hi_n)
    blocks = long_gap or bool(aux_enc)
    rep["unmatched"] = unmatched
    lap("audio")
    v.update(fit.result())
    lap("donor_fit")
    if ovs.get("color_transfer") and rv.get("color_transfer") != ovs.get("color_transfer") and not (
            rep.get("donor") or {}).get("tonemap"):
        rep.setdefault("warnings", []).append("replacement transfer %s differs from the original's %s" % (
            rv.get("color_transfer"), ovs.get("color_transfer")))
    xpatch = []  # (a further video track's picture at B, its BLA byte patches)
    vts = [x for x in otr if x["type"] == 1]
    if len(vts) > 1 and long_gap:
        raise Refuse("a gap this long with %d video tracks" % len(vts))
    for k, t2 in enumerate(vts[1:], 1):
        aux += extra_video(t2, k, locals())
    edge = seam_edges(orig, vcues, A, nxt, lay, {t["number"] for t in otr if t["type"] == 2}, strat, tol, rm, rmap,
                      toffs, tk, secs)
    rep["seam_edges"] = {tr: None if e is None else len(e) for tr, e in edge.items()}
    # a DTS-HD MA track's lossless sound starts again behind the stretch: see dts_reset_ext
    dts_reset = {}
    for t in otr:
        if t["type"] == 2 and t["codec"] == "A_DTS" and t["number"] not in ended:
            fid = dts_kept_stream_id(orig, t["number"], cA, cB)
            if fid is not None:
                dts_reset[t["number"]] = DTS_HD_RESET_ID if fid != DTS_HD_RESET_ID else (DTS_HD_RESET_ID + 1) % 8
    aux_by = [[] for _ in ivs]
    for x in aux:
        i = place(x[0], x[1], lay, ivt, end_t, tol, x[2], edge)
        if i is not None:
            aux_by[i].append(x)
    if not long_gap:  # a long gap's blocks bring them
        add_dts_reset(aux_by, dts_reset)
        for i, x in enumerate(kept_by):
            aux_by[i] += x

    # ---- video: copy or encode
    keep_ps, pid = b"", None
    meta, fb, rpus, el = [], 0, None, []
    cc = own_cc = False
    ps_est = 250
    vpk = None
    rate_info = {}
    chunks, tight = [], []  # tight: the encode branch fills it; a copied video has none
    if strat[vtn]["strategy"] == "copy":
        over = copy_overflow(ivs, vtn, copy_pk[vtn], aux_by)
        if over:
            strat[vtn]["strategy"] = "encode"
            strat[vtn]["notes"].append("copy not used: interval %d of the copied picture is %d bytes over its room" % over)
    if strat[vtn]["strategy"] == "copy":
        vpk = copy_pk[vt["number"]]
    elif pics:
        vpk = copied.spread(ivs, vtn, pics, lambda i: sum(len(ax_block(ivs[i]["t"], x)) for x in aux_by[i]) + 32, sc)
        if vpk is None:
            raise copied.NotCopied("its pictures and the sound do not fit")
    if vpk is not None:
        chunks = [dict(i0=i0, i1=i1) for i0, i1 in chunk_ranges([secs(iv["end_t"] - iv["t"]) for iv in ivs], CHUNK_S)]
    else:
        strat[vt["number"]]["strategy"] = "encode"
        if vt["codec"] == "V_MPEGH/ISO/HEVC" and (hdr["dv"] or hdr["hdr10plus"]):
            meta = own_meta(orig, vcues, vtn, A, nal_len, B=B, el=el)
            if el and (vt.get("dv") or (0,))[0] == 7:
                meta = el_free_meta(meta)
            fb = sum(len(m) + nal_len for m in meta)
        if (vt["codec"] == "V_MPEGH/ISO/HEVC" and v["enc"] != "libx265" and (hdr["master"] or hdr["cll"])
                and not any(t in (137, 144) for m in meta for t, _p in sei_msgs(m, True))):
            meta = meta + [static_sei(hdr)]
            fb = sum(len(m) + nal_len for m in meta)
        p5 = vt.get("dv") == (5, 0) and vt["codec"] == "V_MPEGH/ISO/HEVC"
        want = {t: secs(t) + voff - so for t in target}
        if p5:
            # profile 5: every picture carries the donor's RPU for the picture shown at its time, not the last one
            # before the gap (its colours come from the RPU); a picture the donor has none for refuses the stretch
            if v.get("pre_vf") or v.get("post_vf") or v.get("fit"):
                raise Refuse("a profile 5 picture takes no filter: it would change the IPT samples")
            rpus = {k: [x] for k, x in donor_rpus(rm, want).items()}
            meta = [x for x in meta if (x[0] >> 1) & 0x3F != 62]
        elif meta or vt["codec"] == "V_MPEGH/ISO/HEVC" and (hdr["dv"] or hdr["hdr10plus"]):
            # shortcut: after field_frames a key is a pair's first field's time: that field's NALs stand for the pair (H.264 only, which has no HDR keep)
            meta, rpus = donor_meta(vt, v, rv, rm, want, meta, hdr["hdr10plus"], drop_el=bool(el),
                                    kept=kept_meta(getattr(a, "hdrm", None), vtn, {t: t for t in want}))
        elif vt["codec"] == "V_AV1" and (vt.get("dv") or hdr["dv"] or hdr["hdr10plus"]):
            rpus = donor_av1_meta(vt, v, rv, rm, want)
        if el:
            strat[vtn]["notes"].append("Dolby Vision profile 7: the rebuilt pictures carry no enhancement layer (a minimum one, "
                                       "no residual); their RPUs are the donor's / the original's without the EL mapping")
        hevc = vt["codec"] == "V_MPEGH/ISO/HEVC"
        if vt["codec"] in ("V_MPEG4/ISO/AVC", "V_MPEGH/ISO/HEVC") and own_has_cc(orig, vcues, vtn, A, nal_len, hevc):
            own_cc = True
            if got := donor_cc(rm, want, hevc):  # each rebuilt picture takes the A/53 captions of the donor's at its time
                cc, rpus = True, {k: ((rpus or {}).get(k) or []) + got.get(k, []) for k in want}
        if rpus and vt["codec"] == "V_AV1":
            fb = max(len(p[0]) for p in rpus.values())
            av1_has = lambda sig: any(t == 5 and q[:4] == sig for p in rpus.values() for t, _o, q in split_obus(p[0]))  # noqa: E731
            got_dv, got_plus = av1_has(AV1_DV), av1_has(AV1_HDR10P)
        else:
            if rpus:
                fb = sum(len(x) + nal_len for x in meta) + max(sum(len(x) + nal_len for x in p) for p in rpus.values())
            got = meta + [x for p in (rpus or {}).values() for x in p]
            got_dv, got_plus = any((x[0] >> 1) & 0x3F == 62 for x in got), any(_is_hdr10plus_sei(x) for x in got)
        if mp2:
            own_cc = v["m2"]["cc"]  # DVD closed captions ride in user data of the GOP header: the donor's are not carried over
        strat[vt["number"]]["loses"] = loses_text(1, vt, None, v, dict(
            hdr, dv=bool(hdr["dv"] or vt["codec"] == "V_AV1" and vt.get("dv")) and not got_dv,
            hdr10plus=hdr["hdr10plus"] and not got_plus, cc=own_cc and not cc,
            **({} if not any(t in (137, 144) for x in meta if (x[0] >> 1) & 0x3F == 39 for t, _p in sei_msgs(x, True))
               or vt["codec"] != "V_MPEGH/ISO/HEVC" else dict(master=None, cll=None))))
        # our parameter sets never take an id the original's sets use; the original's go in front of ours at
        # every rebuilt keyframe (a consumer that rebuilds its sets from the last in-band ones keeps both)
        keep_ps = length_prefixed(pv["nals"], nal_len)
        if av1:
            # the stretch stays in the original's coded video sequence: its sequence header (and HDR10 metadata)
            # goes in front of every rebuilt key frame as it is, and the encoder is one whose frames it decodes;
            # with no such encoder here the stretch is a sequence of its own in the same picture format
            # what the original's header or Dolby Vision rules out no other release changes: OrigRefuse, not retried
            try:
                seq, meta, v["av1"] = av1_orig(vt["private"], after_v[0][1] if after_v else b"")
            except Unsupported as e:
                raise OrigRefuse(str(e)) from None
            gpus = [g for g in [enc] + list(getattr(a, "video_gpus", None) or ()) if g.endswith("_qsv")]
            why = av1_fit(v, seq, list(dict.fromkeys([(g, None) for g in gpus] + [(enc, None)] * (enc == "libaom-av1")
                                                     + list(AV1_CPU))), tmp)
            if why:  # a failed encode (a busy GPU) may pass; a header no encoder here writes does not
                raise (Unsupported if "the encode failed" in why else OrigRefuse)(
                    "no AV1 encoder here writes the original's sequence header (%s)" % why)
            enc, keep_ps, ps_est = v["enc"], seq + meta, 0
            by = " preset ".join(filter(None, (enc, v["preset"])))
            if v["av1_own"]:
                # a sequence of our own (av1_own_why): each rebuilt key frame starts with our header, then the
                # original's HDR10 metadata, and the key frame at B has to bring the original's header back
                keep_ps, ps_est = meta, len(v["av1_own"][0])
                if after_v and not why_b and (w := av1_own_end_why(after_v[0][1], meta)):
                    why_b = "the picture at the end of the gap is " + w
                strat[vtn]["notes"].append("own sequence header (%s): its frames do not decode under the original's (%s)" % (
                    by, ", ".join(av1_seq_why(v["av1"], v["av1_own"][1], True))))
            else:
                strat[vtn]["notes"].append("the original's sequence header (%s%s)" % (
                    by, ", frame headers rewritten: %s" % ", ".join(AV1_FIXED[k] for k in v["av1_ed"]) if v["av1_ed"] else ""))
        elif vp9:
            # no parameter sets: the stretch's key frames carry the picture format, set to the original's (vp9_check); what
            # the original's key frame at B says is read here, the lost one at A cannot be
            if not after_v:
                raise OrigRefuse("no key frame after the stretch to read the VP9 picture format from")
            try:
                v["vp9"] = vp9_header(vp9_frames(after_v[0][1])[0][1])
            except (ValueError, IndexError) as e:
                raise OrigRefuse("VP9 key frame cannot be read: %s" % e) from None
            v["pix_fmt"] = vp9_pix_fmt(v["vp9"])
            if why := vp9_blocker_why(v["vp9"], vt):
                raise OrigRefuse(why)
            if why := vp9_fit(v, tmp):  # a failed encode (a busy GPU) may pass; a picture the encoder does not write does not
                raise (Unsupported if "the encode failed" in why else OrigRefuse)("no VP9 encoder here writes the original's picture (%s)" % why)
            keep_ps, ps_est = b"", 0
        elif enc != "libx264" and not mp2:  # MPEG-2 has no parameter sets: every key frame brings its own sequence header
            pid = pick_ps_ids(vt["codec"], pv["nals"])
        if enc in ("libx265", "hevc_qsv"):
            unshared = getattr(a, "video_unshared", None)
            gpu = enc if enc == "hevc_qsv" else unshared
            if getattr(a, "video_gpus", None):
                gpu = tuple(dict.fromkeys(([enc] if enc == "hevc_qsv" else []) + list(a.video_gpus)))
            pid, sps_shared, ps_est = share_sps(v, vt, pv, pid, repl, r_start, tmp, strat[vtn]["notes"], gpu=gpu)
            if not sps_shared and v["enc"] == "libx265" and unshared:
                # libx265 was chosen to keep the original's SPS; with its own sets anyway, the faster
                # encoder (the GPU's) makes the stretch
                v["enc"] = unshared
                v["preset"] = None
                strat[vtn]["notes"].append("encoded by %s" % unshared)
            enc = v["enc"]
            lap("sps")
        if og_i:
            pid, og, xkey = og_setup(v, pv, h264c, og_i, repl, r_start, tmp, N, kidx[-1], strat[vtn]["notes"])
            v["og"], sps_shared, ps_est = og, True, 40
        tight, base = [], []
        if enc == "libx264":
            probe_out = tmp("ps_probe.mkv")
            run(video_cmd(v, repl, r_start, 1.0, 2e6, 4e6, 4e6, [], probe_out, frames=3))
            ours = parse_cp(vt["codec"], next(iter(MkvLayout(probe_out).tracks.values()))["private"])
            ps_identical = ours["nals"] == pv["nals"]
            if not ps_identical:
                # x264's sps-id is its SPS id and its PPS id: one that no SPS and no PPS of the original uses
                sps, pps = ps_ids(vt["codec"], pv["nals"])[1:]
                sps_id = free_id(sps | pps, range(32))
                v["x264"], _ = x264_params(pv, sps_id)
            else:
                keep_ps = b""
            ps_est = sum(len(x) + nal_len for x in ours["nals"])
        if hevc and enc != "libx265" and (note := own_note(orig, vcues, vtn, A, nal_len)) not in keep_ps:
            keep_ps += note  # rebuilt key frames carry the same side data as the original's
        ps_est += len(keep_ps)
        def thd_real(iv):  # bytes a second of the TrueHD blocks' units in interval iv, made now (the probes' average may overrate a quiet one)
            r = 0.0
            for t, idx in aux_enc:
                g = thd.get(t["number"])
                if g:
                    a0 = max(0, int((secs(iv["t"]) - g["g1"]) / g["d"]))
                    b0 = min(g["N"], math.ceil((secs(iv["end_t"]) - g["g1"]) / g["d"]))
                    j0 = a0 // THD_MAJOR_UNITS * THD_MAJOR_UNITS
                    if b0 > a0:
                        r += sum(map(len, thd_make(t, idx, j0, b0 - j0, g["bits"])[a0 - j0:])) / secs(iv["end_t"] - iv["t"])
            return r

        def too_full(i, iv):
            sec, room = secs(iv["end_t"] - iv["t"]), room_bytes(ivs, i, aux_by[i], kidx, N, ps_est, pid, fb)[1]
            if room_left(room, est_bps, sec) >= ROOM_MIN:
                return False
            own = sum(thd[t["number"]]["bps"] for t, _i in aux_enc if t["number"] in thd)
            if not own:
                return True
            real = room_left(room, est_bps - own + thd_real(iv), sec)  # only the TrueHD estimate failed it: look at its real bytes
            if real < ROOM_MIN:
                rep.setdefault("warnings", []).append("interval %d: %d bytes of room left for its picture after the sound: all sound is made whole" % (i, real))
            return real < ROOM_MIN
        if blocks and not long_gap and any(too_full(i, iv) for i, iv in enumerate(ivs)):  # the sound and the made packets must fit each interval, else all is made whole
            n0 = len(aux)
            for t, idx in aux_enc:
                put_whole(t, idx, *(lay.get(t["number"]) or (ivt[0], end_t))[:2])
            for x in aux[n0:]:
                if (i := place(x[0], x[1], lay, ivt, end_t, tol, x[2], edge)) is not None:
                    aux_by[i].append(x)
            aux_enc.clear()
            blocks = False
        if not blocks:
            nb = balance_aux(ivs, aux_by, kidx, N, ps_est, pid, fb=fb)
            if nb:
                rep.setdefault("warnings", []).append("%d other-track packets moved next door for video room" % nb)
        for i in range(0 if blocks else len(ivs)):
            b_, r_ = video_room(ivs, i, aux_by[i], kidx, N, ps_est, pid, secs, fb)
            base.append(b_)
            tight.append(r_)
        # with --lost the gap's video bytes are known only as the room the cues leave around the other tracks
        # (a long gap: around what the minute before it says they take)
        other = sum(x[0] for tr, x in stats.items() if tr != vtn) if blocks else sum(base)
        orig_vbps = ((B - A - other) if lost else stats.get(vt["number"], [0, 0])[0]) * 8 / gap_s
        if why_b:
            raise JoinRefuse(why_b)
        ramp_i = ramp_start(ivs, getattr(a, "ramp_at", None))
        for c, (i0, i1) in enumerate(chunk_ranges([secs(iv["end_t"] - iv["t"]) for iv in ivs], CHUNK_S, ramp, ramp_i)):
            chunks.append(dict(i0=i0, i1=i1, k0=kidx[i0], k1=kidx[i1] if i1 < len(kidx) else N))
            if not blocks:  # blocks: build_chunk sets them, with the chunk's block of the other tracks
                chunks[c]["bps"], chunks[c]["maxr"] = chunk_rate(ivs, i0, i1, tight[i0:i1], secs)
        rate_info = {"chunks": len(chunks), "orig_video_bps": int(orig_vbps), "per_chunk": []}
        if not blocks:
            rate_info = {"chunks": len(chunks), "orig_video_bps": int(orig_vbps),
                         "avg_bps": int(sum(ch["bps"] * (ch["k1"] - ch["k0"]) for ch in chunks) / N),
                         "per_chunk": [chunk_report(ivs, ch, secs) for ch in chunks]}

    aux_blocks = aux_of = None
    if blocks:
        cd = [secs(ivs[ch["i1"] - 1]["end_t"] - ivs[ch["i0"]]["t"]) for ch in chunks]
        aux_blocks = [(chunks[c0]["i0"], chunks[c1 - 1]["i1"], c0, c1)
                      for c0, c1 in aux_ranges(chunks, cd, ramp_start(ivs, getattr(a, "ramp_at", None)) if sound_by_blocks(a, ramp) else None, getattr(a, "at", None) is not None)]
        aux_of = [b for b, x in enumerate(aux_blocks) for _c in range(x[2], x[3])]
    lap("rest")
    rep["video_target"]["chunks"] = len(chunks)
    if blocks and not long_gap:  # the made packets (copies, frames, TrueHD, kept text) wait for their block's turn
        kept_by, aux_by, rmap = aux_by, [[] for _ in ivs], {}
    return SimpleNamespace(
        a=a, rep=rep, work=work, orig=orig, src=src, truth=truth, sc=sc, tk=tk, secs=secs, otr=otr, vt=vt, vtn=vtn,
        nal_len=nal_len, ivs=ivs, ivt=ivt, end_t=end_t, A=A, B=B, ca=ca, cb=cb, cA=cA, cB=cB, gap_s=gap_s, lost=lost,
        nxt=nxt, after_v=after_v, ogap=ogap, stats=stats, strat=strat, aux_by=aux_by, vpk=vpk, keep_ps=keep_ps, pid=pid,
        chunks=chunks, rate_info=rate_info, tight=tight, v=v, repl=repl, v_start=v_start, target=target, kidx=kidx, N=N, fps=fps,
        enc=enc, bpatch=bpatch, tmp=tmp, timed=timed, clock=clock, ps_identical=ps_identical, sps_id=sps_id,
        aud_drop=aud_drop, head_drop=head_drop, drop_lead=dropped if vt["codec"] in ("V_MPEG4/ISO/AVC", "V_MPEG2") else [],  # HEVC RASL stay: the BLA at B skips them
        sps_shared=sps_shared, tvoids=tvoids, meta=meta, fb=fb, rpus=rpus, cc=cc, xpatch=xpatch, xkey=xkey,
        copy_video=vpk is not None, vkeys=sorted(t for p in vpk for t, k, _d in p if k) if pics else None,
        # a long gap, or a short one with a live ramp: what aux_block and build_chunk make the other tracks' packets and the rates from
        dts_reset=dts_reset, live=getattr(a, "at", None) is not None, aux_blocks=aux_blocks, aux_of=aux_of, aux_have=[], aux_done=set(), aux_made=set(), aux_enc=aux_enc, thd_edges={},
        ahash=getattr(a, "ahash", None), otracks=orig.tracks, aux_cmd=aux_cmd, aux_make=aux_make, lay=lay, tol=tol, edge=edge, rm=rm, rmap=rmap, toffs=toffs, off=off, kept_by=kept_by, ps_est=ps_est)


def extra_video(t2, k, c):
    """[(track, ticks, data, dur, key, stored-at ticks)] of the stretch of video track t2, the k-th of the file: encoded on the GPU
    as the first track is (own parameter sets, the donor's RPU / HDR10+ SEI of each picture, the donor's k-th video
    track when it is of t2's size), at the original's rate for the track, a keyframe at every cue time; the first
    track's room takes what these leave. c: plan's locals. Its pictures sit at the first track's display times."""
    a, orig, otr, ivs, vtn, strat, oprof, rstreams, rvs, rm, truth, ogap, ovid, nxt, A, cA, voff, off, so = (
        c[x] for x in ("a", "orig", "otr", "ivs", "vtn", "strat", "oprof", "rstreams", "rvs", "rm", "truth", "ogap", "ovid",
                       "nxt", "A", "cA", "voff", "off", "so"))
    secs, tmp, timed, target, kidx, N, fps, repl, src, enc, stats, gap_s, vcues, rep, xpatch = (
        c[x] for x in ("secs", "tmp", "timed", "target", "kidx", "N", "fps", "repl", "src", "enc", "stats", "gap_s", "vcues",
                       "rep", "xpatch"))
    n2, s2, ovs2 = t2["number"], strat[t2["number"]], oprof.get(t2["number"], {})
    s2["strategy"] = "encode"
    after2 = [(t, d) for tr, t, _k, d, _du in nxt[3] if tr == n2] if nxt else []
    vt2 = stretch_ps(orig, t2, A, after2[0][1] if after2 else b"")
    pv2 = parse_cp(vt2["codec"], vt2["private"])
    nl2 = pv2["nal_len"]
    dropped, lead, bp2, why = junction_at_b(vt2["codec"], nl2, after2)
    if why or dropped or lead:
        raise Refuse("video track %d: %s" % (n2, why or "leading pictures at the end of the gap"))
    # its own frame times: the cue of every frame names the cluster it is stored in (the tracks' frames sit a frame apart)
    B = ivs[-1]["end_pos"]
    cu = sorted((t, orig.seg + p) for t, tr, p in orig.cues if tr == n2)
    T2 = sorted({t for t, p in cu if A <= p < B})
    if not T2 or (truth and T2 != sorted(t for t, _h in ogap.get(n2, []))):
        raise Refuse("video track %d: its cues do not name the frames in the gap" % n2)
    kidx2 = [sum(1 for t, p in cu if A <= p < iv["pos"]) for iv in ivs]
    nxt2 = min((t for t, p in cu if p >= B), default=T2[-1] + 1)
    c["lay"][n2] = (T2[0], nxt2, [T2[min(j, len(T2) - 1)] for j in kidx2])
    N2 = len(T2)
    fam = "h264" if vt2["codec"] == "V_MPEG4/ISO/AVC" else "hevc"
    e2 = enc if enc.startswith(fam + "_") else next((g for g in getattr(a, "video_gpus", None) or () if g.startswith(fam + "_")), "")
    if not e2 or is_cpu_enc(e2):  # shortcut: no software path for a further track, add one with the first track's libx26x branches
        raise Refuse("no GPU encoder for video track %d (%s)" % (n2, fam))
    vi = k if k < len(rvs) and (int(rvs[k].get("width") or 0), int(rvs[k].get("height") or 0)) == (t2["w"], t2["h"]) else 0
    rv2 = rvs[vi] if rvs else {}
    hdr2 = {"master": None, "cll": None, "dv": bool(t2.get("dv")), "hdr10plus": False}
    v2 = dict(enc=e2, w=t2["w"], h=t2["h"], fps=fps, pix_fmt=ovs2.get("pix_fmt", "yuv420p"), primaries=ovs2.get("color_primaries"),
              trc=ovs2.get("color_transfer"), space=ovs2.get("color_space"), range=ovs2.get("color_range"), donor=donor_tags(ovs2, rv2), hdr=hdr2, x264=[],
              x265=[], preset=getattr(a, "video_preset", None), vidx=vi)
    r2 = {}
    v2.update(donor_fit(src, repl, cA, voff, (t2["w"], t2["h"]), ovs2, rv2, r2, k, vi))
    if r2:
        rep.setdefault("extra_video", {})[str(n2)] = r2
    meta = own_meta(orig, vcues, n2, A, nl2) if vt2["codec"] == "V_MPEGH/ISO/HEVC" else []
    want = {t: secs(t) + voff - so for t in T2}
    kept2 = kept_meta(getattr(a, "hdrm", None), n2, {t: t for t in want})
    allm = meta + [x for p in kept2.values() for x in p]
    hdr2["hdr10plus"] = any(_is_hdr10plus_sei(x) for x in allm)
    hdr2["dv"] = hdr2["dv"] or any(_is_rpu(x) for x in allm)
    dn = sorted(x["number"] for x in rm.tracks.values() if x["type"] == 1) if rm else []
    dtr = dn[vi] if vi < len(dn) else None  # the donor's track the pictures come from
    rpus = None
    if vt2.get("dv") == (5, 0) and vt2["codec"] == "V_MPEGH/ISO/HEVC":
        if v2.get("pre_vf") or v2.get("post_vf") or v2.get("fit"):
            raise Refuse("a profile 5 picture takes no filter: it would change the IPT samples")
        rpus = {j: [x] for j, x in donor_rpus(rm, want, track=dtr).items()}
        meta = [x for x in meta if not _is_rpu(x)]
    elif meta or kept2:
        meta, rpus = donor_meta(vt2, v2, rv2, rm, want, meta, track=dtr, kept=kept2)
    got = meta + [x for p in (rpus or {}).values() for x in p]
    s2["loses"] = loses_text(1, vt2, None, v2, dict(hdr2, dv=hdr2["dv"] and not any(_is_rpu(x) for x in got),
                                                     hdr10plus=hdr2["hdr10plus"] and not any(_is_hdr10plus_sei(x) for x in got)))
    pid = pick_ps_ids(vt2["codec"], pv2["nals"])
    if fam == "hevc":
        pid, _sh, _est = share_sps(v2, vt2, pv2, pid, repl, cA + off - so, tmp, s2["notes"],
                                   gpu=tuple(dict.fromkeys([e2] + list(getattr(a, "video_gpus", None) or ()))))
    X = SimpleNamespace(vt=vt2, v=v2, keep_ps=length_prefixed(pv2["nals"], nl2), pid=pid, nal_len=nl2, meta=meta, rpus=rpus)
    bps = max(0.85 * stats.get(n2, [0, 0])[0] * 8 / gap_s, 2e5)
    out = []
    # no ramp: all of it is encoded inside plan() before the first piece, so extra pieces only add encodes
    for i0, i1 in chunk_ranges([secs(iv["end_t"] - iv["t"]) for iv in ivs], CHUNK_S):
        k0, k1 = kidx2[i0], kidx2[i1] if i1 < len(kidx2) else N2
        f = tmp("xv_%d_%d.mkv" % (n2, i0))
        timed(video_cmd(v2, repl, secs(T2[k0]) + voff - so - 0.3 / float(fps), (k1 - k0) / float(fps) + 1.0, bps, bps * 1.5, bps * 1.5,
                        [kidx2[i] - k0 for i in range(i0, i1)], f, frames=k1 - k0))
        pk = vpackets(X, f, T2[k0:k1])
        _rm_quiet(f)
        out += [(n2, t_, data, None, key, d) for (t_, key, data), d in zip(pk, sorted(p[0] for p in pk))]
    if bp2:
        xpatch.append((after2[0][1], bp2))
    s2["notes"].append("encoded by %s at %d kbps" % (e2, bps / 1000))
    return out


HDR10P = b"\xb5\x00\x3c\x00\x01"  # ITU-T T.35 country 0xB5, provider 0x003C, oriented code 1: HDR10+ (SMPTE ST 2094-40)


def _is_hdr10plus_sei(nal: bytes) -> bool:
    if len(nal) < 3 or (nal[0] >> 1) & 0x3F != 39 or nal[2] != 4:  # a prefix SEI NAL whose first message is user_data_registered_itu_t_t35
        return False
    i = 3
    while i < len(nal) and nal[i] == 0xFF:
        i += 1
    return nal[i + 1:i + 6] == HDR10P


def own_meta(orig, vcues, vtn, A, nal_len, back=4, B=None, el=None):
    """[HDR10+ SEI NAL, Dolby Vision RPU NAL] (the ones the original has, bytes as it wrote them): what every rebuilt
    picture carries when the donor cannot give its own, so a Dolby Vision screen stays in its mode. The last seen in the
    `back` cue intervals before A; when none is found there (those bytes can be lost with the stretch), the first ones
    in the `back` intervals from B, then in the file's first `back` intervals.
    el: a list that gets True when a profile 7 enhancement layer NAL (type 63) is among the pictures read"""
    # shortcut: the repeat (RPU levels and HDR10+ curves are per scene) is only the fallback, for a donor that is not
    # the same kind, size and format or lacks a picture's metadata (donor_meta); a long gap then shows one scene's levels
    def scan(lo, hi, first):
        got = {}
        for _p, _e, _ts, blocks in orig.clusters(lo, hi, strict=False):
            for tr, _t, _k, d, _du in blocks:
                for n in split_nals(d, nal_len) if tr == vtn else ():
                    if n and (n[0] >> 1) & 0x3F == 63 and el is not None:
                        el[:] = [True]
                    k = "rpu" if n and (n[0] >> 1) & 0x3F == 62 else "sei" if _is_hdr10plus_sei(n) else None
                    if k and not (first and k in got):
                        got[k] = bytes(n)
        return got

    ps = [p for _t, p in vcues]
    pos = [p for p in ps if p < A][-back:]
    have = scan(pos[0], A, False) if pos else {}
    for lo_i in ([k for k, p in enumerate(ps) if B is not None and p >= B][:1] if B is not None else []) + [0]:
        if have or not ps:  # one kind found before A: the file lacks the other; reading more (4K: ~100 MB a pass) finds nothing
            break
        hi = ps[lo_i + back] if lo_i + back < len(ps) else orig.end
        have = {**scan(ps[lo_i], hi, True), **have}
    return [have[k] for k in ("sei", "rpu") if k in have]


def _is_rpu(x):
    return bool(x) and (x[0] >> 1) & 0x3F == 62


def _is_av1_dolby_or_plus(p):
    return p[:4] in (AV1_DV, AV1_HDR10P)


def _mkv_start(m):
    """format start_time (s) of a Matroska donor; 0 for any other layout or when ffprobe cannot read it (the old behaviour)"""
    path = getattr(m, "path", None)  # only MkvLayout keeps its path
    if not path:
        return 0.0
    try:
        return float(ffprobe_json(path, "-show_entries", "format=start_time").get("format", {}).get("start_time") or 0)
    except Exception:  # shortcut: any probe failure means 0, the old behaviour; upgrade if donors with unprobeable starts show up
        return 0.0


def dv7_layers(m, vt, spots=(0.25, 0.5, 0.75)):
    """(enhancement layer NALs in the track, an RPU that is not a minimum EL or cannot be read) over one cue interval
    at each spot of a profile 7 file: the EL of a MEL file is empty (the GPU rebuild drops it and the RPU's EL mapping);
    a FEL's residual is picture detail no GPU encode can rebuild"""
    from . import dvrpu
    cues = m.vcues()
    n = parse_cp(vt["codec"], vt["private"])["nal_len"]
    el = full = False
    for f in spots:
        i = min(int(len(cues) * f), len(cues) - 2)
        for _p, _e, _ts, blocks in m.clusters(cues[i][1], cues[i + 1][1], strict=False) if i >= 0 else ():
            for tr, _t, _k, d, _du in blocks:
                for x in split_nals(d, n) if tr == m.vtrack else ():
                    ty = (x[0] >> 1) & 0x3F if x else 0
                    el |= ty == 63
                    if ty == 62:
                        h = dvrpu.parse_rpu(bytes(x))
                        full |= h is None or bool(h.get("nlq")) and not dvrpu.is_mel(h)
    return el, el and full


def el_free_meta(meta):
    """profile 7 with its EL in the track: the original's RPU as the rebuilt pictures can carry it, without its EL
    mapping. Only a minimum EL (no residual) is left out; a full one refuses the original."""
    from . import dvrpu
    if any(h is None or h.get("nlq") and not dvrpu.is_mel(h) for h in map(dvrpu.parse_rpu, filter(_is_rpu, meta))):
        raise OrigRefuse("Dolby Vision profile 7 with a full enhancement layer: its residual cannot be rebuilt")
    return [no_el(x) if _is_rpu(x) else x for x in meta]


def no_el(nal: bytes) -> bytes:
    """a profile 7 RPU as a base layer alone needs it (no EL mapping); Refuse when it cannot be rewritten"""
    from . import dvrpu
    out = dvrpu.drop_el(nal)
    if out is None:
        raise Refuse("a Dolby Vision RPU of the stretch cannot be rewritten without its enhancement layer mapping")
    return out


def donor_rpus(m, want, pick=_is_rpu, what="Dolby Vision RPU", av1=False, track=None):
    """{key: the donor's NAL (pick) of the picture shown at that time} for a stretch whose pictures each take the
    donor's own. m: the donor's MkvLayout (the original itself when it is readable); want: {key: the picture's time
    in the donor, seconds}. A picture is matched by display time, not packet order: our GOPs differ from the donor's.
    Refuse when any picture of the stretch has no such NAL in the donor."""
    if m is None:
        raise Refuse("the donor's container cannot be read: no per-picture %s" % what)
    track = track or m.vtrack  # the donor's video track the pictures come from
    vt = m.tracks[track]
    if vt["codec"] != ("V_AV1" if av1 else "V_MPEGH/ISO/HEVC"):
        raise Refuse("a stretch with per-picture %s needs a %s donor" % (what, "AV1" if av1 else "HEVC"))
    n, sc = (0 if av1 else parse_cp(vt["codec"], vt["private"])["nal_len"]), m.scale / NS
    # ffmpeg's -ss (our decode) counts from the donor's start_time; Matroska block times do not. An Mp4Layout already shifts.
    st = _mkv_start(m)
    cues = [(t * sc - st, p) for t, p in m.vcues()]
    lo, hi = min(want.values()), max(want.values())
    i0 = max([i for i, (t, _p) in enumerate(cues) if t <= lo - 1.0] or [0])
    i1 = next((i for i, (t, _p) in enumerate(cues) if t > hi + 1.0), None)
    found = {}
    for _p, _e, _ts, blocks in m.clusters(cues[i0][1], cues[i1][1] if i1 else m.end, strict=False):
        for tr, t, _k, d, _du in blocks:
            if tr == track and av1:  # every Dolby / HDR10+ metadata OBU of the donor's temporal unit, in its order
                try:
                    r = [o for ty, o, p in split_obus(d) if ty == 5 and pick(p)]
                except ValueError:
                    r = []
                if r:
                    found[t * sc - st] = b"".join(r)
            elif tr == track:
                r = [x for x in split_nals(d, n) if pick(x)]
                if r:
                    found[t * sc - st] = bytes(r[-1])
    ts = sorted(found)
    tol = 0.45 * statistics.median(b - a for a, b in zip(ts, ts[1:])) if len(ts) > 1 else 0.0
    out, bad = {}, 0
    for k, x in want.items():
        j = bisect.bisect_left(ts, x)
        near = min((ts[i] for i in (j - 1, j) if 0 <= i < len(ts)), key=lambda y: abs(y - x), default=None)
        if near is None or abs(near - x) > tol:
            bad += 1
        else:
            out[k] = found[near]
    if bad:
        raise Refuse("the donor has no %s for %d of %d pictures of the stretch" % (what, bad, len(want)))
    return out


def donor_av1_meta(vt, v, rv, rm, want):
    """{key: [the donor's T.35 Dolby Vision / HDR10+ metadata OBUs of the picture shown at that time, joined]} for
    an AV1 stretch, or None (the report then says the metadata is lost) when the donor is not AV1 of our size and
    format, is filtered, or lacks them on a picture"""
    if ((int(rv.get("width") or 0), int(rv.get("height") or 0)) != (vt["w"], vt["h"]) or rv.get("pix_fmt") != v.get("pix_fmt")
            or v.get("pre_vf") or v.get("post_vf") or v.get("fit")):
        return None
    try:
        return {k: [x] for k, x in donor_rpus(rm, want, _is_av1_dolby_or_plus, "Dolby Vision / HDR10+ OBU", av1=True).items()}
    except Refuse:
        return None


def add_av1_meta(data: bytes, meta: bytes) -> bytes:
    """the temporal unit's OBUs (each with a size field) with the metadata OBUs in front of its first frame (header) OBU"""
    ob = split_obus(data)
    k = next((i for i, (t, _o, _p) in enumerate(ob) if t in (3, 6)), len(ob))
    return b"".join(o for _t, o, _p in ob[:k]) + meta + b"".join(o for _t, o, _p in ob[k:])


def kept_meta(hdrm, track, ticks):
    """{key: [NAL, ...]} of the original's own HDR10+ SEI / RPU NALs of each picture, from a loaded subkeep.HdrTap file
    (hdrm: what subkeep.load gave). ticks: {key: the picture's block time in the track's ticks}. Every key takes the record
    nearest its time, with no cut-off: its own when the model of a lost stretch is right, a neighbour's otherwise (the RASL
    pictures of an open-GOP CRA, whose records lie past the tapped range, take the last pictures before it). No record for
    the track gives {}."""
    recs = sorted((t, d) for _p, tr, t, _du, d in (hdrm[1] if hdrm else ()) if tr == track)
    if not recs:
        return {}
    ts = [t for t, _d in recs]
    out = {}
    for k, x in ticks.items():
        j = bisect.bisect_left(ts, x)
        near = min((i for i in (j - 1, j) if 0 <= i < len(ts)), key=lambda i: abs(ts[i] - x))
        d, nals, i = recs[near][1], [], 0
        while i < len(d):
            ln = int.from_bytes(d[i:i + 4], "big")
            nals.append(bytes(d[i + 4:i + 4 + ln]))
            i += 4 + ln
        out[k] = nals
    return out


def donor_meta(vt, v, rv, rm, want, meta, plus=None, track=None, drop_el=False, kept=None):
    """(meta, {key: [NAL, ...]}) of a profile 8 / HDR10+ stretch: each picture takes the donor's own RPU (donor also
    profile 8) and HDR10+ SEI for its display time when the donor's picture is our size and format, unfiltered, and
    has them on every picture of the stretch; a kind it cannot give stays in meta, the original's last, repeated.
    A profile 7 original (its RPU, with or without an EL in the track) takes a profile 7 or 8 donor's. drop_el: the original's
    track carries an EL that the rebuilt pictures cannot: every RPU they take loses its EL mapping.
    kept: {key: [NAL, ...]} the original's own (kept_meta): a kind it has is taken from there for every picture (kept_meta
    gives every picture a record), so the donor and the repeat in meta stay off for that kind. With drop_el, if any kept
    RPU cannot lose its EL mapping, none of the stretch's kept RPUs is used (the donor's or the repeat decide)"""
    odv = vt.get("dv")
    kept = kept or {}
    if drop_el:
        try:
            for n in kept.values():
                for x in n:
                    _is_rpu(x) and no_el(x)
        except (Refuse, ValueError):  # the keep must not break a rebuild that worked without it: its RPUs stay off, the SEI stay
            log.warning("kept Dolby Vision RPUs left out of the stretch: one cannot be rewritten without its EL mapping")
            kept = {k: [x for x in n if not _is_rpu(x)] for k, n in kept.items()}
    have = [p for p in (_is_rpu, _is_hdr10plus_sei) if any(p(x) for n in kept.values() for x in n)]
    dv = [sd for sd in rv.get("side_data_list") or [] if "dv_bl_signal_compatibility_id" in sd]
    same = ((int(rv.get("width") or 0), int(rv.get("height") or 0)) == (vt["w"], vt["h"])
            and rv.get("pix_fmt") == v.get("pix_fmt") and not (v.get("pre_vf") or v.get("post_vf") or v.get("fit")))
    kinds = []
    if _is_rpu not in have and same and odv and dv and (odv[0] == 8 and dv[0].get("dv_profile") == 8
                                or odv[0] == 7 and dv[0].get("dv_profile") in (7, 8)):
        kinds.append((_is_rpu, "Dolby Vision RPU"))
    if _is_hdr10plus_sei not in have and same and (any(_is_hdr10plus_sei(x) for x in meta) if plus is None else plus):
        kinds.append((_is_hdr10plus_sei, "HDR10+ SEI"))
    per = {k: [no_el(x) if drop_el and _is_rpu(x) else x for x in kept.get(k, [])] for k in want}
    meta = [x for x in meta if not any(p(x) for p in have)]
    for pick, what in kinds:
        try:
            got = donor_rpus(rm, want, pick, what, track=track)
        except Refuse:
            continue
        for k, x in got.items():
            per[k].append(no_el(x) if drop_el and pick is _is_rpu else x)
        meta = [x for x in meta if not pick(x)]
    return meta, (per if any(per.values()) else None)


def sei_msgs(nal: bytes, hevc: bool):
    """[(payload type, payload bytes)] of an SEI NAL (H.264 type 6, HEVC prefix type 39); [] for any other NAL"""
    if len(nal) < 3 or ((nal[0] >> 1) & 0x3F if hevc else nal[0] & 0x1F) != (39 if hevc else 6):
        return []
    b, i, out = nal[2 if hevc else 1:].replace(b"\0\0\3", b"\0\0"), 0, []
    try:
        while i < len(b) and not (b[i] == 0x80 and i == len(b) - 1):
            pt = sz = 0
            while b[i] == 255:
                pt, i = pt + 255, i + 1
            pt, i = pt + b[i], i + 1
            while b[i] == 255:
                sz, i = sz + 255, i + 1
            sz, i = sz + b[i], i + 1
            out.append((pt, b[i:i + sz]))
            i += sz
    except IndexError:
        pass
    return out


def is_a53(m) -> bool:
    """an SEI message (type, payload) that is ATSC A/53 closed-caption data: T.35 B5 0031 "GA94" type 3 cc_data"""
    return m[0] == 4 and m[1][:8] == b"\xb5\x00\x31GA94\x03"


def sei_nal(msgs, head: bytes) -> bytes:
    """an SEI NAL with NAL header head holding msgs [(payload type, payload bytes)]"""
    raw = b"".join(bytes([255] * (t // 255) + [t % 255] + [255] * (len(p) // 255) + [len(p) % 255]) + p for t, p in msgs) + b"\x80"
    out, z = bytearray(), 0
    for c in raw:
        if z >= 2 and c <= 3:  # emulation prevention
            out.append(3)
            z = 0
        out.append(c)
        z = z + 1 if c == 0 else 0
    return head + bytes(out)


def static_sei(hdr) -> bytes | None:
    """one HEVC prefix SEI NAL with the original's mastering display (137) and content light level (144) messages"""
    msgs = []
    if hdr.get("master"):
        n = [int(x) for x in re.findall(r"\d+", hdr["master"])]  # G, B, R, WP, L: the order D.2.28 gives c = 0..2
        msgs.append((137, struct.pack(">8H2I", *n)))
    if hdr.get("cll"):
        msgs.append((144, struct.pack(">2H", *map(int, hdr["cll"].split(",")))))
    return sei_nal(msgs, b"\x4e\x01") if msgs else None


def a53_nal(payload: bytes, hevc: bool) -> bytes:
    """an SEI NAL (H.264 or HEVC prefix) holding one A/53 message"""
    return sei_nal([(4, payload)], b"\x4e\x01" if hevc else b"\x06")


def drop_a53(nal: bytes, hevc: bool):
    """nal without its A/53 messages (the encoder's own captions, from the decoder's side data); None if nothing is left"""
    ms = sei_msgs(nal, hevc)
    if not any(map(is_a53, ms)):
        return nal
    keep = [m for m in ms if not is_a53(m)]
    return sei_nal(keep, nal[:2 if hevc else 1]) if keep else None


def own_has_cc(orig, vcues, vtn, A, nal_len, hevc, back=4):
    """whether the original's pictures in the `back` cue intervals before A carry A/53 closed captions"""
    pos = [p for _t, p in vcues if p < A][-back:]
    for _p, _e, _ts, blocks in orig.clusters(pos[0], A, strict=False) if pos else ():
        for tr, _t, _k, d, _du in blocks:
            if tr == vtn and any(is_a53(m) for x in split_nals(d, nal_len) for m in sei_msgs(x, hevc)):
                return True
    return False


def own_note(orig, vcues, vtn, A, nal_len):
    """the encoder's text note (user data, SEI message 5) of the last HEVC key frame before A, length-prefixed; b"" without one"""
    pos = [p for _t, p in vcues if p < A][-1:]
    for _p, _e, _ts, blocks in orig.clusters(pos[0], A, strict=False) if pos else ():
        for tr, _t, key, d, _du in blocks:
            if tr == vtn and key:
                ms = [m for x in split_nals(d, nal_len) for m in sei_msgs(x, True) if m[0] == 5]
                return length_prefixed([sei_nal(ms, b"\x4e\x01")], nal_len) if ms else b""
    return b""


def donor_cc(m, want, hevc):
    """{key: [SEI NAL, ...]} of the A/53 closed captions of the donor's picture shown at each time of want (in the
    original's codec); a key whose picture has none is left out. The donor in readable mode is the file itself."""
    if m is None or m.tracks[m.vtrack]["codec"] not in ("V_MPEG4/ISO/AVC", "V_MPEGH/ISO/HEVC"):
        return {}
    vt = m.tracks[m.vtrack]
    dh = vt["codec"] == "V_MPEGH/ISO/HEVC"
    n, sc = parse_cp(vt["codec"], vt["private"])["nal_len"], m.scale / NS
    cues = [(t * sc, p) for t, p in m.vcues()]
    lo, hi = min(want.values()), max(want.values())
    i0 = max([i for i, (t, _p) in enumerate(cues) if t <= lo - 1.0] or [0])
    i1 = next((i for i, (t, _p) in enumerate(cues) if t > hi + 1.0), None)
    pics = {}
    for _p, _e, _ts, blocks in m.clusters(cues[i0][1], cues[i1][1] if i1 else m.end, strict=False):
        for tr, t, _k, d, _du in blocks:
            if tr == m.vtrack:
                pics[t * sc] = [x[1] for y in split_nals(d, n) for x in sei_msgs(y, dh) if is_a53(x)]
    ts = sorted(pics)
    tol = 0.45 * statistics.median(b - a for a, b in zip(ts, ts[1:])) if len(ts) > 1 else 0.0
    out = {}
    for k, x in want.items():
        j = bisect.bisect_left(ts, x)
        near = min((ts[i] for i in (j - 1, j) if 0 <= i < len(ts)), key=lambda y: abs(y - x), default=None)
        if near is not None and abs(near - x) <= tol and pics[near]:
            out[k] = [a53_nal(p, hevc) for p in pics[near]]
    return out


def add_meta(data: bytes, n: int, meta, hevc: bool = True, strip: bool = False) -> bytes:
    """length-prefixed access unit with the SEI in front of its first picture NAL and (HEVC) the RPU as its last NAL;
    strip: our own A/53 captions go, the donor's in meta replace them"""
    typ = (lambda x: (x[0] >> 1) & 0x3F) if hevc else (lambda x: x[0] & 0x1F)  # noqa: E731
    sei, rpu = [m for m in meta if typ(m) != 62], [m for m in meta if typ(m) == 62]
    nals = [y for x in split_nals(data, n) if (y := drop_a53(x, hevc) if strip else x) is not None]
    # the encoder writes the donor frame's mastering display / light level at its keyframes: ours (the original's) replace them
    if hevc and any(t in (137, 144) for m in sei for t, _p in sei_msgs(m, True)):
        st = {137, 144}  # ours has one kind only when the original has no other: the donor's must not take its place
        nals = [x if not (ms := sei_msgs(x, True)) or not any(t in st for t, _p in ms) else
                sei_nal(keep, x[:2]) if (keep := [(t, p) for t, p in ms if t not in st]) else None for x in nals]
        nals = [x for x in nals if x is not None]
    k = next((i for i, x in enumerate(nals) if x and (typ(x) < 32 if hevc else 1 <= typ(x) <= 5)), len(nals))
    return length_prefixed(nals[:k] + sei + nals[k:] + rpu, n)


def _hevc_hrd_skip(r: Bits, msl: int):
    """r past the hrd_parameters(1, msl) it is at (E.2.2)"""
    nal, vcl = r.u(1), r.u(1)
    sub = 0
    if nal or vcl:
        sub = r.u(1)
        if sub:
            r.u(19)
        r.u(8)
        if sub:
            r.u(4)
        r.u(15)
    for _ in range(msl + 1):
        general = r.u(1)
        within = 1 if general else r.u(1)
        low = 0
        if within:
            r.ue()
        else:
            low = r.u(1)
        cnt = 0 if low else r.ue()
        for _ in range((nal + vcl) * (cnt + 1)):  # sub_layer_hrd_parameters: one list for each of the two flags
            r.ue()
            r.ue()
            if sub:
                r.ue()
                r.ue()
            r.u(1)


def drop_hrd(codec: str, nal: bytes) -> bytes:
    """our SPS without the HRD of its VUI (decoding uses none; its bit and buffer rates differ from one encode of a
    stretch to the next, and a same-id SPS with other bytes makes a decoder set itself up again). Any other NAL, an
    SPS with no HRD and one this cannot read (scaling matrix, POC type 1, PCM: those cannot be shared either) as it is"""
    try:
        if codec == "V_MPEG4/ISO/AVC":
            if nal[0] & 0x1F != 7:
                return nal
            rb = _unesc(nal[1:])
            r = Bits(rb)
            prof = r.u(8)
            r.u(16)
            r.ue()
            if prof in H264_HIGH:
                if r.ue() == 3:
                    r.u(1)
                r.ue()
                r.ue()
                r.u(1)
                if r.u(1):
                    return nal
            r.ue()
            poc = r.ue()
            if poc == 1:
                return nal
            if poc == 0:
                r.ue()
            r.ue()
            r.u(1)
            r.ue()
            r.ue()
            if not r.u(1):
                r.u(1)
            r.u(1)
            if r.u(1):
                for _ in range(4):
                    r.ue()
            if not r.u(1):
                return nal
            _h264_vui_reorder(r)
            if not r.hrd:
                return nal
            r.i = r.ps_at
            return nal[:1] + _esc(_splice_bits(rb, r.hrd_at, r.ps_at + 1, [(0, 1), (0, 1), (r.u(1), 1)]))
        if nal_type(codec, nal) != 33:
            return nal
        f = hevc_sps_fields(nal)
        if "vui_at" not in f:
            return nal
        rb = _unesc(nal[2:])
        r = Bits(rb)
        r.i = f["vui_at"]
        if not r.u(1):
            return nal
        if r.u(1) and r.u(8) == 255:
            r.u(32)
        if r.u(1):
            r.u(1)
        if r.u(1):
            r.u(4)
            if r.u(1):
                r.u(24)
        if r.u(1):
            r.ue()
            r.ue()
        r.u(3)  # neutral chroma, field_seq, frame_field_info
        if r.u(1):  # default display window
            for _ in range(4):
                r.ue()
        if not r.u(1):  # no timing info, no HRD
            return nal
        r.u(64)
        if r.u(1):
            r.ue()
        lo = r.i
        if not r.u(1):
            return nal
        _hevc_hrd_skip(r, f["max_sub_layers_minus1"])
        return nal[:2] + _esc(_splice_bits(rb, lo, r.i, [(0, 1)]))
    except (IndexError, ValueError):
        return nal


def own_nals(codec: str, data: bytes, n: int, ref=()) -> bytes:
    """a length-prefixed access unit of ours without the encoder's own parameter sets (every key frame brings the
    stretch's, see own_sets) and without its buffering period and picture timing SEI messages (they describe the
    HRD drop_hrd took out); other SEI stays. An in-band set that is not (HRD aside) one of ref, the encode's
    CodecPrivate sets, would have decoded the slices against a set we then drop: ToolError"""
    hevc = codec == "V_MPEGH/ISO/HEVC"
    out = []
    for x in split_nals(data, n):
        if x and nal_type(codec, x) in ((32, 33, 34) if hevc else (7, 8)):
            if ref and drop_hrd(codec, x) not in ref:
                raise ToolError("our encode's in-band %s differs from its CodecPrivate one in more than the HRD"
                                % ({32: "VPS", 33: "SPS", 34: "PPS", 7: "SPS", 8: "PPS"}[nal_type(codec, x)]))
            continue
        ms = sei_msgs(x, hevc) if x else []
        if any(t in (0, 1) for t, _p in ms):
            if not (keep := [m for m in ms if m[0] not in (0, 1)]):
                continue
            x = sei_nal(keep, x[:2 if hevc else 1])
        out.append(x)
    return length_prefixed(out, n)


_OWN_PS_LOCK = threading.Lock()


def own_sets(S, nals):
    """(ids, our sets as every key frame of the encode that wrote nals carries them): HRD dropped, the ids of ours.
    The first encode of the stretch fixes the sets (S.pid). A later one whose sets are the same bytes shares them;
    one that still differs in what decoding uses (a floor_v encode, whose sizes and rates differ, is the expected
    case) never puts other bytes under an id in use: it gets ids of its own, or the stretch's first when none is free
    (a warning; the chunk plays, its decoder re-inits at a key frame). Every
    set is as long as the encode's own or shorter (its ids may take a bit more), so S.ps_est holds"""
    codec = S.vt["codec"]
    norm = [drop_hrd(codec, x) for x in nals]
    with _OWN_PS_LOCK:
        book = S.__dict__.setdefault("own_ps", [])
        for sets, ids, _out in book:
            if sets == norm:
                return ids, norm
        if book:
            used = list(split_nals(S.keep_ps, S.nal_len)) + [x for _s, _i, out in book for x in out]
            try:
                ids = pick_ps_ids(codec, used)
            except Refuse:  # a rebuild must not fail: the first's ids, other bytes under them (a decoder re-init at a key frame)
                print("stitch: no parameter set id is left for a later encode's sets; they take the stretch's first ids", file=sys.stderr)
                ids = S.pid
        else:
            ids = S.pid
        out = list(split_nals(set_ids(codec, length_prefixed(norm, S.nal_len), S.nal_len, ids), S.nal_len))
        book.append((norm, ids, out))
        return ids, norm


def vpackets(S, path, slots):
    """our packets in decode order, each moved to the original's time slot of the same display rank. Every
    keyframe starts with the original's parameter sets and then ours (other ids, see pick_ps_ids); an AV1 one
    with the original's sequence header, or in a sequence of our own with ours (av1_ours puts it there)"""
    m2, pk = read_stream(path)
    if S.vt["codec"] == "V_AV1":
        pre, ours = b"" if S.v.get("av1_own") else S.keep_ps, [x for x in pk if x[0] == m2.vtrack]
        uv = av1_uv_plans(path) if S.v.get("av1_ed") else [None] * len(ours)
        if len(uv) != len(ours):
            raise ToolError("ffmpeg's AV1 header trace has %d packets, our encode %d" % (len(uv), len(ours)))
        vs = [(ts_, key, av1_ours(S, data, key, m2.tracks[m2.vtrack]["private"], u))
              for (_tr, ts_, key, data, _d), u in zip(ours, uv)]
        new_t = retime([round(x[0] * 1e6) for x in vs], slots)
        if getattr(S, "rpus", None):  # the donor's own Dolby Vision / HDR10+ OBUs of the picture at each target time
            vs = [(t_, key, add_av1_meta(data, S.rpus[nt][0])) for nt, (t_, key, data) in zip(new_t, vs)]
        return [(nt, key, pre + data if key else data) for nt, (_t, key, data) in zip(new_t, vs)]
    if S.vt["codec"] == "V_MPEG2":
        from . import mpeg2
        return mpeg2.fix([(ts_, key, data) for tr, ts_, key, data, _d in pk if tr == m2.vtrack], slots, S.v["m2"]["o"], S.v["m2"])
    if S.vt["codec"] == "V_VP9":
        vs = []
        for tr, ts_, key, data, _d in pk:
            if tr == m2.vtrack:
                data, why = vp9_check(S.v["vp9"], data, key)
                if why:
                    raise ToolError("our VP9 block at %.3f s: %s" % (ts_, ", ".join(why)))
                vs.append((ts_, key, data))
        return [(nt, key, data) for nt, (_t, key, data) in zip(retime([round(x[0] * 1e6) for x in vs], slots), vs)]
    ours = parse_cp(S.vt["codec"], m2.tracks[m2.vtrack]["private"])
    il = getattr(S, "v", {}).get("fake_il")
    og = getattr(S, "v", {}).get("og")
    # our own sets (not the original's, not a shared SPS): the same bytes at every key frame of the stretch, whichever encode
    own = bool(S.pid) and not S.pid.get("share") and not og
    ref = [drop_hrd(S.vt["codec"], x) for x in ours["nals"]]
    conv = lambda data: (own_nals if own else lambda _c, d, _n, _r: d)(S.vt["codec"], convert_nal_length(data, ours["nal_len"], S.nal_len), S.nal_len, ref)  # noqa: E731
    if il is not None:  # fake-interlaced: our SPS and every picture say interlaced
        sps = next(x for x in ours["nals"] if x[0] & 0x1F == 7)
        sp, pp = h264_sps_info(sps), fake_il_pps(next(x for x in ours["nals"] if x[0] & 0x1F == 8))
        ours["nals"] = [fake_il_sps(x) if x is sps else x for x in ours["nals"]]
        conv0 = conv
        conv = lambda data: fake_il_au(conv0(data), S.nal_len, sp, pp, il)  # noqa: E731
    if og:  # under the original's SPS: frame_num and POC counted per IDR, the last group ending at the I (h264_open_plan)
        pre = S.keep_ps + length_prefixed([set_nal_ids(S.vt["codec"], x, S.pid) for x in ours["nals"] if x[0] & 0x1F == 8], S.nal_len)
        raw = [(ts_, key, conv(data)) for tr, ts_, key, data, _d in pk if tr == m2.vtrack]
        groups = [j for j, x in enumerate(raw) if x[1]]
        if not raw or groups[:1] != [0]:
            raise ToolError("the open-GOP encode does not start with an IDR")
        o, vs = og["o"], [None] * len(raw)
        for g, j0 in enumerate(groups):
            j1 = groups[g + 1] if g + 1 < len(groups) else len(raw)
            last = j1 == len(raw) and slots[-1] == S.target[-1]
            nums = h264_open_plan(og["n"], o["fn_bits"], o["poc_type"], o.get("poc_bits", 0), og["i"]) if last else [
                (j % (1 << o["fn_bits"]), 2 * j % (1 << o.get("poc_bits", 1)) if o["poc_type"] == 0 else None)
                for j in range(j1 - j0)]
            if len(nums) != j1 - j0:
                raise ToolError("the last IDR group has %d pictures, the I's frame_num needs %d" % (j1 - j0, len(nums or ())))
            for j in range(j0, j1):
                ts_, key, data = raw[j]
                vs[j] = (ts_, key, og_au(S, data, *nums[j - j0]))
    else:
        ids, sets = own_sets(S, ours["nals"]) if own else (S.pid, ours["nals"])
        pre = S.keep_ps + set_ids(S.vt["codec"], length_prefixed(sets, S.nal_len), S.nal_len, ids)
        vs = [(ts_, key, set_ids(S.vt["codec"], conv(data), S.nal_len, ids))
              for tr, ts_, key, data, _d in pk if tr == m2.vtrack]
    if getattr(S, "meta", None):
        vs = [(t_, key, add_meta(data, S.nal_len, S.meta)) for t_, key, data in vs]
    new_t = retime([round(x[0] * 1e6) for x in vs], slots)
    if getattr(S, "rpus", None):  # the donor's own SEI and RPU of the picture at each target time
        hevc = S.vt["codec"] == "V_MPEGH/ISO/HEVC"
        vs = [(t_, key, add_meta(data, S.nal_len, S.rpus[nt], hevc, getattr(S, "cc", False)))
              for nt, (t_, key, data) in zip(new_t, vs)]
    return [(nt, key, pre + data if key else data) for nt, (_t, key, data) in zip(new_t, vs)]


def _step(S, what):
    """what the piece being built turns to now: a slow piece's log line lists them (livestitch._slow_piece)"""
    S.__dict__.setdefault("steps", []).append((time.time(), what))


def build_chunk(S, c):
    """(file offset, bytes, per-interval report) of chunk c: its video encoded (or copied) and every cue
    interval in it packed into exactly the original's bytes"""
    if getattr(S, "mp4", False):
        from . import mp4stitch
        return mp4stitch.build_chunk(S, c)
    if getattr(S, "avi", False):
        from . import avistitch
        return avistitch.build_chunk(S, c)
    ch, ivs, vtn = S.chunks[c], S.ivs, S.vtn
    i0, i1 = ch["i0"], ch["i1"]
    S.steps = []
    _step(S, "sound")
    blk = aux_fill(S, c) if getattr(S, "aux_blocks", None) else None
    _step(S, "rates")
    # each interval's rate from its room: a long gap's around this block's packets, a short gap's from the plan
    tight = getattr(S, "tight", None) and S.tight[i0:i1] or None
    if blk is not None:
        tight = [video_room(ivs, i, S.aux_by[i], S.kidx, S.N, S.ps_est, S.pid, S.secs, S.fb)[1] for i in range(i0, i1)]
    if blk is not None and "bps" not in ch:
        ch["bps"], ch["maxr"] = chunk_rate(ivs, i0, i1, tight, S.secs)
        S.rate_info["per_chunk"].append(chunk_report(ivs, ch, S.secs))
    rate, filled = {}, set()  # interval -> the rate it was encoded at, where not the chunk's; intervals that took the fill pass
    if S.copy_video:
        vpk = {i: S.vpk[i] for i in range(i0, i1)}
    elif (S.v.get("enc") == "libx265" and X265_JOBS > 1 or S.v.get("enc") in VP9_ENCS) and i1 - i0 > 1:  # vp9_qsv ignores forced key frames (lab 2785): one encode per interval
        vpk, rate = enc_intervals(S, i0, i1)
    else:
        vpk, xk = {}, getattr(S, "xkey", None)
        for a, b, bps, maxr in rate_runs(ivs, i0, i1, tight, S.secs) if tight else [(i0, i1, ch["bps"], ch["maxr"])]:
            has_x = xk is not None and S.kidx[a] <= xk < (S.kidx[b] if b < len(S.kidx) else S.N)  # the IDR the I's frame_num needs

            def run_encode(a, b, bps_, maxr_, name):
                k0, k1 = S.kidx[a], (S.kidx[b] if b < len(S.kidx) else S.N)
                xs = [xk - k0] if xk is not None and k0 <= xk < k1 else []  # the IDR the I's frame_num needs
                out = S.tmp(name)
                try:
                    _step(S, "encode %s" % name)
                    S.timed(video_cmd(S.v, S.repl, S.v_start(k0), (k1 - k0) / float(S.fps) + 1.0, bps_, maxr_, maxr_,
                                      sorted([S.kidx[i] - k0 for i in range(a, b)] + xs), out, frames=k1 - k0))
                    _step(S, "read %s" % name)
                    allv = vpackets(S, out, S.target[k0:k1])
                finally:  # a failed encode's part of a file too: the work dir's free space is what the rebuild runs on
                    _step(S, "delete %s" % name)
                    _rm_quiet(out)
                    _step(S, "end %s" % name)
                starts = [j for j, p in enumerate(allv) if p[1] and not (xs and p[0] == S.target[xk])]
                want = [S.target[S.kidx[i]] for i in range(a, b)]
                if [allv[j][0] for j in starts] != want:
                    raise ToolError("encoder keyframes at %s, cues at %s" % ([allv[j][0] for j in starts][:5], want[:5]))
                return {a + j: allv[starts[j]:starts[j + 1] if j + 1 < len(starts) else None] for j in range(b - a)}
            thin = str(S.v.get("enc")).endswith("_qsv") and not has_x  # Quick Sync lands under the rate it is asked for
            live, base = thin and getattr(S, "refill_deadline", None) is not None, bps
            if live:  # a viewer waits: start at the rate that filled the run before, so fewer intervals are encoded twice
                bps, maxr = bps * getattr(S, "carry", 1.0), maxr * getattr(S, "carry", 1.0)
            t_base = time.monotonic()
            for got in side_by_side(*[functools.partial(run_encode, x, y, bps, maxr, "video_%d_%d.mkv" % (c, x))
                                      for x, y in (halves([(a, b)]) if live else [(a, b)])]):
                vpk.update(got)
            rate.update({i: bps for i in range(a, b)})
            if thin:
                rooms = [room_bytes(ivs, i, S.aux_by[i], S.kidx, S.N, S.ps_est, S.pid, S.fb)[1] for i in range(a, b)]
                filled |= refill(
                    a, b, bps, maxr, rooms, vpk, rate,
                    lambda x, y, r_, m_: run_encode(x, y, r_, m_, "videof_%d_%d.mkv" % (c, x)),
                    lambda i, v2: bool(interval_blob(ivs[i]["t"], vtn, v2, S.aux_by[i], ivs[i]["end_pos"] - ivs[i]["pos"])[0]),
                    deadline=getattr(S, "refill_deadline", None), last=time.monotonic() - t_base)
                if live:  # the fullest interval sets it: one over its room is encoded alone again
                    ends = [rate[i] / float(base) * LIVE0_TARGET * r_ / max(sum(len(d_) for _t, _k, d_ in vpk[i]), 1)
                            for i, r_ in zip(range(a, b), rooms) if r_ >= ROOM_MIN]  # less gets floor_v's picture, as in chunk_rate
                    if ends:
                        S.carry = max(1.0, min(ends + [LIVE0_STEP]))
    parts, per = [], []
    _step(S, "pack")
    for i in range(i0, i1):
        iv = ivs[i]
        avail = iv["end_pos"] - iv["pos"]
        tries, br, floor = 0, (0 if S.copy_video else rate.get(i, ch["bps"])), 0
        while True:
            blob, blocks = interval_blob(iv["t"], vtn, vpk[i], S.aux_by[i], avail)
            if blob:
                break
            tries += 1
            used = len(cluster_bytes(iv["t"], blocks))
            vbytes = sum(len(d_) for _t, _k, d_ in vpk[i])
            k0, k1 = S.kidx[i], (S.kidx[i + 1] if i + 1 < len(S.kidx) else S.N)
            dur_i = (k1 - k0) / float(S.fps)
            if S.copy_video or floor >= len(FLOORS) + 2 or dur_i <= 0:
                raise Refuse("interval %d needs %d bytes, has %d (picture %d, other tracks %d; %s)" % (
                    i, used, avail, vbytes, sum(len(x[2]) for x in S.aux_by[i]),
                    "copy" if S.copy_video else "%d retries, the last %d floor_v's pictures" % (tries - 1, floor)))
            if floor >= len(FLOORS) and S.v.get("og") and i == len(S.ivs) - 1:
                # the I's frame_num follows every picture of the last group: none may be dropped
                raise Refuse("the interval before the open-GOP I has no room for its pictures")
            if floor >= len(FLOORS):
                # past the black still (census 1482: 347 bytes for 1 s of 1080p): its keyframe alone, held for the
                # interval, then no picture at all, the last one shown held to the next keyframe. Each interval
                # starts with its own IDR (forced-idr, no open GOP), so the next one decodes either way.
                vpk[i] = vpk[i][:1] if floor == len(FLOORS) else []
                floor += 1
                continue
            room_v = vbytes - (used - avail)
            vb = room_bytes(ivs, i, S.aux_by[i], S.kidx, S.N, S.ps_est, S.pid, S.fb)[1]
            if floor or room_v <= 0 or tries > MAX_RETRY or vb < ROOM_MIN:
                v, br = floor_v(S.v, floor), max(vb, ROOM_MIN // 4) * 8 / dur_i
                floor += 1
            else:
                # this interval alone again: the rate it was asked for, scaled by how far its picture
                # missed the room (the encoder misses short intervals by more than a fixed step covers),
                # and always at least 15% lower, so the retries converge
                v, br = S.v, br * min(0.85, 0.9 * room_v / vbytes)
            one = S.tmp("iv_%d.mkv" % i)
            xk = getattr(S, "xkey", None)
            _step(S, "again %d" % i)
            try:
                S.timed(video_cmd(v, S.repl, S.v_start(k0), dur_i + 1.0, br, br * 1.1, br * 0.5,
                                  [xk - k0] if xk is not None and k0 < xk < k1 else [], one, frames=k1 - k0))
                vpk[i] = vpackets(S, one, S.target[k0:k1])
            finally:
                _rm_quiet(one)
        parts.append(blob)
        used_b = len(cluster_bytes(iv["t"], blocks))
        used_b += 1 if avail - used_b == 1 else 0
        per.append({"pos": iv["pos"], "budget": avail, "used": used_b, "void": avail - used_b, "retries": tries,
                    "floor": floor, "rate": int(rate.get(i, ch.get("bps", 0))), "fill": int(i in filled)})
        if S.copy_video:
            S.placed_v += [(t_, hashlib.sha1(d_).digest()) for t_, _k, d_ in vpk[i]]
    blob = b"".join(parts)
    if len(blob) != ivs[i1 - 1]["end_pos"] - iv_pos(S, i0):
        raise ToolError("chunk %d is %d bytes, expected %d" % (c, len(blob), ivs[i1 - 1]["end_pos"] - iv_pos(S, i0)))
    if blk is not None:
        S.aux_done.add(c)
        if not getattr(S, "aux_keep", False) and S.aux_done.issuperset(range(*S.aux_blocks[blk][2:])):
            aux_drop(S, blk)  # every piece of the block is built
    return iv_pos(S, i0), blob, per


def enc_intervals(S, i0, i1):
    """({interval: our packets}, {interval: its rate}) of cue intervals [i0, i1) each encoded on its own,
    X265_JOBS at once. One libx265 encode of a 1080p picture runs at about realtime however many threads
    it gets (12-13): a chunk encoded whole kept a viewer waiting at it for as long as the chunk plays. Every interval starts with a keyframe either way (the cues' pictures); each gets the rate
    its own room allows, as the retries in build_chunk give it."""
    def one(i):
        k0, k1 = S.kidx[i], (S.kidx[i + 1] if i + 1 < len(S.kidx) else S.N)
        tight = video_room(S.ivs, i, S.aux_by[i], S.kidx, S.N, S.ps_est, S.pid, S.secs, S.fb)[1]
        v = S.v if tight else floor_v(S.v)  # under ROOM_MIN: no normal picture fits, so no encode is spent on one
        tight = tight or 8.0 * ROOM_MIN * float(S.fps) / max(k1 - k0, 1)
        br, out = 0.85 * tight, S.tmp("ivp_%d.mkv" % i)
        try:
            S.timed(video_cmd(v, S.repl, S.v_start(k0), (k1 - k0) / float(S.fps) + 1.0, br, 0.95 * tight,
                              0.95 * tight, [], out, frames=k1 - k0))
            pk = vpackets(S, out, S.target[k0:k1])
        finally:
            _rm_quiet(out)
        keys = [j for j, x in enumerate(pk) if x[1]]
        if keys != [0] or pk[0][0] != S.target[k0]:
            raise ToolError("interval %d: encoder keyframes at %s, the cue at %s" % (
                i, [pk[j][0] for j in keys][:5], S.target[k0]))
        return pk, br
    with ThreadPoolExecutor(1 if S.v.get("enc") in VP9_ENCS else min(X265_JOBS, i1 - i0), thread_name_prefix="x265-iv") as ex:  # one GPU encoder
        got = list(ex.map(one, range(i0, i1)))
    return ({i: g[0] for i, g in zip(range(i0, i1), got)}, {i: g[1] for i, g in zip(range(i0, i1), got)})


def halves(asks):
    """live asks (a, b, …) to run side by side: with fewer than LIVE_SIDE of them each is cut in LIVE_SIDE parts at cue intervals"""
    if len(asks) >= LIVE_SIDE:
        return asks
    out = []
    for a, b, *more in asks:
        cut = sorted({a + (b - a) * k // LIVE_SIDE for k in range(LIVE_SIDE + 1)})
        out += [(x, y, *more) for x, y in zip(cut, cut[1:])]
    return out


def refill(a, b, bps, maxr, rooms, vpk, rate, run, fits, passes=FILL_PASSES, deadline=None, last=0.0, now=None):
    """the fill rounds of cue intervals [a, b) (encoded at bps / maxr): Quick Sync lands far under its target at a high
    rate, so each round asks every interval under FILL_MIN of its room for a richer encode (FILL_TARGET over its fill, at
    most FILL_STEP times its last scale; run(x, y, bps, maxr) -> {i: packets}, fits(i, packets) says it fits). One that
    overflowed is next asked halfway between its scale and the lowest that overflowed; one whose richer encode fit but
    did not grow is done. Consecutive asks within 20% share one encode at the lowest. Returns the intervals that took one.
    With a deadline (live: a viewer is waiting) round 0 runs on LIVE0_* whatever the time, and a later group runs only if
    the last encode's wall per interval (`last`: the run's first encode, over [a, b)) times the group's intervals still ends before it"""
    got, done, scale, hi = set(), set(), {}, {}
    now = now or time.monotonic
    per_iv, stop = last / max(b - a, 1), False  # wall seconds of an encode per interval

    def used(i):
        return sum(len(d_) for _t, _k, d_ in vpk[i])
    for p_ in range(passes + 1):
        fl = [used(i) / float(max(rooms[i - a], 1)) for i in range(a, b)]
        want = []
        for i in range(a, b):
            s0, f = scale.get(i, 1.0), fl[i - a]
            w = None
            lo, tg, st_ = (LIVE0_MIN, LIVE0_TARGET, LIVE0_STEP) if deadline is not None and p_ == 0 else (FILL_MIN, FILL_TARGET, FILL_STEP)
            if p_ < passes and i not in done and rooms[i - a] > 0 and f < lo:
                w = s0 * min(st_, tg / max(f, 1e-9))
                if i in hi:
                    w = min(w, (s0 + hi[i]) / 2.0)
                if w < 1.02 * s0:
                    w = None
            want.append(w)
        groups = []
        for k, w in enumerate(want):
            if w is None:
                continue
            s_ = scale.get(a + k, 1.0)  # the shared (lowest) ask must stay above every member's own scale
            if groups and groups[-1][1] == k and max(w, groups[-1][3]) <= 1.2 * min(w, groups[-1][3]) \
                    and min(w, groups[-1][2]) >= 1.02 * max(s_, groups[-1][4]):
                groups[-1][1], groups[-1][2], groups[-1][3], groups[-1][4] = k + 1, min(w, groups[-1][2]), w, max(s_, groups[-1][4])
            else:
                groups.append([k, k + 1, w, w, s_])
        log.debug("fills [%d,%d) round %d: %s | asks %s", a, b, p_, " ".join("%.2f" % x for x in fl),
                  " ".join("[%d,%d)@%.2f" % (a + g[0], a + g[1], g[2]) for g in groups) or "none")
        if not groups:
            break
        asks, ahead = [(g[0], g[1], g[2]) for g in groups], []
        if deadline is not None and p_ == 0:  # a viewer waits, and this round runs whatever the time
            asks, t_g = halves(asks), now()
            ahead = side_by_side(*[functools.partial(run, a + x, a + y, bps * f, maxr * f) for x, y, f in asks], most=LIVE_SIDE)
            per_iv = (now() - t_g) * min(len(asks), LIVE_SIDE) / sum(y - x for x, y, _f in asks)  # as one encode alone: a later round's are
        for ga, gb, f in asks:
            if deadline is not None and p_ > 0 and now() + per_iv * (gb - ga) > deadline:
                log.info("fills [%d,%d) stop at round %d: %.1f s left, an interval took %.2f s", a, b, p_, deadline - now(), per_iv)
                stop = True
                break
            if ahead:
                got_g = ahead.pop(0)
            else:
                t_g = now()
                got_g = run(a + ga, a + gb, bps * f, maxr * f)
                per_iv = (now() - t_g) / max(gb - ga, 1)
            for i, v2 in got_g.items():
                if not fits(i, v2):
                    hi[i] = min(hi.get(i, f), f)
                elif f > scale.get(i, 1.0) and sum(len(d_) for _t, _k, d_ in v2) > used(i):
                    vpk[i], rate[i], scale[i] = v2, int(bps * f), f
                    got.add(i)
                elif f > scale.get(i, 1.0):
                    done.add(i)
        if stop:
            break
    return got


def iv_pos(S, i):
    return S.ivs[i]["pos"]


def chunk_span(S, c):
    """[lo, hi) file bytes of chunk c"""
    ch = S.chunks[c]
    return S.ivs[ch["i0"]]["pos"], S.ivs[ch["i1"] - 1]["end_pos"]


def chunk_play_s(S, c):
    """seconds of picture chunk c plays (0.0 for a plan without frame counts: mp4 / avi stand-ins never refill)"""
    try:
        ch = S.chunks[c]
        return (ch["k1"] - ch["k0"]) / float(S.fps)
    except (KeyError, AttributeError, IndexError, TypeError, ZeroDivisionError):
        return 0.0


def drop_voids(S, head=True):
    """the byte patches that make Voids of the original's HE-AAC blocks the encoded audio replaces: after B, and with `head` before A"""
    out = []
    for n, (ticks, p0, e0) in getattr(S, "head_drop", {}).items() if head else ():
        out += lead_voids(S.orig._read(p0, e0 - p0), p0, n, sorted(ticks))
    for n, (ticks, end) in getattr(S, "aud_drop", {}).items():
        out += lead_voids(S.orig._read(S.nxt[0], end - S.nxt[0]), S.nxt[0], n, sorted(ticks))
    return out


def same_encode(S) -> bool:
    """the stretch's pictures are the original's own (a copy of the same encode): the picture at B goes on from them as it is"""
    return S.copy_video and not getattr(S, "vkeys", None)


def b_patches(S):
    """the byte patches at the original's picture at B: made a broken link if leading pictures after it referred into the
    gap. They depend on the plan alone, so they can go in before the first chunk is built"""
    patches, same = [], same_encode(S)
    if not same and S.bpatch:
        buf = S.orig._read(S.nxt[0], S.nxt[1] - S.nxt[0])
        k = buf.find(S.after_v[0][1])
        if k < 0:
            raise ToolError("the picture at B was not found in its cluster")
        patches = [(S.nxt[0] + k + o_, nb) for o_, nb in S.bpatch]
    if not same and getattr(S, "drop_lead", None):
        patches += lead_voids(S.orig._read(S.nxt[0], S.nxt[1] - S.nxt[0]), S.nxt[0], S.vtn, S.drop_lead)
    for d0, bp in getattr(S, "xpatch", ()):  # a further video track's CRA at B, marked BLA as the first track's is
        buf = S.orig._read(S.nxt[0], S.nxt[1] - S.nxt[0])
        k = buf.find(d0)
        if k < 0:
            raise ToolError("the picture at B was not found in its cluster")
        patches += [(S.nxt[0] + k + o_, nb) for o_, nb in bp]
    return patches


def end_patches(S, index):
    """(byte patches outside [A, B), cue report) once every chunk is built: those at B (b_patches) and the cues
    inside the gap pointed at the rebuilt blocks. index: block_index of the whole rebuilt range"""
    patches = b_patches(S) + drop_voids(S)
    patches += getattr(S, "tvoids", [])
    cpatch, cue_rep = cue_patches(S.orig.cue_refs, S.orig.seg, S.A, S.B, index, S.vtn, getattr(S, "vkeys", None))
    return patches, cpatch, cue_rep


def _rm_quiet(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def prove(a, rep):
    t_wall = time.time()
    os.makedirs(a.out, exist_ok=True)
    work = os.path.join(a.out, "work")
    os.makedirs(work, exist_ok=True)
    S = plan(a, rep, work)
    S.placed_v = []
    S.aux_keep = True  # the report below counts the other tracks' packets of the whole gap
    enc_start = time.time()
    orig, src, ivs, vtn, strat, A, B = S.orig, S.src, S.ivs, S.vtn, S.strat, S.A, S.B
    vt, nal_len, enc, gap_s, otr, truth, cA, cB, secs = S.vt, S.nal_len, S.enc, S.gap_s, S.otr, S.truth, S.cA, S.cB, S.secs
    parts, per, index = [], [], []
    for c in range(len(S.chunks)):
        pos, blob, p_ = build_chunk(S, c)
        parts.append(blob)
        per += p_
        index += block_index(blob, pos)
    gap = b"".join(parts)
    if len(gap) != B - A:
        raise ToolError("rebuilt range is %d bytes, expected %d" % (len(gap), B - A))
    patches, cpatch, cue_rep = end_patches(S, index)
    enc_total = time.time() - enc_start

    # ---- output file
    out_mkv = os.path.join(a.out, "stitched.mkv")
    with open(src, "rb") as fin, open(out_mkv, "wb") as dst:
        while True:
            b = fin.read(8 << 20)
            if not b:
                break
            dst.write(b)
    fd = os.open(out_mkv, os.O_WRONLY)
    try:
        os.pwrite(fd, gap, A)
    finally:
        os.close(fd)
    patches += cpatch
    write_patches(out_mkv, patches)
    if cpatch and orig.cues_crc:
        crc = crc_patch(out_mkv, orig.cues_crc)
        write_patches(out_mkv, crc)
        patches += crc
    outside_ok = same_outside(a.orig, out_mkv, A, B, skip=[p_ for p_, _ in patches])
    exact = {}
    placed = {}
    for blist in S.aux_by:
        for x in blist:
            placed.setdefault(x[0], []).append((x[1], hashlib.sha1(x[2]).digest()))
    if S.copy_video:
        placed[vtn] = S.placed_v
    for n, s in strat.items():
        if s["strategy"] == "copy" and S.truth:
            o_, r_ = Counter(S.ogap.get(n, [])), Counter(placed.get(n, []))
            exact[str(n)] = {"missing": sum((o_ - r_).values()), "extra": sum((r_ - o_).values())}

    # ---- original NAL type at B
    t_b = None
    for _p, _e, _ts, blocks in orig.clusters(B, B + 1):
        for tr, _t, _k, data, _d in blocks:
            if tr == vtn:
                t_b = None if vt["codec"] in ("V_AV1", "V_VP9") else first_picture_nal(vt["codec"], data, nal_len)
                break
    for n, s in strat.items():
        s.setdefault("loses", [])
    rep.update({
        "strategy": list(strat.values()), "encoder": "copy" if strat[vtn]["strategy"] == "copy" else enc,
        "rate": S.rate_info, "intervals": per, "encode_wall_s": round(S.clock["enc_wall"], 2),
        "x_realtime": round(gap_s / S.clock["enc_wall"], 2) if S.clock["enc_wall"] else None, "total_s": round(time.time() - t_wall, 1),
        "encode_phase_s": round(enc_total, 1), "orig_nal_type_at_B": t_b, "orig_nal_class_at_B": nal_class(vt["codec"], t_b),
        "bla_patched_bytes": 0 if same_encode(S) else len(S.bpatch), "copy_exact": exact,
        "lead_voided": 0 if same_encode(S) else len(S.drop_lead),
        "cues": dict(cue_rep, patched_bytes=len(cpatch)),
        "params": {"sps_pps_identical": S.ps_identical, "sps_id": S.sps_id, "keyframe_orig_sets_bytes": len(S.keep_ps),
                   "ps_ids": S.pid, "sps_shared": getattr(S, "sps_shared", None)},
        "gap_stats": {str(k): {"bytes": s[0], "packets": s[1]} for k, s in S.stats.items()},
        "sub_events_in_gap": {str(t["number"]): len(S.ogap.get(t["number"], [])) for t in otr if t["type"] == 17}
        if truth else None,
        "sub_events_rebuilt": {str(t["number"]): sum(1 for b in S.aux_by for x in b if x[0] == t["number"])
                               for t in otr if t["type"] == 17},
    })
    rep["checks"] = run_checks(a, orig, out_mkv, ivs, cA, cB, gap_s, A, B, outside_ok, secs)
    rep["result"] = "ok"
    return rep


def same_outside(p1, p2, A, B, skip=()):
    """the files are byte-identical outside [A, B), apart from the offsets in skip"""
    if os.path.getsize(p1) != os.path.getsize(p2):
        return False
    size = os.path.getsize(p1)
    with open(p1, "rb") as f1, open(p2, "rb") as f2:
        for lo, hi in ((0, A), (B, size)):
            pos = lo
            while pos < hi:
                n = min(8 << 20, hi - pos)
                f1.seek(pos)
                f2.seek(pos)
                b1, b2 = bytearray(f1.read(n)), bytearray(f2.read(n))
                for x in skip:
                    if pos <= x < pos + n:
                        b1[x - pos] = b2[x - pos] = 0
                if b1 != b2:
                    return False
                pos += n
    return True


def ffmpeg_errors(path, ss, dur):
    # on the GPU like the other checks: a software 4K decode of 80 s, twice per lab row, was most of a lab's CPU time.
    # ffmpeg still parses every header in software and reports what it rejects; damage inside slice data that the GPU
    # conceals is the SSIM, frame-time and Plex-decode checks' job
    r = run(["ffmpeg", "-nostdin", "-v", "error"] + hw_dec() + ["-ss", "%.3f" % ss, "-t", "%.3f" % dur, "-i", path,
             "-map", "0:v", "-map", "0:a", "-f", "null", "-"], check=False, timeout=ENC_TIMEOUT_S[0] + ENC_TIMEOUT_S[1] * dur)
    lines = err_lines(r.stderr)
    return {"count": len(lines), "first": lines[:20]}


def junction_frames(orig_p, st_p, t, span=1.5):
    """frame times around t must be the same in both files (no missing or doubled picture); grey difference per side"""
    o = grey_frames(orig_p, t - span, 2 * span)
    s = grey_frames(st_p, t - span, 2 * span)
    ot, st = [round(x, 3) for x, _ in o], [round(x, 3) for x, _ in s]
    out = {"frames": len(o), "same_times": bool(o) and ot == st}
    if out["same_times"]:
        d = [(x, sum(abs(p - q) for p, q in zip(ob, sb)) / len(ob)) for (x, ob), (_, sb) in zip(o, s)]
        out["max_diff_before"] = round(max([v for x, v in d if x < t] or [0]), 2)
        out["max_diff_after"] = round(max([v for x, v in d if x >= t] or [0]), 2)
    else:
        out["missing"] = sorted(set(ot) - set(st))[:5]
        out["extra"] = sorted(set(st) - set(ot))[:5]
    return out


def ssim_at(p1, p2, t):
    r = run(["ffmpeg", "-nostdin", "-v", "info", "-nostats"] + hw_dec() + ["-ss", "%.3f" % t, "-i", p1] + hw_dec() + ["-ss", "%.3f" % t, "-i", p2,
             "-an", "-sn", "-frames:v", "1", "-lavfi", "[0:v:0][1:v:0]ssim", "-f", "null", "-"], check=False)
    m = re.search(r"SSIM .*All:([0-9.]+)", r.stderr.decode("utf-8", "replace"))
    return float(m.group(1)) if m else None


def run_checks(a, orig, stitched, ivs, cA, cB, gap_s, A, B, outside_ok, secs):
    """with --lost the original cannot be read inside the gap, so the checks that compare against it there
    are left out (None); --synth-lost still has the true original and runs them all"""
    ref = None if a.lost else a.orig
    ss0 = max(0.0, cA - 30)
    ck = {"bytes_identical_outside_gap": outside_ok}
    ck["ffmpeg_errors"] = {"stitched": ffmpeg_errors(stitched, ss0, cB + 30 - ss0),
                           "original": ffmpeg_errors(ref, ss0, cB + 30 - ss0) if ref else None}
    mid = (cA + cB) / 2
    ts = {"A-1": cA - 1, "A+1": cA + 1, "mid": mid, "B-1": cB - 1, "B+1": cB + 1}
    ck["ssim"] = {k: ssim_at(stitched, a.orig, max(0.0, t)) if ref or k in ("A-1", "B+1") else None
                  for k, t in ts.items()}
    ck["ssim_outside_ok"] = all((ck["ssim"][k] or 0) >= 0.999 for k in ("A-1", "B+1"))
    ck["audio_sync"] = None
    if ref:
        wl = min(30.0, gap_s * 0.8)
        off, conf = align(ref, stitched, mid - wl / 2, wl, search=2.0)
        # a silent gap aligns nowhere (confidence -1) and must not read as in sync (lab 2891)
        ck["audio_sync"] = {"offset_ms": round(off * 1000, 2), "confidence": round(conf, 3), "ok": abs(off) <= 0.020 and conf >= MIN_CONF}
    n = len(ivs)
    seeks = []
    for iv in [ivs[0], ivs[n // 2], ivs[-1]]:
        t = secs(iv["t"])
        d = ffprobe_json(stitched, "-select_streams", "v:0", "-read_intervals", "%.3f%%+2" % t,
                         "-show_entries", "frame=pts_time,key_frame")
        fr = d.get("frames", [])
        first = float(fr[0]["pts_time"]) if fr and "pts_time" in fr[0] else None
        seeks.append({"cue_s": round(t, 3), "frames": len(fr), "first_pts": first,
                      "delta_ms": None if first is None else round((first - t) * 1000, 1),
                      "ok": bool(fr) and first is not None and abs(first - t) < 0.1})
    ck["seek"] = seeks
    ck["junction_frames"] = {"A": junction_frames(ref, stitched, cA), "B": junction_frames(ref, stitched, cB)} if ref else None
    sm = MkvLayout(stitched)
    layout = [p for p, *_ in sm.clusters(A, B)]
    ck["cluster_starts_match_cues"] = layout == [iv["pos"] for iv in ivs]
    ck["cues_in_gap"] = cue_check(sm, A, B)
    return ck


def cue_check(m, A, B):
    """every cue that points into [A, B) lands on a cluster, and its relative position on a block of its track"""
    idx = block_index(m._read(A, B - A), A)
    data = {cp: dp for cp, dp, *_ in idx}
    at = {ep: (tr, t) for _cp, _dp, ep, tr, t in idx}
    out = {"in_gap": 0, "not_a_cluster": 0, "other_track": 0, "other_time": 0}
    for r in m.cue_refs:
        p = m.seg + r["pos"]
        if not A <= p < B:
            continue
        out["in_gap"] += 1
        if p not in data:
            out["not_a_cluster"] += 1
        elif r["rel"] is not None:
            tr, t = at.get(data[p] + r["rel"], (None, None))
            out["other_track"] += tr != r["track"]
            out["other_time"] += tr == r["track"] and t != r["t"]
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="offload.stitch", description=__doc__.split("\n")[0])
    ap.add_argument("--orig", required=True)
    ap.add_argument("--repl")
    ap.add_argument("--t0", type=float, required=True)
    ap.add_argument("--len", type=float, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--synth-shift", type=float, default=None)
    ap.add_argument("--synth-copy", action="store_true", help="synthetic replacement is a -c copy remux")
    ap.add_argument("--lost", action="store_true", help="the original's bytes inside the gap cannot be read")
    ap.add_argument("--synth-lost", action="store_true",
                    help="proof of --lost: build from a copy with the gap zeroed, check against the real original")
    ap.add_argument("--video-encoder", default="auto", choices=["auto", "libx264", "libx265", "hevc_qsv", "h264_qsv", "mpeg2_qsv", *AV1_ENCS, *VP9_ENCS])
    a = ap.parse_args(argv)
    if a.synth_copy and a.synth_shift is None:
        ap.error("--synth-copy needs --synth-shift")
    if a.lost and (a.synth_shift is not None or a.synth_lost):
        ap.error("--lost has no original to build a test replacement from; prove it with --synth-lost")
    os.makedirs(a.out, exist_ok=True)
    rep = {"result": "error"}
    code = 0
    try:
        prove(a, rep)
    except Unsupported as e:
        rep["result"], code = "unsupported: %s" % e, 3
    except Refuse as e:
        rep["result"], code = "refused: %s" % e, 4
    except (ToolError, ValueError) as e:
        rep["result"], rep["detail"], code = "error", str(e)[:500], 1
    with open(os.path.join(a.out, "report.json"), "w") as f:
        json.dump(rep, f, indent=1, default=str)
    print(json.dumps({"result": rep["result"]}))
    return code


if __name__ == "__main__":
    sys.exit(main())
