"""Give ffmpeg in the tiering container the host's NVIDIA GPU, with nothing injected when the container starts.

The usual ways (the NVIDIA container runtime's start hook, CDI from the runtime or from Docker) all fail for this
container: tierfs's mount dir is bound rshared so the host and Plex see the FUSE mount, and with an rshared bind
every one of them stops the container from starting ("error jailing process inside rootfs: open
/proc/self/mountinfo"). So docker-compose.tiering-gpu.yml only lets the container use the NVIDIA character devices
(device cgroup rules) and binds the host's driver library dir read-only at TIERING_GPU_LIBS, and the supervisor
calls prepare() before it starts anything:
  - it makes the device nodes (/dev/nvidiactl, nvidia0, nvidia-modeset, nvidia-uvm, nvidia-uvm-tools) from the
    majors in /proc/devices, so a node the host has not made yet never keeps the container from starting;
  - it links the driver's libraries (libcuda*, libnvcuvid*, libnvidia-*) into GPU_LIB_DIR, which the compose file
    puts on LD_LIBRARY_PATH. Only those names are linked, so the container's own libc and the rest stay its own.
    The links point at the host names (libcuda.so.1 is the host's own link), so a driver update is followed.
Nothing here is fatal: whatever fails is logged and the live stitch's encodes run on the CPU, as they do without
the GPU file (livestitch.pick_encoder tries the GPU and falls back).
"""

from __future__ import annotations

import os
import stat

GPU_LIB_DIR = "/run/nvlib"  # docker-compose.tiering-gpu.yml sets LD_LIBRARY_PATH to this
LIB_PREFIXES = ("libcuda.so", "libnvcuvid.so", "libnvidia-")
# (node, driver name in /proc/devices, minor). shortcut: one GPU (nvidia0); a second one needs nvidia1 here.
NODES = (("nvidiactl", "nvidiactl", 255), ("nvidia0", "nvidia", 0), ("nvidia-modeset", "nvidia-modeset", 254),
         ("nvidia-uvm", "nvidia-uvm", 0), ("nvidia-uvm-tools", "nvidia-uvm", 1))


def majors(text: str) -> dict:
    """Character device majors by driver name, from /proc/devices (block devices are not read)."""
    out: dict = {}
    for line in text.split("Block devices:")[0].splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit():
            out.setdefault(parts[1], int(parts[0]))
    return out


def prepare(env, log, devices="/proc/devices", dev="/dev", lib_dir=GPU_LIB_DIR, mknod=os.mknod) -> bool:
    """Make the device nodes and the library links when TIERING_GPU_LIBS names a dir. True when both are in place."""
    src = env.get("TIERING_GPU_LIBS")
    if not src:
        return False
    if not os.path.isdir(src):
        log(f"gpu: {src} is not a dir; encodes run on the CPU")
        return False
    try:
        with open(devices) as f:
            m = majors(f.read())
    except OSError as e:
        log(f"gpu: cannot read {devices} ({e.strerror}); encodes run on the CPU")
        return False
    ok = True
    for name, drv, minor in NODES:
        path = os.path.join(dev, name)
        if os.path.exists(path):
            continue
        if drv not in m:
            log(f"gpu: no {drv} driver on the host, so no {path}")
            ok = False
            continue
        try:
            mknod(path, stat.S_IFCHR | 0o666, os.makedev(m[drv], minor))
        except OSError as e:
            log(f"gpu: cannot make {path} ({e.strerror})")
            ok = False
    want = str(m.get("nvidia-uvm", ""))
    have = (env.get("TIERING_NVIDIA_UVM_MAJOR") or "").strip()
    if want and have != want:
        log(f"gpu: nvidia-uvm's major is {want} but the container may use {have or 'none'}: set "
            f"TIERING_NVIDIA_UVM_MAJOR={want} in .env and recreate tiering; encodes run on the CPU")
        ok = False
    os.makedirs(lib_dir, exist_ok=True)
    n = 0
    for f in sorted(os.listdir(src)):
        if not f.startswith(LIB_PREFIXES):
            continue
        link = os.path.join(lib_dir, f)
        target = os.path.join(src, f)
        if os.path.islink(link) and os.readlink(link) == target:
            n += 1
            continue
        try:
            if os.path.lexists(link):
                os.unlink(link)
            os.symlink(target, link)
            n += 1
        except OSError as e:
            log(f"gpu: cannot link {f} ({e.strerror})")
    if not any(f.startswith("libcuda.so") for f in os.listdir(lib_dir)):
        log(f"gpu: no libcuda in {src}; encodes run on the CPU")
        ok = False
    log(f"gpu: {n} driver files linked, device nodes {'ready' if ok else 'NOT all ready'}")
    return ok
