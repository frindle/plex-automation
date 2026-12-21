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
