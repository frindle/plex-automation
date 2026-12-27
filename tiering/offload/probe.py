"""What the first bytes of a media file say about it: play time, audio languages, picture height.

The live substitute (`substitute.py`) uses this to prove that a replacement release is the same
cut with the same sound as the file it replaces, before anything is switched. `probe_bytes` hands
the bytes to ffmpeg on stdin (`-i pipe:0`) and reads what it prints about the input; nothing is
decoded and no file is opened, so tierfs is not involved. A Matroska file carries all of this in
its first megabytes. A container that keeps its index at the end (some MP4s) cannot be read this
way: the result then has no play time, and the caller treats that as "cannot be proved".

`parse` is the text reader on its own: {"duration_s": float | None, "audio": [language, ...],
"audio_tracks": [{"lang", "codec", "channels", "lossless", "commentary", "objects"}, ...], "subs": [language, ...],
"subs_forced": [language, ...] (the subtitle tracks flagged forced: ffmpeg's "(forced)" flag or a title with
"forced"; ours translate the foreign-language parts), "width": int | None, "height": int | None, "res": int | None, "bit_depth": int | None (8, 10, 12 from the first picture stream's pixel format), "cc": bool | None (A53 closed captions in the picture stream), "interlaced": bool | None (field order in the pixel format), "vstreams": int | None (picture streams that are not cover art)}. `res` is the resolution class
(2160, 1080, 720, 480, 360) from the width and the height together, so a cropped scope picture
(1920x800, 3840x1600) is of the class of its width. Languages are ISO 639-2 codes as ffmpeg prints them, mapped to one spelling
(`ger` and `deu` are the same); an untagged track is None.
"""
from __future__ import annotations

import os
import re
import subprocess

TIMEOUT_S = 60
_DUR = re.compile(r"Duration:\s*(\d+):(\d\d):(\d\d(?:\.\d+)?)")
_STREAM = re.compile(r"Stream #\d+:\d+(?:\[[^\]]*\])?(?:\(([A-Za-z-]+)\))?: (Audio|Video|Subtitle): (.*)")
_TITLE = re.compile(r"\s+title\s*:\s*(.*)", re.I)
_DIM = re.compile(r"(?<![0-9])(\d{3,5})x(\d{3,5})(?![0-9])")
# ISO 639-2 has two codes for some languages; one spelling here
_SAME = {"ger": "deu", "fre": "fra", "dut": "nld", "chi": "zho", "cze": "ces", "gre": "ell",
         "rum": "ron", "slo": "slk", "per": "fas", "ice": "isl", "mac": "mkd", "may": "msa",
         "bur": "mya", "tib": "bod", "wel": "cym", "baq": "eus", "arm": "hye", "geo": "kat",
         "alb": "sqi"}


def language(tag) -> str | None:
    t = (tag or "").strip().lower()
    if t in ("", "und", "unk", "zxx", "mul", "mis"):
        return None
    return _SAME.get(t, t)


def res_class(width, height) -> int | None:
    """The resolution class of a picture: the larger of what its width and its height say, so a
    letterboxed 1920x800 is 1080 and 3840x1600 is 2160. None when neither is known."""
    cw = None
    if width:
        cw = 2160 if width >= 3200 else 1080 if width >= 1800 else 720 if width >= 1200 \
            else 480 if width >= 640 else 360
    ch = None
    if height:
        ch = 2160 if height >= 1800 else 1080 if height >= 1000 else 720 if height >= 700 \
            else 480 if height >= 460 else 360
    got = [c for c in (cw, ch) if c]
    return max(got) if got else None


_LAYOUT = re.compile(r"\d+ Hz, ([^,]+)")
_CODEC = re.compile(r"([A-Za-z0-9_]+)(?:\s*\(([^)]*)\))?")
_LOSSLESS = ("truehd", "mlp", "flac", "alac", "wavpack", "tta")


def channel_count(layout) -> int | None:
    """Channels of an ffmpeg layout word: mono, stereo, quad, 5.1(side), 7.1, "6 channels"."""
    t = (layout or "").strip().lower()
    if t == "mono":
        return 1
    if t in ("stereo", "downmix"):
        return 2
    if t == "quad":
        return 4
    m = re.match(r"(\d+) channels", t)
    if m:
        return int(m.group(1))
    m = re.match(r"(\d+)\.(\d+)", t)
    return int(m.group(1)) + int(m.group(2)) if m else None


