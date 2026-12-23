"""qsvenc.c without a GPU: its fitting logic (qsvenc_brc_test.c) and its argument and frame-list checks, which fail
before the device is touched. Skipped where gcc or the oneVPL headers are missing (the production image builds them)."""
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).parent
SRC = HERE.parent / "qsvenc.c"


def _flags():
    if not shutil.which("gcc") or not shutil.which("pkg-config"):
        pytest.skip("gcc or pkg-config missing")
    p = subprocess.run(["pkg-config", "--cflags", "--libs", "vpl", "libva", "libva-drm"], capture_output=True, text=True)
    if p.returncode:
        pytest.skip("libvpl or libva headers missing")
    return p.stdout.split()


@pytest.fixture(scope="module")
def qsvenc(tmp_path_factory):
    d = tmp_path_factory.mktemp("qsv")
    exe = d / "qsvenc"
    subprocess.run(["gcc", "-O1", "-Wall", "-Werror", "-o", str(exe), str(SRC)] + _flags() + ["-lm"], check=True)
    return exe


def test_per_frame_fitting_logic(tmp_path):
    exe = tmp_path / "t"
    subprocess.run(["gcc", "-O1", "-o", str(exe), str(HERE / "qsvenc_brc_test.c")] + _flags() + ["-lm"], check=True)
    assert subprocess.run([str(exe)], capture_output=True, text=True).stdout.strip() == "ok"


def _run(exe, tmp_path, lst, *args):
    (tmp_path / "l").write_text(lst)
    p = subprocess.run([str(exe), str(tmp_path / "l"), str(tmp_path / "o")] + list(args), capture_output=True, text=True)
    return p.returncode, p.stderr.strip()


def test_flag_and_list_errors_are_one_clear_line(qsvenc, tmp_path):
    base = ["w=64", "h=64", "nal=" + str(tmp_path / "none.h264")]
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0\n", "extbrc=1", *base)  # no budget column
    assert rc == 1 and err == "qsvenc: extbrc=1 needs a byte budget in the 5th column of every list line"
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0 500\n", "extbrc=1", "codec=hevc", *base)
    assert rc == 1 and "AVC 8-bit only" in err
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0 500\n", "extbrc=1", "w=64", "h=64")  # neither src= nor nal=
    assert rc == 1 and err == "qsvenc: unsupported picture"
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0\n", "bogus=1", *base)
    assert rc == 1 and err == "qsvenc: unknown argument"
