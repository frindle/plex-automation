"""Read-only survey: for each HEVC file given (paths on the command line, or one per line on stdin), whether
some stitch.QSV_SHARE setting writes its SPS exactly (the check a live rebuild applies). Needs ffmpeg with
hevc_qsv and /dev/dri. Prints counts and masked ids only.

Run (inside the container, cwd /app): python3 -m offload.qsv_survey FILE... | python3 -m offload.qsv_survey < list
"""
from __future__ import annotations

import hashlib
import sys
import tempfile
from collections import Counter
from fractions import Fraction

from . import stitch as st


def survey_one(path: str) -> str:
    """"" when no setting keeps the SPS, "skip" when hevc_qsv is not tried on it, else the setting"""
    m = st.open_layout(path)
    vt = m.tracks[m.vtrack]
    pv = st.parse_cp(vt["codec"], vt["private"])
    osps = [n for n in pv["nals"] if (n[0] >> 1) & 0x3F == 33]
    if len(osps) != 1 or not st.qsv_may_share(st.hevc_sps_fields(osps[0])):
        return "skip"
    s = st.ffprobe_json(path, "-select_streams", "v:0", "-show_entries",
                        "stream=pix_fmt,avg_frame_rate,color_primaries,color_transfer,color_space,color_range")["streams"][0]
    v = dict(enc="hevc_qsv", w=vt["w"], h=vt["h"], fps=Fraction(s.get("avg_frame_rate") or "24/1"),
             pix_fmt=s.get("pix_fmt", "yuv420p"), primaries=s.get("color_primaries"), trc=s.get("color_transfer"),
             space=s.get("color_space"), range=s.get("color_range"), hdr={"master": None, "cll": None},
             x264=[], x265=[], preset=None)
    with tempfile.TemporaryDirectory() as d:
        _ids, shared, _est = st.share_sps(v, vt, pv, st.pick_ps_ids(vt["codec"], pv["nals"]), path, 0.0,
                                          lambda n: d + "/" + n, [], gpu="hevc_qsv")
    return " ".join(map(str, v["nvenc"])) if shared else ""


def main(argv=None) -> int:
    paths = list(argv if argv is not None else sys.argv[1:]) or [p.rstrip("\n") for p in sys.stdin if p.strip()]
    tally, kept = Counter(), []
    for p in paths:
        mask = hashlib.sha1(p.encode()).hexdigest()[:8]
        try:
            r = survey_one(p)
        except (st.ToolError, OSError, ValueError, KeyError, IndexError, StopIteration):
            r = "error"
        tally[{"": "no setting keeps it", "skip": "not tried (SPS shape)", "error": "unreadable"}.get(r, "SPS kept")] += 1
        if r not in ("", "skip", "error"):
            kept.append("%s  %s" % (mask, r))
    print("files %d" % len(paths))
    for k, n in sorted(tally.items()):
        print("%-24s %d" % (k, n))
    print("(low_power bf refs b_strategy) per file whose SPS is kept:")
    print("\n".join(kept))
    return 0


if __name__ == "__main__":
    sys.exit(main())
