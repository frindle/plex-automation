"""The Plex Transcoder wrapper (tiering/offload/plex-transcoder-wrap.sh) changes only GPU chains of listed inputs: it drops
`-hwaccel_output_format cuda` when Plex's chain starts with hwupload and the input, as given or as it resolves, is
in tiering's list (or no list can be read)."""
import os
import subprocess
import tempfile

INIT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "plex-transcoder-wrap.sh")  # in offload/: the image has it too
GPU = ["-hwaccel", "cuda", "-hwaccel_output_format:0", "cuda"]
CHAIN = ["-filter_complex", "[0:0]hwupload[0];[0]scale_cuda=w=1280:h=720[1]"]


def body():
    lines, keep = [], False
    for line in open(INIT).read().splitlines():
        if line.endswith("cat <<'WRAP'"):
            keep = True
        elif line == "WRAP":
            break
        elif keep:
            lines.append(line)
    return "\n".join(lines) + "\n"


def run(d, args, lst):
    w = os.path.join(d, "Plex Transcoder")
    with open(w, "w") as f:
        f.write("#!/bin/sh\nL='%s'\n%s" % (lst, body()))
    with open(w + ".real", "w") as f:
        f.write('#!/bin/sh\nfor a; do echo "$a"; done\n')
    os.chmod(w, 0o755)
    os.chmod(w + ".real", 0o755)
    return subprocess.run([w, *args], capture_output=True, text=True, check=True).stdout.splitlines()


def test_only_listed_inputs_lose_the_gpu_frames():
    with tempfile.TemporaryDirectory() as d:
        mount, lib = os.path.join(d, "fs"), os.path.join(d, "lib")
        os.makedirs(mount)
        os.makedirs(lib)
        stitched, plain, linked = (os.path.join(lib, n) for n in ("stitched a.mkv", "plain.mkv", "off.mkv"))
        for p in (stitched, plain, os.path.join(mount, "id1.mkv")):
            open(p, "w").close()
        os.symlink(os.path.join(mount, "id1.mkv"), linked)
        lst = os.path.join(d, "plex-sps.list")
        with open(lst, "w") as f:
            f.write(f"prefix {mount}/\npath {stitched}\n")
        stripped = ["-hwaccel", "cuda", "-i", stitched, *CHAIN]
        assert run(d, [*GPU, "-i", stitched, *CHAIN], lst) == stripped
        assert run(d, [*GPU, "-i", linked, *CHAIN], lst) == ["-hwaccel", "cuda", "-i", linked, *CHAIN]
        assert run(d, [*GPU, "-i", plain, *CHAIN], lst) == [*GPU, "-i", plain, *CHAIN]
        assert run(d, [*GPU, "-i", stitched, "-vf", "scale=1280:720"], lst) == [*GPU, "-i", stitched, "-vf",
                                                                                  "scale=1280:720"]
        # no list to read: every GPU chain is changed (it plays, at the cost of the copy)
        assert run(d, [*GPU, "-i", plain, *CHAIN], os.path.join(d, "none")) == ["-hwaccel", "cuda", "-i", plain, *CHAIN]
        assert run(d, [*GPU, "-i", plain, *CHAIN], "") == ["-hwaccel", "cuda", "-i", plain, *CHAIN]



VA = ["-init_hw_device", "vaapi=vaapi:/dev/dri/renderD128", "-hwaccel:0", "vaapi", "-hwaccel_device:0", "vaapi",
      "-hwaccel_output_format:0", "vaapi"]
VACHAIN = ["-filter_complex", "[0:0]hwupload[0];[0]scale_vaapi=w=1280:h=720:format=nv12[1];[1]hwupload[2]",
           "-filter_hw_device", "vaapi"]


