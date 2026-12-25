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


def test_quick_sync_chains_keep_the_gpu_decode_and_get_autoscale_0():
    """lab 2279: at a rebuilt stretch's own SPS a VAAPI chain runs through when ffmpeg adds no software scale on the
    rebuild (-autoscale 0, an output option: before the output, the last argument), listed input or not"""
    with tempfile.TemporaryDirectory() as d:
        mount, lib = os.path.join(d, "fs"), os.path.join(d, "lib")
        os.makedirs(mount)
        os.makedirs(lib)
        stitched, offloaded, plain = os.path.join(lib, "stitched.mkv"), os.path.join(mount, "id1.mkv"), os.path.join(lib, "p.mkv")
        for p in (stitched, offloaded, plain):
            open(p, "w").close()
        lst = os.path.join(d, "plex-sps.list")
        with open(lst, "w") as f:
            f.write(f"prefix {mount}/\npath {stitched}\n")
        for inp in (stitched, offloaded, plain):
            for li in (lst, ""):
                assert run(d, [*VA, "-i", inp, *VACHAIN, "out.ts"], li) == [*VA, "-i", inp, *VACHAIN, "-autoscale", "0", "out.ts"]
        args = [*VA, "-i", stitched, "-vf", "scale_vaapi=w=1280:h=720", "out.ts"]  # no hwupload in the chain: unchanged
        assert run(d, args, lst) == args
        # an OpenCL tone map without plex-hdr-meta.so next to the transcoder: only -autoscale 0, nothing moves to the CPU
        tm = ["-filter_complex", "[0:0]hwupload[0];[0]scale_vaapi=format=p010[1];[1]hwmap=derive_device=opencl[2];"
              "[2]tonemap_opencl=tonemap=mobius:format=nv12:m=bt709:p=bt709:r=tv[3];[3]hwmap=derive_device=vaapi:reverse=1[4];"
              "[4]hwupload[5]", "-filter_hw_device", "vaapi"]
        for inp in (stitched, offloaded, plain):
            assert run(d, [*VA, "-i", inp, *tm, "out.ts"], lst) == [*VA, "-i", inp, *tm, "-autoscale", "0", "out.ts"]


