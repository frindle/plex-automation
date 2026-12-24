import os
import stat

from tiering.offload import gpu

# /proc/devices from the Unraid host the GPU file was tested on (driver 620), cut to the lines that matter
PROC = """Character devices:
  1 mem
195 nvidia
195 nvidia-modeset
195 nvidiactl
234 nvidia-nvlink
235 nvidia-caps
236 nvidia-caps-imex-channels
509 nvidia-uvm
511 nvidia-nvswitch

Block devices:
  8 sd
509 blkext
"""
UVM = {"TIERING_NVIDIA_UVM_MAJOR": "509"}


def _setup(tmp_path, proc=PROC):
    src = tmp_path / "lib64"
    src.mkdir()
    for f in ("libcuda.so.620.1", "libnvidia-encode.so.620.1", "libnvcuvid.so.620.1", "libc.so.6", "libz.so.1"):
        (src / f).write_text("x")
    os.symlink("libcuda.so.620.1", src / "libcuda.so.1")
    p = tmp_path / "devices"
    p.write_text(proc)
    dev = tmp_path / "dev"
    dev.mkdir()
    return src, p, dev


def _run(src, proc, dev, lib, env=UVM, made=None, logs=None):
    made = [] if made is None else made
    logs = [] if logs is None else logs

    def mknod(path, mode, d):
        made.append((os.path.basename(path), stat.S_ISCHR(mode), os.major(d), os.minor(d)))
        open(path, "w").close()

    return gpu.prepare({"TIERING_GPU_LIBS": str(src), **env}, logs.append, devices=str(proc), dev=str(dev),
                       lib_dir=str(lib), mknod=mknod)


def test_a_lib_dir_that_cannot_be_made_is_logged_not_raised(tmp_path):
    """livestitch calls prepare() with no try before it probes the encoders: an OSError here ended the rebuild."""
    src, proc, dev = _setup(tmp_path)
    logs = []
    assert _run(src, proc, dev, proc / "nvlib", logs=logs) is False  # under a file: makedirs raises
    assert any("cannot set up" in x for x in logs)


def test_majors_reads_char_devices_only():
    m = gpu.majors(PROC)
    assert m["nvidia-uvm"] == 509 and m["nvidiactl"] == 195 and "sd" not in m


def test_prepare_makes_nodes_and_links_only_driver_libs(tmp_path):
    src, proc, dev = _setup(tmp_path)
    made, logs = [], []
    lib = tmp_path / "nvlib"
    assert _run(src, proc, dev, lib, made=made, logs=logs), logs
    assert sorted(made) == [("nvidia-modeset", True, 195, 254), ("nvidia-uvm", True, 509, 0),
                            ("nvidia-uvm-tools", True, 509, 1), ("nvidia0", True, 195, 0),
                            ("nvidiactl", True, 195, 255)]
    assert sorted(os.listdir(lib)) == ["libcuda.so.1", "libcuda.so.620.1", "libnvcuvid.so.620.1",
                                       "libnvidia-encode.so.620.1"]
    assert os.readlink(lib / "libcuda.so.1") == str(src / "libcuda.so.1")
    assert not gpu.missing(str(dev))
    # a second start in the same container (supervisor restart): the nodes are there, nothing is made again
    made.clear()
    assert _run(src, proc, dev, lib, made=made)
    assert made == []


def test_driver_update_drops_links_to_the_old_version(tmp_path):
    src, proc, dev = _setup(tmp_path)
    lib = tmp_path / "nvlib"
    assert _run(src, proc, dev, lib)
    os.unlink(src / "libcuda.so.1")
    os.unlink(src / "libcuda.so.620.1")
    (src / "libcuda.so.630.1").write_text("x")
    os.symlink("libcuda.so.630.1", src / "libcuda.so.1")
    assert _run(src, proc, dev, lib)
    assert "libcuda.so.620.1" not in os.listdir(lib)
    assert os.path.exists(lib / "libcuda.so.630.1")


def test_uvm_not_loaded_yet_makes_the_rest_and_says_so(tmp_path):
    src, proc, dev = _setup(tmp_path, PROC.replace("509 nvidia-uvm\n", ""))
    made, logs = [], []
    assert not _run(src, proc, dev, tmp_path / "nvlib", made=made, logs=logs)
    assert sorted(n for n, *_ in made) == ["nvidia-modeset", "nvidia0", "nvidiactl"]
    assert any("nvidia-uvm is not loaded" in m for m in logs)
    assert gpu.missing(str(dev))


def test_prepare_off_without_the_gpu_file():
    logs = []
    assert gpu.prepare({}, logs.append) is False
    assert logs == []


def test_a_missing_driver_dir_is_logged(tmp_path):
    logs = []
    assert not gpu.prepare({"TIERING_GPU_LIBS": str(tmp_path / "nope")}, logs.append)
    assert any("is not a dir" in m for m in logs)


def test_prepare_says_when_the_uvm_rule_is_stale_or_unset(tmp_path):
    src, proc, dev = _setup(tmp_path)
    for env in ({"TIERING_NVIDIA_UVM_MAJOR": "510"}, {}):
        logs = []
        assert not _run(src, proc, dev, tmp_path / "nvlib", env=env, logs=logs)
        assert any("TIERING_NVIDIA_UVM_MAJOR=509" in m for m in logs)


def test_prepare_failure_is_logged_not_raised(tmp_path):
    src, proc, dev = _setup(tmp_path)
    logs = []

    def deny(*a):
        raise PermissionError(1, "Operation not permitted")

    assert not gpu.prepare({"TIERING_GPU_LIBS": str(src), **UVM}, logs.append, devices=str(proc), dev=str(dev),
                           lib_dir=str(tmp_path / "nvlib"), mknod=deny)
    assert any("cannot make" in m for m in logs)


def test_supervisor_starts_even_when_the_gpu_setup_raises(monkeypatch):
    from tiering.offload import supervise

    def boom(*a, **k):
        raise RuntimeError("bad driver dir")

    started = []

    class FakeSup:
        def __init__(self, s):
            pass

        def on_signal(self, *a):
            pass

        def run(self):
            started.append(1)
            return 0

    monkeypatch.setattr(gpu, "prepare", boom)
    monkeypatch.setattr(supervise, "Supervisor", FakeSup)
    monkeypatch.setattr(supervise.signal, "signal", lambda *a: None)
    monkeypatch.setattr(supervise, "healthy", lambda url: False)  # no tierfs runs yet at a container start
    assert supervise.main([]) == 0
    assert started == [1]
