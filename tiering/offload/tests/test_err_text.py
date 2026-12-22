"""stitch.err_text: a failed tool's error keeps its first words (the cause) as well as its last (lab 2971: the GPU encode's
first line was cut off)"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))
from tiering.offload import stitch as sx  # noqa: E402


def test_short_stays_whole_long_keeps_head_and_tail():
    assert sx.err_text(b"  x failed\n") == "x failed"
    t = sx.err_text(b"CAUSE " + b"m" * 2000 + b" EFFECT")
    assert t.startswith("CAUSE ") and t.endswith(" EFFECT") and " ... " in t and len(t) == 805


def test_run_error_has_the_first_line():
    try:
        sx.run(["sh", "-c", "echo FIRST >&2; yes z | head -c 3000 >&2; echo LAST >&2; exit 3"])
    except sx.ToolError as e:
        assert "FIRST" in str(e) and "LAST" in str(e)
    else:
        raise AssertionError("no ToolError")


FAKE_QSV = 'test "$2" -ge 400 || { echo "[hevc_qsv] Invalid FrameType:0." >&2; exit 1; }'


def test_qsv_empty_frame_retries_with_a_bigger_buffer():
    r = sx.run(["sh", "-c", FAKE_QSV, "sh", "-bufsize", "100"])  # passes at 4x (400)
    assert r.returncode == 0


def test_qsv_empty_frame_that_never_fits_still_fails():
    try:
        sx.run(["sh", "-c", FAKE_QSV, "sh", "-bufsize", "10"])  # 40 and 160 still too small
    except sx.ToolError as e:
        assert "Invalid FrameType" in str(e)
    else:
        raise AssertionError("expected a ToolError")


BANNER = (b"libva info: VA-API version 1.22.0\nlibva info: Trying to open /x/iHD_drv_video.so\n"
          b"libva info: Found init function __vaDriverInit_1_22\nlibva info: va_openDriver() returns 0\n"
          b"ffmpeg version 7.1 Copyright (c) the FFmpeg developers\n  built with gcc 14\n  configuration: --enable-vaapi\n"
          b"  libavutil      59. 39.100 / 59. 39.100\n")


def test_the_driver_banner_does_not_hide_the_error():
    t = sx.err_text(BANNER + b"[h264_qsv @ 0x1] Error initializing the encoder: unsupported (-3)\n")
    assert t == "[h264_qsv @ 0x1] Error initializing the encoder: unsupported (-3)"
    assert sx.err_lines(BANNER + b"libva error: vaCreateContext failed\n") == ["libva error: vaCreateContext failed"]


def test_a_stderr_of_only_banner_stays_whole():
    assert sx.err_lines(b"libva info: only this\n") == ["libva info: only this"]


def test_run_error_drops_the_banner():
    try:
        sx.run(["sh", "-c", "echo 'libva info: VA-API version 1.22.0' >&2; echo REAL >&2; exit 1"])
    except sx.ToolError as e:
        assert str(e) == "sh failed: REAL"
    else:
        raise AssertionError("no ToolError")
