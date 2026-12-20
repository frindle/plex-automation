"""plex-exit-guard.so (tiering/offload/plex-exit-guard.c): an abort() after the program has chosen its exit code (main
returned, or exit() was called) exits with that code; an abort before that stays a SIGABRT. Here the abort comes from a
dlopen()ed library's destructor, as Intel's OpenCL runtime does in Plex's transcoder. And once the program itself has
written its output's trailer, an abort from Intel's runtime (libigdrcl) exits 0."""
import os
import shutil
import subprocess
import tempfile

import pytest

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "plex-exit-guard.c")
CC = shutil.which("cc") or shutil.which("gcc")
LIB = "#include <stdlib.h>\n__attribute__((destructor)) static void teardown(void) { abort(); }\n"
PROG = r"""
#include <dlfcn.h>
#include <stdlib.h>
#include <string.h>
static void late(void) { abort(); }
int main(int argc, char **argv) {
  if (argc < 3 || !dlopen(argv[1], RTLD_NOW)) return 90;
  if (!strcmp(argv[2], "abort")) abort();
  if (!strcmp(argv[2], "exit")) { atexit(late); exit(5); }
  return atoi(argv[2]);
}
"""


def build(d):
    def cc(*args):
        subprocess.run([CC, *args], check=True, capture_output=True)
    for name, text in (("lib.c", LIB), ("prog.c", PROG)):
        with open(os.path.join(d, name), "w") as f:
            f.write(text)
    g, lib, prog = (os.path.join(d, n) for n in ("guard.so", "lib.so", "prog"))
    cc("-O2", "-shared", "-fPIC", "-nostdlib", "-fno-stack-protector", "-o", g, SRC)  # as the deploy job builds it
    cc("-shared", "-fPIC", "-o", lib, os.path.join(d, "lib.c"))
    cc("-o", prog, os.path.join(d, "prog.c"), "-ldl")
    return g, lib, prog


@pytest.mark.skipif(not CC, reason="no C compiler")
def test_an_abort_after_the_exit_code_is_chosen_keeps_that_code():
    with tempfile.TemporaryDirectory() as d:
        g, lib, prog = build(d)
        env = {k: v for k, v in os.environ.items() if k != "LD_PRELOAD"}

        def rc(mode, guard=True):
            return subprocess.run([prog, lib, mode], env={**env, "LD_PRELOAD": g} if guard else env).returncode
        assert rc("0", guard=False) == -6  # without the guard: the teardown abort is what the caller sees
        assert rc("0") == 0
        assert rc("3") == 3  # a failed run keeps its code
        assert rc("exit") == 5  # exit() called inside main, abort from an atexit handler
        assert rc("abort") == -6  # an abort while the program runs is untouched


# Stand-ins: Intel's runtime (named libigdrcl like the real one) whose release aborts, another library that aborts,
# libavformat whose av_write_trailer the segment muxer also calls for itself (mux_segment), and a transcoder.
CL = r"""
#include <stdlib.h>
void cl_release(void) { abort(); }
"""
OTHER = r"""
#include <stdlib.h>
void other_release(void) { abort(); }
"""
AVF = r"""
int av_write_trailer(void *s) { (void)s; return 0; }
int mux_segment(void) { return av_write_trailer(0); }
"""
XCODE = r"""
#include <string.h>
int av_write_trailer(void *s);
int mux_segment(void);
void cl_release(void);
void other_release(void);
int main(int argc, char **argv) {
  if (!strcmp(argv[1], "muxer-only")) mux_segment(); else { mux_segment(); av_write_trailer(0); }
  if (!strcmp(argv[1], "other")) other_release();
  cl_release();
  return 7;
}
"""


@pytest.mark.skipif(not CC, reason="no C compiler")
def test_an_intel_runtime_abort_after_the_programs_own_trailer_exits_0():
    with tempfile.TemporaryDirectory() as d:
        def cc(*args):
            subprocess.run([CC, *args], check=True, capture_output=True, cwd=d)
        for name, text in (("cl.c", CL), ("other.c", OTHER), ("avf.c", AVF), ("x.c", XCODE)):
            with open(os.path.join(d, name), "w") as f:
                f.write(text)
        cc("-O2", "-shared", "-fPIC", "-nostdlib", "-fno-stack-protector", "-o", "guard.so", SRC)
        cc("-shared", "-fPIC", "-o", "libigdrcl.so", "cl.c")
        cc("-shared", "-fPIC", "-o", "libother.so", "other.c")
        cc("-shared", "-fPIC", "-o", "libfakeavf.so", "avf.c")
        cc("-o", "x", "x.c", "-L.", "-l:libigdrcl.so", "-lother", "-lfakeavf", "-Wl,-rpath," + d)
        env = {k: v for k, v in os.environ.items() if k != "LD_PRELOAD"}
        g = {**env, "LD_PRELOAD": os.path.join(d, "guard.so")}
        x = os.path.join(d, "x")
        assert subprocess.run([x, "end"], env=env).returncode == -6  # without the guard: Intel's abort
        assert subprocess.run([x, "end"], env=g).returncode == 0  # output finished: a clean exit
        assert subprocess.run([x, "muxer-only"], env=g).returncode == -6  # a muxer's trailer is not the end
        assert subprocess.run([x, "other"], env=g).returncode == -6  # another library's abort stays an abort