def _audio_track(lang, rest) -> dict:
    c = _CODEC.match(rest.strip())
    codec = (c.group(1) if c else "").lower()
    lay = _LAYOUT.search(rest)
    low = rest.lower()
    # "dts (dca) (DTS-HD MA)": the profile is not always the first word in brackets
    lossless = codec in _LOSSLESS or codec.startswith("pcm_") or "dts-hd ma" in low
    return {"lang": language(lang), "codec": codec or None,
            "channels": channel_count(lay.group(1)) if lay else None, "lossless": lossless,
            "commentary": "(comment)" in low, "objects": "atmos" in low or "dts:x" in low}


def hdr_layers(video: str) -> list:
    """The HDR layers ffmpeg names on a picture stream's line: "pq" (HDR10, smpte2084 transfer),
    "hlg" (arib-std-b67) and "dv" (a Dolby Vision codec tag, dvh1/dvhe/dav1). The stream's
    "DOVI configuration record" side data line also gives "dv" (`parse`). [] is SDR."""
    low = video.lower()
    out = []
    if "smpte2084" in low:
        out.append("pq")
    if "arib-std-b67" in low:
        out.append("hlg")
    if re.search(r"\b(?:dvh1|dvhe|dav1|dva1)\b", low):
        out.append("dv")
    return out


def parse(text: str) -> dict:
    out = {"duration_s": None, "audio": [], "audio_tracks": [], "subs": [], "subs_forced": [], "width": None,
           "height": None, "res": None, "hdr": None, "vcodec": None, "bit_depth": None,
           "cc": None, "interlaced": None, "vstreams": None}
    in_video = False  # reading the side data lines of the first picture stream
    m = _DUR.search(text)
    if m:
        out["duration_s"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    cur = aud = None  # the subtitle / sound stream whose metadata lines (title) are being read
    for line in text.splitlines():
        s = _STREAM.search(line)
        if not s:
            if re.match(r"\s*(Stream|Chapter) #", line):  # another kind of stream, or the chapters
                cur = aud = None
                in_video = False
                continue
            if in_video and "dovi configuration record" in line.lower() and "dv" not in out["hdr"]:
                out["hdr"].append("dv")
            t = _TITLE.match(line)
            if t and aud is not None and "comment" in t.group(1).lower():
                aud["commentary"] = True  # a commentary named only by its title
            if t and cur is not None and "forced" in t.group(1).lower() and not cur["forced"]:
                cur["forced"] = True
                out["subs_forced"].append(cur["lang"])
            continue
        lang, kind, rest = s.groups()
        cur = aud = None
        in_video = False
        if kind == "Audio":
            aud = _audio_track(lang, rest)
            out["audio"].append(language(lang))
            out["audio_tracks"].append(aud)
        elif kind == "Subtitle":
            cur = {"lang": language(lang), "forced": "(forced)" in rest.lower()}
            out["subs"].append(cur["lang"])
            if cur["forced"]:
                out["subs_forced"].append(cur["lang"])
        elif kind == "Video" and "attached pic" not in rest:
            out["vstreams"] = (out["vstreams"] or 0) + 1
        if kind == "Video" and out["height"] is None and "attached pic" not in rest:
            d = _DIM.search(rest)
            if d:
                out["width"], out["height"] = int(d.group(1)), int(d.group(2))
                out["res"] = res_class(out["width"], out["height"])
                out["hdr"] = hdr_layers(rest)
                out["vcodec"] = rest.split(None, 1)[0].strip(",").lower()
                pf = re.search(r"\byuvj?\d{3}p(\d\d)?", rest)
                out["cc"] = "closed captions" in line.lower()
                out["interlaced"] = bool(re.search(r"\b(top|bottom)( coded)? first\b", rest))
                out["bit_depth"] = (int(pf.group(1)) if pf.group(1) else 8) if pf else None
                in_video = True
    return out


def probe_bytes(data: bytes, binary: str | None = None, timeout: float = TIMEOUT_S) -> dict:
    """`parse` of what ffmpeg says about a file that starts with `data`. Raises OSError or
    subprocess.TimeoutExpired when ffmpeg cannot be run; an input it cannot read gives a result
    with nothing in it."""
    binary = binary or os.environ.get("SWITCH_FFMPEG_BIN", "watch-align")
    r = subprocess.run([binary, "-hide_banner", "-i", "pipe:0"], input=data,
                       capture_output=True, timeout=timeout)
    return parse(r.stderr.decode("utf-8", "replace"))
