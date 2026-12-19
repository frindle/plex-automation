"""plex-exit-guard.so (tiering/offload/plex-exit-guard.c): an abort() after the program has chosen its exit code (main
returned, or exit() was called) exits with that code; an abort before that stays a SIGABRT. Here the abort comes from a
dlopen()ed library's destructor, as Intel's OpenCL runtime does in Plex's transcoder."""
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


if __name__ == "__main__":
    test_an_abort_after_the_exit_code_is_chosen_keeps_that_code()
    print("ok")
