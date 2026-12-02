"""What the first bytes of a media file say about it: play time, audio languages, picture height.

The live substitute (`substitute.py`) uses this to prove that a replacement release is the same
cut with the same sound as the file it replaces, before anything is switched. `probe_bytes` hands
the bytes to ffmpeg on stdin (`-i pipe:0`) and reads what it prints about the input; nothing is
decoded and no file is opened, so tierfs is not involved. A Matroska file carries all of this in
its first megabytes. A container that keeps its index at the end (some MP4s) cannot be read this
way: the result then has no play time, and the caller treats that as "cannot be proved".

`parse` is the text reader on its own: {"duration_s": float | None, "audio": [language, ...], "subs": [language, ...],
"height": int | None}. Languages are ISO 639-2 codes as ffmpeg prints them, mapped to one spelling
(`ger` and `deu` are the same); an untagged track is None.
"""
from __future__ import annotations

import os
import re
import subprocess

TIMEOUT_S = 60
_DUR = re.compile(r"Duration:\s*(\d+):(\d\d):(\d\d(?:\.\d+)?)")
_STREAM = re.compile(r"Stream #\d+:\d+(?:\[[^\]]*\])?(?:\(([A-Za-z-]+)\))?: (Audio|Video|Subtitle): (.*)")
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


def parse(text: str) -> dict:
    out = {"duration_s": None, "audio": [], "subs": [], "height": None}
    m = _DUR.search(text)
    if m:
        out["duration_s"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    for lang, kind, rest in _STREAM.findall(text):
        if kind == "Audio":
            out["audio"].append(language(lang))
        elif kind == "Subtitle":
            out["subs"].append(language(lang))
        elif out["height"] is None and "attached pic" not in rest:
            d = _DIM.search(rest)
            if d:
                out["height"] = int(d.group(2))
    return out


def probe_bytes(data: bytes, binary: str | None = None, timeout: float = TIMEOUT_S) -> dict:
    """`parse` of what ffmpeg says about a file that starts with `data`. Raises OSError or
    subprocess.TimeoutExpired when ffmpeg cannot be run; an input it cannot read gives a result
    with nothing in it."""
    binary = binary or os.environ.get("SWITCH_FFMPEG_BIN", "watch-align")
    r = subprocess.run([binary, "-hide_banner", "-i", "pipe:0"], input=data,
                       capture_output=True, timeout=timeout)
    return parse(r.stderr.decode("utf-8", "replace"))
