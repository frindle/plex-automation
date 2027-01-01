"""Run inside the tiering image (stdin to `python -I -`): the filters a live rebuild's donor of another
size or HDR needs (cropdetect, zscale, tonemap) exist in its ffmpeg and do what stitch.donor_fit
plans with them. Exits non-zero when one is missing or a chain fails."""
import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, "/app")
from offload import stitch as st  # noqa: E402

st.need_filters(("cropdetect", "zscale", "tonemap"))
assert st.coded_in("x") == ["-apply_cropping", "codec", "-i", "x"], "this ffmpeg would cut a file's container cropping off its decodes"
tmp = tempfile.mkdtemp()
o, r = os.path.join(tmp, "o.mkv"), os.path.join(tmp, "r.mkv")
pat = "testsrc=s=1280x536:r=24:d=6,lutyuv=y=val*0.6+80"  # no near-black inside the picture: only the bars crop
enc = ["-c:v", "libx264", "-g", "24", "-pix_fmt", "yuv420p"]
# the donor: 1280x720 with scope bars; ours: the same picture at 640x360 with its own bars
subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", pat, "-vf", "pad=1280:720:0:92", *enc, r], check=True)
subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", pat, "-vf", "scale=640:268,pad=640:360:0:46",
                *enc, o], check=True)
rep = {}
f = st.donor_fit(o, r, 5.0, 0.0, (640, 360), {"pix_fmt": "yuv420p"}, {"width": 1280, "height": 720}, rep)
print(json.dumps(rep))
assert f == {}, f  # the same bars in the same frame: the whole frame, scaled (crop and pad run below)
assert rep["donor"]["framing"] < st.DONOR_FRAME_MAX, rep

# an HDR (PQ) donor for our SDR file: crop, scale, tonemap and pad give our frame
tone = st.tonemap_vf({"color_transfer": "smpte2084", "color_space": "bt2020nc", "color_primaries": "bt2020",
                      "color_range": "tv"}, "yuv420p")
v = dict(fps=24, w=640, h=360, **st.donor_vf((640, 360), (640, 268, 0, 46), (1280, 720), (1280, 536, 0, 92), tone=tone))
src = ("testsrc=s=1280x536:r=24:d=1,pad=1280:720:0:92,format=yuv420p10le,"
       "setparams=color_trc=smpte2084:color_primaries=bt2020:colorspace=bt2020nc:range=tv")
out = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", src, "-vf", st.video_filter(v), "-frames:v", "5",
                      "-f", "rawvideo", "-pix_fmt", "yuv420p", "-"], check=True, capture_output=True).stdout
assert len(out) == 5 * 640 * 360 * 3 // 2, len(out)
print("donor filters ok:", st.video_filter(v))
