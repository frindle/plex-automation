# Recorded encodes

The offload tests never encode video on the CPU where they run. `../clipshim.py` answers every
ffmpeg/x265/x264/vopenc call that would encode (libx264, libx265, libsvtav1, libaom-av1, mpeg4, libxvid, ffv1 ...)
from this directory: `meta/<key>.json` (exit code, outputs) and `blob/<sha256>` (the bytes).

A new or changed encode fails with exit 97 and its key. To record it: push the branch to `test-clips-record`; the
`tiering-clips` workflow runs the suite with `TIERING_CLIP_RECORD=1` on a GitHub runner that has the encoders and
uploads this directory as an artifact. Download it (`gh run download`), commit it, and delete clips no test uses
any more. Never record on the Unraid box or the Mac.
