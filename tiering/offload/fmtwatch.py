"""Watch for library formats the offload cannot handle, so the owner can ask for support to be built.

A format key is container + video codec (profile, bit depth) + audio codecs + subtitle codecs, read from the
headers only (never a video decode). The first run seeds the set of keys already in the library silently;
afterwards a key not seen before that the rebuild gate refuses for a FORMAT reason raises one alert."""
from __future__ import annotations

import logging
import os
import re
import time

log = logging.getLogger(__name__)

BATCH = 100  # files looked at per pass: header reads over the share, not a scan of the whole library in one go
SEEN, IDS, SEEDED = "fmt_seen", "fmt_ids", "fmt_seeded"
# the gate refuses these for a state of the file or the box, not its format
TRANSIENT = ("unreadable", "no GPU decode")
_VIDEO = {"V_MPEG4/ISO/AVC": "h264", "V_MPEGH/ISO/HEVC": "hevc", "V_AV1": "av1", "V_MPEG2": "mpeg2", "V_VP9": "vp9"}
_ASF = bytes.fromhex("3026b2758e66cf11")
# a file whose check failed is looked at again on the next pass, then after these waits (the last one from then
# on): read every pass it cost a header read and a log line a minute for good, and BATCH of them at the head
# of the list kept every file behind them from being looked at
RETRY_S = (0.0, 600.0, 3600.0)
_later: dict = {}  # row id -> (failed checks, _clock() of the next one), for this process
_clock = time.monotonic


def _tok(s) -> str:
    return re.sub(r"[^a-z0-9_.-]+", "-", str(s).lower()).strip("-") or "unknown"


def _video(t) -> str:
    """codec, then profile and bit depth for H.264 and HEVC, then dv<profile>"""
    from . import stitch as sx
    c = t["codec"]
    tok = _tok(_VIDEO.get(c, c.removeprefix("V_")))
    try:
        nals = sx.parse_cp(c, t["private"])["nals"]
        if c == "V_MPEG4/ISO/AVC":
            i = sx.h264_sps_info(next(n for n in nals if n and n[0] & 0x1F == 7))
            tok += "-%d-%d" % (i["profile"], i.get("bit_depth", 8))
        elif c == "V_MPEGH/ISO/HEVC":
            f = sx.hevc_sps_fields(next(n for n in nals if n and (n[0] >> 1) & 0x3F == 33))
            tok += "-%d-%d" % (f["profile_idc"], f["bit_depth_luma"])
    except Exception:  # noqa: BLE001  # a codec private we cannot read leaves the codec alone as the key
        pass
    if c == "V_MS/VFW/FOURCC":  # the fourcc says which codec (Xvid, VC-1, ...)
        tok += "-" + _tok((t.get("private") or b"")[16:20].decode("latin1"))
    if t.get("dv"):
        tok += "-dv%d" % t["dv"][0]
    return tok


def format_key(path) -> str:
    """The format key of the file, or raises OSError when it cannot be read."""
    from . import avistitch, mp4stitch
    from . import stitch as sx
    if mp4stitch.is_mp4(path):
        box, lay = "mp4", mp4stitch.Mp4Layout
    elif avistitch.is_avi(path):
        box, lay = "avi", avistitch.AviLayout
    else:
        box, lay = "mkv", sx.MkvLayout
    try:
        m = lay(path)
    except OSError:
        raise
    except Exception:  # noqa: BLE001  # ASF, MPEG-TS and the like: the container is the format we can tell
        with open(path, "rb") as f:
            head = f.read(4096)
        box = ("asf" if head[:8] == _ASF else "mpeg-ts" if head[:1] == b"\x47" and head[188:189] == b"\x47"
               else "mpeg-ps" if head[:4] == b"\x00\x00\x01\xba" else _tok(os.path.splitext(path)[1]))
        return "%s|unparsed" % box
    try:
        tr = list(m.tracks.values())
        vt = next((t for t in tr if t["type"] == 1), None)
        names = lambda ty: ",".join(sorted({_tok(t["codec"]) for t in tr if t["type"] == ty})) or "none"  # noqa: E731
        return "|".join((box, _video(vt) if vt else "none", names(2), names(17)))
    finally:
        getattr(getattr(m, "f", None), "close", lambda: None)()


def refused(path, blockers, key=None):
    """(key, why): why is the gate's format reason, or None when the file is handled. A transient refusal raises
    OSError so the file is looked at again next pass instead of marking its key seen without an answer."""
    key = key or format_key(path)
    why = blockers(path)
    if why and why.startswith(TRANSIENT):
        raise OSError(why)
    return key, why or None


def run(db, state, rows, path_of, blockers, alert, apply=True):
    """One pass over the rows not looked at yet. path_of(row) is its disk path or None."""
    ids0 = state.kv_get(db, IDS, []) or []
    ids = set(ids0)
    todo = [r for r in rows if str(r["id"]) not in ids and r.get("lib_path")]
    seeded = bool(state.kv_get(db, SEEDED, False))
    if not todo and seeded:
        return
    seen0 = state.kv_get(db, SEEN, []) or []
    seen = set(seen0)
    new, reads, more, now = [], 0, False, _clock()

    def failed(r):
        n = _later.get(str(r["id"]), (0, 0.0))[0]
        _later[str(r["id"])] = (n + 1, now + RETRY_S[min(n, len(RETRY_S) - 1)])

    for r in todo:
        if _later.get(str(r["id"]), (0, 0.0))[1] > now:
            continue  # its check failed: not yet again
        p = path_of(r)
        if not p:
            continue
        if reads == BATCH:
            more = True
            break
        reads += 1
        try:
            key = format_key(p)
            # the gate reads deep into a file (an MP4's NAL scan): asked only for a key not seen yet, after the silent seeding
            why = refused(p, blockers, key)[1] if seeded and key not in seen else None
        except OSError:
            failed(r)
            continue  # retried next pass, then ever later (RETRY_S)
        except Exception as e:  # noqa: BLE001  # one odd file must not stop the pass
            log.warning("format check of %s failed: %s", r["id"], type(e).__name__)
            failed(r)
            continue
        _later.pop(str(r["id"]), None)
        ids.add(str(r["id"]))
        if key not in seen:
            seen.add(key)
            if why and seeded:
                new.append((key, why))
    if not apply:
        return
    # before its key is stored as seen: an alert that fails (or a restart here) is raised again by the next pass
    for key, why in new:
        alert("new_format", key, reason=why)
    # written only when changed: rows with no file on disk keep the list of rows to do from ever being empty
    if sorted(seen) != seen0:
        state.kv_set(db, SEEN, sorted(seen))
    if (out := sorted(ids & {str(r["id"]) for r in rows})) != ids0:
        state.kv_set(db, IDS, out)
    if not seeded and not more:
        state.kv_set(db, SEEDED, True)  # every file with a path was looked at: the first run is over