def test_listed_opencl_tone_maps_become_tonemap_vaapi():
    """OpenCL stops at a rebuilt stretch's own SPS (labs 2290/2296): with plex-hdr-meta.so there, a listed input's OpenCL
    branch becomes tonemap_vaapi between the same labels (output format kept) and the shim, not the exit guard, is
    preloaded. Unlisted inputs and graphs of another shape keep OpenCL and the guard."""
    tm = ["-filter_complex", "[0:0]hwupload[0];[0]scale_vaapi=w=718:h=306:format=p010[1];[1]hwmap=derive_device=opencl[2];"
          "[2]tonemap_opencl=tonemap=mobius:format=nv12:m=bt709:p=bt709:r=tv[3];[3]hwmap=derive_device=vaapi:reverse=1[4];"
          "[4]format=vaapi[5]", "-filter_hw_device", "vaapi"]
    va = ["-filter_complex", "[0:0]hwupload[0];[0]scale_vaapi=w=718:h=306:format=p010[1];"
          "[1]tonemap_vaapi=format=nv12:matrix=bt709:primaries=bt709:transfer=bt709,procamp_vaapi=b=25:c=1.4[4];[4]format=vaapi[5]", "-filter_hw_device", "vaapi"]
    with tempfile.TemporaryDirectory() as d:
        mount, lib = os.path.join(d, "fs"), os.path.join(d, "lib")
        os.makedirs(mount)
        os.makedirs(lib)
        stitched, offloaded, plain = os.path.join(lib, "stitched.mkv"), os.path.join(mount, "id1.mkv"), os.path.join(lib, "p.mkv")
        for p in (stitched, offloaded, plain):
            open(p, "w").close()
        lst = os.path.join(d, "plex-sps.list")
        with open(lst, "w") as f:
            f.write(f"prefix {mount}/\npath {stitched}\n")
        m, g = os.path.join(d, "plex-hdr-meta.so"), os.path.join(d, "plex-exit-guard.so")
        open(m, "w").close()
        open(g, "w").close()
        w = os.path.join(d, "Plex Transcoder")
        with open(w, "w") as f:
            f.write("#!/bin/sh\nL='%s'\n%s" % (lst, body()))
        with open(w + ".real", "w") as f:
            f.write('#!/bin/sh\necho "LD_PRELOAD=${LD_PRELOAD:-}"\nfor a; do echo "$a"; done\n')
        os.chmod(w, 0o755)
        os.chmod(w + ".real", 0o755)
        env = {k: v for k, v in os.environ.items() if k != "LD_PRELOAD"}

        def go(*args):
            return subprocess.run([w, *args], capture_output=True, text=True, check=True, env=env).stdout.splitlines()
        for inp in (stitched, offloaded):
            assert go(*VA, "-i", inp, *tm, "out.ts") == ["LD_PRELOAD=" + g + ":" + m, *VA, "-i", inp, *va, "-autoscale", "0", "out.ts"]
        assert go(*VA, "-i", plain, *tm, "out.ts") == ["LD_PRELOAD=" + g, *VA, "-i", plain, *tm, "-autoscale", "0", "out.ts"]
        odd = ["-filter_complex", "[0:0]hwupload[0];[0]hwmap=derive_device=opencl[2];[2]tonemap_opencl=format=nv12[3];[3]hwdownload[4]"]
        assert go(*VA, "-i", stitched, *odd, "out.ts") == ["LD_PRELOAD=" + g, *VA, "-i", stitched, *odd, "-autoscale", "0", "out.ts"]
        assert go(*VA, "-i", stitched, *VACHAIN, "out.ts") == ["LD_PRELOAD=" + g, *VA, "-i", stitched, *VACHAIN, "-autoscale", "0", "out.ts"]


def test_listed_inputs_get_the_read_error_guard():
    """A read error (EIO) on a listed input turns exit 0 into 74 through plex-exit-guard.so, which is preloaded with
    PLEX_READ_GUARD=<marker file for the input>. Unlisted inputs, and every input when no list is readable, get neither the preload nor the variable."""
    with tempfile.TemporaryDirectory() as d:
        mount = os.path.join(d, "fs")
        os.makedirs(mount)
        listed, plain = os.path.join(mount, "id1.mkv"), os.path.join(d, "p.mkv")
        lst = os.path.join(d, "plex-sps.list")
        with open(lst, "w") as f:
            f.write(f"prefix {mount}/\n")
        g = os.path.join(d, "plex-exit-guard.so")
        w = os.path.join(d, "Plex Transcoder")
        with open(w, "w") as f:
            f.write("#!/bin/sh\nL='%s'\n%s" % (lst, body()))
        with open(w + ".real", "w") as f:
            f.write('#!/bin/sh\necho "LD_PRELOAD=${LD_PRELOAD:-}"\nprintf "RG=%s|" "${PLEX_READ_GUARD:-}"\n')
        os.chmod(w, 0o755)
        os.chmod(w + ".real", 0o755)
        env = {k: v for k, v in os.environ.items() if k not in ("LD_PRELOAD", "PLEX_READ_GUARD")}

        def go(*args):
            return subprocess.run([w, *args], capture_output=True, text=True, check=True, env=env).stdout
        assert go("-i", listed, "o.mp4") == "LD_PRELOAD=\nRG=|"  # no guard built: nothing
        open(g, "w").close()
        mk = "/tmp/plex-read-guard/" + subprocess.run(f"printf %s '{listed}' | cksum | cut -d' ' -f1", shell=True, capture_output=True, text=True).stdout.strip()
        if os.path.exists(mk):
            os.remove(mk)
        assert go("-i", listed, "o.mp4") == f"LD_PRELOAD={g}\nRG={mk}|"
        assert go("-i", plain, "o.mp4") == "LD_PRELOAD=\nRG=|"
        # the guard tripped a moment ago: Plex's software retry (no -hwaccel) of the same input is refused at once
        open(mk, "w").close()
        try:
            r = subprocess.run([w, "-i", listed, "o.mp4"], capture_output=True, text=True, env=env)
            assert r.returncode == 74 and r.stdout == ""  # the transcoder did not start
            assert go("-hwaccel", "vaapi", "-i", listed, "o.mp4").startswith("LD_PRELOAD=")  # a Quick Sync run goes on
            assert go("-i", plain, "o.mp4") == "LD_PRELOAD=\nRG=|"  # another input too
            os.utime(mk, (0, 0))  # an old marker is ignored
            assert go("-i", listed, "o.mp4").startswith("LD_PRELOAD=")
        finally:
            os.remove(mk)


