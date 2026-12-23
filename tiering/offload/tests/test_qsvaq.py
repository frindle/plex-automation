"""qsvenc's per-macroblock QP map arithmetic, compiled and run only where gcc exists (no encoder involved)."""
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).parent


@pytest.mark.skipif(shutil.which("gcc") is None, reason="no gcc")
def test_qsvaq_map_arithmetic(tmp_path):
    exe = tmp_path / "qsvaq_test"
    subprocess.run(["gcc", "-O1", "-o", str(exe), str(HERE / "qsvaq_test.c"), "-lm"], check=True)
    r = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.strip() == "OK", r.stderr


def test_qsvenc_is_wired_to_the_map_and_fails_the_build_without_the_experimental_api():
    c = (HERE.parent / "qsvenc.c").read_text()
    assert '#include "qsvaq.h"' in c and "#error" in c
    assert "-DONEVPL_EXPERIMENTAL" in (HERE.parents[1] / "Dockerfile").read_text()
    assert "qsvaq.h" in (HERE.parents[1] / "Dockerfile").read_text()
