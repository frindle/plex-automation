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


if __name__ == "__main__":
    test_only_listed_inputs_lose_the_gpu_frames()
    print("ok")