def test_opencl_chains_preload_the_exit_guard():
    """Quick Sync HDR tone mapping runs through OpenCL, whose runtime aborts at teardown after a finished job: chains that
    use OpenCL get plex-exit-guard.so (next to the transcoder) preloaded, and only when it is there."""
    ocl = ["-filter_complex", "[0:0]scale_vaapi=format=p010[1];[1]hwmap=derive_device=opencl[2];"
           "[2]tonemap_opencl=tonemap=mobius:format=nv12[3];[3]hwmap=derive_device=vaapi:reverse=1[4]"]
    with tempfile.TemporaryDirectory() as d:
        w = os.path.join(d, "Plex Transcoder")
        with open(w, "w") as f:
            f.write("#!/bin/sh\nL=''\n%s" % body())
        with open(w + ".real", "w") as f:
            f.write('#!/bin/sh\necho "LD_PRELOAD=${LD_PRELOAD:-}"\n')
        os.chmod(w, 0o755)
        os.chmod(w + ".real", 0o755)
        env = {k: v for k, v in os.environ.items() if k != "LD_PRELOAD"}

        def go(*args):
            return subprocess.run([w, *args], capture_output=True, text=True, check=True, env=env).stdout.strip()
        assert go("-i", "x.mkv", *ocl) == "LD_PRELOAD="  # no guard built: nothing preloaded
        g = os.path.join(d, "plex-exit-guard.so")
        open(g, "w").close()
        assert go("-i", "x.mkv", *ocl) == "LD_PRELOAD=" + g
        assert go("-i", "x.mkv", "-vf", "scale_vaapi=w=1280:h=720") == "LD_PRELOAD="  # no OpenCL: unchanged


if __name__ == "__main__":
    test_only_listed_inputs_lose_the_gpu_frames()
    test_quick_sync_chains_keep_the_gpu_decode_and_get_autoscale_0()
    test_listed_opencl_tone_maps_become_tonemap_vaapi()
    test_listed_inputs_get_the_read_error_guard()
    test_opencl_chains_preload_the_exit_guard()
    print("ok")


def test_a_cpu_video_encode_is_refused():
    """Penn, 12-25: Plex must not fall back to encoding on the CPU when its GPU slots are full."""
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "libx264 sample.mkv")
        gpu = ["-codec:0", "mpeg4", "-i", src, "-codec:0", "h264_vaapi", "-codec:1", "aac", "o.mpd"]
        assert run(d, gpu, "")[-1] == "o.mpd"  # a CPU decode with a GPU encode goes on, whatever the file is called
        assert run(d, ["-i", src, "-codec:0", "copy", "-codec:1", "aac", "o.mpd"], "")[-1] == "o.mpd"  # so does a remux
        for enc in (["-codec:0", "libx264"], ["-codec:v:0", "libx264"], ["-c:v", "libx265"]):
            r = subprocess.run([os.path.join(d, "Plex Transcoder"), "-i", src, *enc, "o.mpd"], capture_output=True, text=True)
            assert (r.returncode, r.stdout) == (74, ""), enc  # the transcoder did not start
            assert "no CPU video encode" in r.stderr
