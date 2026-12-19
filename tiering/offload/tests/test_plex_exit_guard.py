"""plex-exit-guard.so (tiering/offload/plex-exit-guard.c): an abort() after the program has chosen its exit code (main
returned, or exit() was called) exits with that code; an abort before that stays a SIGABRT. Here the abort comes from a
dlopen()ed library's destructor, as Intel's OpenCL runtime does in Plex's transcoder. And once the program itself has
written its output's trailer, OpenCL releases are skipped (Intel's runtime aborts on one released once too often)."""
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


# Stand-ins: libOpenCL whose release aborts the second time (as Intel's runtime does on a double release), libavformat
# whose av_write_trailer the segment muxer also calls for itself (mux_segment), and a transcoder.
CL = r"""
#include <stdlib.h>
static int refs = 1;
int clReleaseContext(void *o) { (void)o; if (--refs < 0) abort(); return 0; }
"""
AVF = r"""
int av_write_trailer(void *s) { (void)s; return 0; }
int mux_segment(void) { return av_write_trailer(0); }
"""
XCODE = r"""
#include <string.h>
int av_write_trailer(void *s);
int mux_segment(void);
int clReleaseContext(void *o);
int main(int argc, char **argv) {
  if (argc > 1 && !strcmp(argv[1], "muxer-only")) mux_segment(); else { mux_segment(); av_write_trailer(0); }
  clReleaseContext(0);
  clReleaseContext(0);  /* once too often */
  return 7;
}
"""


@pytest.mark.skipif(not CC, reason="no C compiler")
def test_opencl_releases_after_the_programs_own_trailer_are_skipped():
    with tempfile.TemporaryDirectory() as d:
        def cc(*args):
            subprocess.run([CC, *args], check=True, capture_output=True, cwd=d)
        for name, text in (("cl.c", CL), ("avf.c", AVF), ("x.c", XCODE)):
            with open(os.path.join(d, name), "w") as f:
                f.write(text)
        cc("-O2", "-shared", "-fPIC", "-nostdlib", "-fno-stack-protector", "-o", "guard.so", SRC)
        cc("-shared", "-fPIC", "-o", "libfakecl.so", "cl.c")
        cc("-shared", "-fPIC", "-o", "libfakeavf.so", "avf.c")
        cc("-o", "x", "x.c", "-L.", "-lfakecl", "-lfakeavf", "-Wl,-rpath," + d)
        env = {k: v for k, v in os.environ.items() if k != "LD_PRELOAD"}
        g = {**env, "LD_PRELOAD": os.path.join(d, "guard.so")}
        x = os.path.join(d, "x")
        assert subprocess.run([x], env=env).returncode == -6  # without the guard: the double release aborts
        assert subprocess.run([x], env=g).returncode == 7  # the transcoder's own code
        assert subprocess.run([x, "muxer-only"], env=g).returncode == -6  # a muxer's trailer is not the end


if __name__ == "__main__":
    test_an_abort_after_the_exit_code_is_chosen_keeps_that_code()
    test_opencl_releases_after_the_programs_own_trailer_are_skipped()
    print("ok")