def test_quick_sync_decodes_on_the_cpu_only_for_path_lines():
    with tempfile.TemporaryDirectory() as d:
        mount, lib = os.path.join(d, "fs"), os.path.join(d, "lib")
        os.makedirs(mount)
        os.makedirs(lib)
        stitched, offloaded = os.path.join(lib, "stitched.mkv"), os.path.join(mount, "id1.mkv")
        for p in (stitched, offloaded):
            open(p, "w").close()
        lst = os.path.join(d, "plex-sps.list")
        with open(lst, "w") as f:
            f.write(f"prefix {mount}/\npath {stitched}\n")
        assert run(d, [*VA, "-i", stitched, *VACHAIN], lst) == [VA[0], VA[1], "-i", stitched, *VACHAIN]
        for args in ([*VA, "-i", offloaded, *VACHAIN],  # offloaded: live rebuilds keep the SPS, the GPU decode stays
                     [*VA, "-i", stitched, *VACHAIN[:2]],  # no -filter_hw_device: hwupload would have no device
                     [*VA, "-i", stitched, "-vf", "scale_vaapi=w=1280:h=720"]):  # no hwupload in the chain
            assert run(d, args, lst) == args
        # no list: the GPU decode stays (the CPU decode of every Quick Sync transcode costs too much)
        assert run(d, [*VA, "-i", stitched, *VACHAIN], "") == [*VA, "-i", stitched, *VACHAIN]


TM = ("[0:0]hwupload[0];[0]scale_vaapi=w=3840:h=2160:format=p010[1];[1]hwmap=derive_device=opencl[2];"
      "[2]tonemap_opencl=tonemap=mobius:format=nv12:m=bt709:p=bt709:r=tv[3];[3]hwmap=derive_device=vaapi:reverse=1[4];"
      "[4]hwupload[5]")  # Plex 1.43.6's chain (job 1980)
TM_VAAPI = ("[0:0]hwupload[0];[0]scale_vaapi=w=3840:h=2160:format=p010[1];"
            "[1]tonemap_vaapi=format=nv12:matrix=bt709:primaries=bt709:transfer=bt709[4];[4]hwupload[5]")


def test_quick_sync_tone_mapping_moves_off_opencl_only_with_mastering_metadata():
    with tempfile.TemporaryDirectory() as d:
        hdr, bare = os.path.join(d, "hdr10.mkv"), os.path.join(d, "bare.mkv")
        for p in (hdr, bare):
            open(p, "w").close()
        w = os.path.join(d, "Plex Transcoder")
        with open(w, "w") as f:
            f.write("#!/bin/sh\nL=''\n%s" % body())
        probes = os.path.join(d, "probes")
        with open(w + ".real", "w") as f:  # the probe (showinfo) sees mastering-display data only in hdr10.mkv
            f.write('#!/bin/sh\ncase "$*" in *showinfo*) echo x >> "%s"; case "$*" in *hdr10*) '
                    'echo "side data - mastering display: has_primaries:1" >&2 ;; esac; exit 0 ;; esac\n'
                    'for a; do echo "$a"; done\n' % probes)
        os.chmod(w, 0o755)
        os.chmod(w + ".real", 0o755)

        def go(*a):
            return subprocess.run([w, *a], capture_output=True, text=True, check=True).stdout.splitlines()

        args = [*VA, "-i", hdr, "-filter_complex", TM, "-filter_hw_device", "vaapi"]
        assert go(*args) == [*VA, "-i", hdr, "-filter_complex", TM_VAAPI, "-filter_hw_device", "vaapi"]
        assert go(*args) == [*VA, "-i", hdr, "-filter_complex", TM_VAAPI, "-filter_hw_device", "vaapi"]
        assert open(probes).read().count("x") == 1  # probed once per file version
        for a in ([*VA, "-i", bare, "-filter_complex", TM, "-filter_hw_device", "vaapi"],  # no metadata: no frames
                  [*VA, "-i", hdr, "-filter_complex", TM.replace("r=tv", "r=tv:apply_dovi=1"), "-filter_hw_device",
                   "vaapi"],  # Dolby Vision reshaping stays with OpenCL
                  [*VA, "-i", hdr, *VACHAIN]):  # no tone mapping
            assert go(*a) == a


if __name__ == "__main__":
    test_only_listed_inputs_lose_the_gpu_frames()
    test_quick_sync_decodes_on_the_cpu_only_for_path_lines()
    test_quick_sync_tone_mapping_moves_off_opencl_only_with_mastering_metadata()
    print("ok")