# A demuxer stand-in: libavformat's av_read_frame returns AVERROR(EIO) from its third packet on (what a failed read of an
# offloaded input comes back as; end of file is AVERROR_EOF, -541478725), and a reader that, like ffmpeg, ends the input
# at an error and exits with the code given.
DEMUX = r"""
int av_read_frame(void *s, void *p) { static int n; (void)s; (void)p; return ++n < 3 ? 0 : -5; }
"""
READER = r"""
#include <stdlib.h>
int av_read_frame(void *, void *);
int main(int argc, char **argv) {
  while (av_read_frame(0, 0) >= 0) {}
  if (argc > 2) exit(atoi(argv[2]));
  return atoi(argv[1]);
}
"""


@pytest.mark.skipif(not CC, reason="no C compiler")
def test_a_demuxer_read_error_turns_exit_0_into_74_when_watched():
    with tempfile.TemporaryDirectory() as d:
        def cc(*args):
            subprocess.run([CC, *args], check=True, capture_output=True, cwd=d)
        for name, text in (("demux.c", DEMUX), ("r.c", READER)):
            with open(os.path.join(d, name), "w") as f:
                f.write(text)
        cc("-O2", "-shared", "-fPIC", "-nostdlib", "-fno-stack-protector", "-o", "guard.so", SRC)
        cc("-shared", "-fPIC", "-o", "libdemux.so", "demux.c")
        cc("-o", "r", "r.c", "-L.", "-ldemux", "-Wl,-rpath," + d)
        env = {k: v for k, v in os.environ.items() if k not in ("LD_PRELOAD", "PLEX_READ_GUARD")}

        def rc(*args, watch=True, guard=True):
            e = {**env, **({"LD_PRELOAD": f"{d}/guard.so"} if guard else {}), **({"PLEX_READ_GUARD": f"{d}/marker"} if watch else {})}
            return subprocess.run([f"{d}/r", *args], env=e).returncode
        assert rc("0", guard=False) == 0  # without the guard: a cut-short run looks finished
        assert rc("3") == 3 and not os.path.exists(f"{d}/marker")  # another code stays, no marker
        assert rc("0") == 74  # return 0 from main
        assert os.path.exists(f"{d}/marker")  # left for the wrapper's software-retry refusal
        os.remove(f"{d}/marker")
        assert rc("0", "0") == 74  # exit(0)
        assert rc("0", watch=False) == 0  # PLEX_READ_GUARD not set (unlisted input): nothing is watched


# A transcoder stand-in that has called through the guard once (its pointer to the real av_write_trailer is saved), waits
# while the init script replaces the guard, then calls through it again: the last trailer of a viewer's session.
WAITER = r"""
#include <stdio.h>
int av_write_trailer(void *s);
int main(void) {
  char b[8];
  av_write_trailer(0);
  puts("ready");
  fflush(stdout);
  if (!fgets(b, sizeof b, stdin)) return 9;
  return av_write_trailer(0) == 0 ? 7 : 8;
}
"""
WRAP_SH = os.path.join(os.path.dirname(SRC), "plex-transcoder-wrap.sh")


@pytest.mark.skipif(not CC, reason="no C compiler")
def test_replacing_the_guard_keeps_running_transcoders_alive():
    """Every deploy re-runs the init script inside the running Plex, which puts the new guard next to the transcoder.
    Copied over the old file, it truncated a library that running transcoders had loaded; that reset their copy of its
    data, and the next av_write_trailer called a garbage pointer (a viewer's session, 12-19 00:10). By rename they keep
    the old file."""
    line = [x for x in open(WRAP_SH).read().splitlines() if x.startswith("if [ -r /config/plex-exit-guard.so ]")]
    assert len(line) == 1
    with tempfile.TemporaryDirectory() as d:
        def cc(*args):
            subprocess.run([CC, *args], check=True, capture_output=True, cwd=d)
        for name, text in (("avf.c", AVF), ("w.c", WAITER)):
            with open(os.path.join(d, name), "w") as f:
                f.write(text)
        os.makedirs(os.path.join(d, "config"))
        os.makedirs(os.path.join(d, "lib"))
        cc("-O2", "-shared", "-fPIC", "-nostdlib", "-fno-stack-protector", "-o", "config/plex-exit-guard.so", SRC)
        cc("-shared", "-fPIC", "-o", "libfakeavf.so", "avf.c")
        cc("-o", "w", "w.c", "-L.", "-lfakeavf", "-Wl,-rpath," + d)
        T = os.path.join(d, "lib", "Plex Transcoder")
        init = ["sh", "-c", 'T="$1"; ' + line[0].replace("/config/", d + "/config/"), "sh", T]
        subprocess.run(init, check=True)  # first start: the guard is put in place
        guard = os.path.join(d, "lib", "plex-exit-guard.so")
        env = {**{k: v for k, v in os.environ.items() if k != "LD_PRELOAD"}, "LD_PRELOAD": guard}
        p = subprocess.Popen([os.path.join(d, "w")], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        assert p.stdout.readline().strip() == "ready"
        subprocess.run(init, check=True)  # a deploy while the transcode runs
        p.stdin.write("\n")
        p.stdin.close()
        assert p.wait(timeout=30) == 7
        assert not [n for n in os.listdir(os.path.join(d, "lib")) if n.endswith(".tmp")]


if __name__ == "__main__":
    test_an_abort_after_the_exit_code_is_chosen_keeps_that_code()
    test_an_intel_runtime_abort_after_the_programs_own_trailer_exits_0()
    test_a_demuxer_read_error_turns_exit_0_into_74_when_watched()
    test_replacing_the_guard_keeps_running_transcoders_alive()
    print("ok")
