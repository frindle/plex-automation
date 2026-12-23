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
    assert rc == 1 and err.startswith("qsvenc: frame list line 1 has 4 fields, expected 5")
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0 500\n", "extbrc=1", "codec=hevc", "depth=10", "w=64", "h=64")  # HEVC Main 10 is allowed: on to the picture check
    assert rc == 1 and err == "qsvenc: unsupported picture"
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0 500\n", "extbrc=1", "w=64", "h=64")  # neither src= nor nal=
    assert rc == 1 and err == "qsvenc: unsupported picture"
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0\n", "bogus=1", *base)
    assert rc == 1 and err == "qsvenc: unknown argument"


def test_list_parse_is_per_line(qsvenc, tmp_path):
    base = ["w=64", "h=64", "nal=" + str(tmp_path / "none.h264")]
    # line 2 lacks its budget: it must die at line 2, not read line 3's rank as the budget
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0 500\n\n1 P 26 1\n2 P 26 2 500\n", "extbrc=1", *base)
    assert rc == 1 and err.startswith("qsvenc: frame list line 3 has 4 fields, expected 5")
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0 500\n1 P 26\n", "extbrc=1", *base)
    assert rc == 1 and "line 2 has 3 fields" in err
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0 500 7\n", "extbrc=1", *base)
    assert rc == 1 and "line 1 has more than 5 fields" in err
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0 500\n", *base)  # no extbrc: exactly 4
    assert rc == 1 and "line 1 has more than 4 fields" in err
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0 0\n", "extbrc=1", *base)
    assert rc == 1 and "line 1: byte budget below 1" in err
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0\n1 X 26 0\n", *base)
    assert rc == 1 and err == "qsvenc: bad frame list line 2"
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0\n" * 100001, *base)
    assert rc == 1 and "more than 100000 frames" in err
    # a valid list, blanks included, gets past the parse to the next check (no src= or nal= file here)
    rc, err = _run(qsvenc, tmp_path, "\n0 I 26 0 500\n\n1 P 26 1 500\n", "extbrc=1", "w=64", "h=64")
    assert rc == 1 and err == "qsvenc: unsupported picture"


def test_npic_is_an_argument(qsvenc, tmp_path):
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0\n", "npic=3", "w=64", "h=64")  # past the parse, to the picture check
    assert rc == 1 and err == "qsvenc: unsupported picture"


def test_trellis_and_tu_are_checked(qsvenc, tmp_path):
    base = ["w=64", "h=64", "src=" + str(tmp_path / "none.raw")]
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0\n", "trellis=1", "codec=hevc", *base)
    assert rc == 1 and err.startswith("qsvenc: trellis=1 is AVC only")
    for bad in ("0", "8", "-1", "x"):
        rc, err = _run(qsvenc, tmp_path, "0 I 26 0\n", "tu=" + bad, *base)
        assert rc == 1 and err == "qsvenc: tu= must be 1 to 7"
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0\n", "tu=7", "trellis=1", *base)  # valid: on to the source file
    assert rc == 1 and err == "qsvenc: cannot read the source pictures"


def test_nal_over_the_surface_cap_exits_3(qsvenc, tmp_path):
    lst = "0 I 26 0\n" + "".join(f"{i} P 26 {i}\n" for i in range(1, 400))  # 400 pictures of 1080p NV12: 1.2 GB
    rc, err = _run(qsvenc, tmp_path, lst, "w=1920", "h=1080", "nal=" + str(tmp_path / "none.h264"))
    assert rc == 3 and err.startswith("qsvenc: nal= too many surfaces")
    rc, err = _run(qsvenc, tmp_path, lst, "w=1920", "h=1080", "npic=400", "nal=" + str(tmp_path / "none.h264"))
    assert rc == 3
    # npic= stands in for the list's length: a short list with a long stream is refused too
    rc, err = _run(qsvenc, tmp_path, "0 I 26 0\n", "w=1920", "h=1080", "npic=400", "nal=" + str(tmp_path / "none.h264"))
    assert rc == 3
