import os
import stat

from tiering.offload import gpu

PROC = """Character devices:
  1 mem
195 nvidia
195 nvidia-modeset
195 nvidiactl
509 nvidia-uvm

Block devices:
  8 sd
509 blkext
"""


def _setup(tmp_path):
    src = tmp_path / "lib64"
    src.mkdir()
    for f in ("libcuda.so.620.1", "libnvidia-encode.so.620.1", "libnvcuvid.so.620.1", "libc.so.6", "libz.so.1"):
        (src / f).write_text("x")
    os.symlink("libcuda.so.620.1", src / "libcuda.so.1")
    proc = tmp_path / "devices"
    proc.write_text(PROC)
    dev = tmp_path / "dev"
    dev.mkdir()
    return src, proc, dev


def test_majors_reads_char_devices_only():
    assert gpu.majors(PROC) == {"mem": 1, "nvidia": 195, "nvidia-modeset": 195, "nvidiactl": 195, "nvidia-uvm": 509}


def test_prepare_makes_nodes_and_links_only_driver_libs(tmp_path):
    src, proc, dev = _setup(tmp_path)
    made, logs = [], []
    lib = tmp_path / "nvlib"
    ok = gpu.prepare({"TIERING_GPU_LIBS": str(src), "TIERING_NVIDIA_UVM_MAJOR": "509"}, logs.append,
                     devices=str(proc), dev=str(dev), lib_dir=str(lib),
                     mknod=lambda p, mode, d: made.append((os.path.basename(p), stat.S_ISCHR(mode),
                                                           os.major(d), os.minor(d))))
    assert ok, logs
    assert sorted(made) == [("nvidia-modeset", True, 195, 254), ("nvidia-uvm", True, 509, 0),
                            ("nvidia-uvm-tools", True, 509, 1), ("nvidia0", True, 195, 0),
                            ("nvidiactl", True, 195, 255)]
    assert sorted(os.listdir(lib)) == ["libcuda.so.1", "libcuda.so.620.1", "libnvcuvid.so.620.1",
                                       "libnvidia-encode.so.620.1"]
    assert os.readlink(lib / "libcuda.so.1") == str(src / "libcuda.so.1")
    # a second start (supervisor restart in the same container) changes nothing and is still ready
    assert gpu.prepare({"TIERING_GPU_LIBS": str(src), "TIERING_NVIDIA_UVM_MAJOR": "509"}, logs.append,
                       devices=str(proc), dev=str(dev), lib_dir=str(lib), mknod=lambda *a: None)


def test_prepare_off_without_the_gpu_file(tmp_path):
    logs = []
    assert gpu.prepare({}, logs.append) is False
    assert logs == []


def test_prepare_says_when_the_uvm_rule_is_stale_or_unset(tmp_path):
    src, proc, dev = _setup(tmp_path)
    for env in ({"TIERING_NVIDIA_UVM_MAJOR": "510"}, {}):
        logs = []
        ok = gpu.prepare({"TIERING_GPU_LIBS": str(src), **env}, logs.append, devices=str(proc), dev=str(dev),
                         lib_dir=str(tmp_path / "nvlib"), mknod=lambda *a: None)
        assert not ok
        assert any("TIERING_NVIDIA_UVM_MAJOR=509" in m for m in logs)


def test_prepare_failure_is_logged_not_raised(tmp_path):
    src, proc, dev = _setup(tmp_path)
    logs = []

    def deny(*a):
        raise PermissionError(1, "Operation not permitted")

    assert not gpu.prepare({"TIERING_GPU_LIBS": str(src)}, logs.append, devices=str(proc), dev=str(dev),
                           lib_dir=str(tmp_path / "nvlib"), mknod=deny)
    assert any("cannot make" in m for m in logs)
