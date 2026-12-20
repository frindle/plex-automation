"""plex-hdr-meta.so (tiering/offload/plex-hdr-meta.c): libavfilter's call to av_frame_get_side_data is hooked. A frame
without mastering-display data gets the last data seen, or HDR10 defaults (1000 nits); real data and every other side
data type pass through. PLEX_HDR_PEAK=N makes every mastering request return an N nits peak; PLEX_HDR_CLL=N[,F] makes
every content light level request return MaxCLL N, MaxFALL F (N/4 if left out). Stand-ins: libavutil (types by name: mastering 7, content light level 9), libavfilter.so.9 calling it
through the PLT and through the GOT only (-fno-plt: GLOB_DAT), and a program that queries fake frames."""
import os
import shutil
import subprocess

import pytest

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "plex-hdr-meta.c")
CC = shutil.which("cc") or shutil.which("gcc")
TYPES = r"""
#include <stddef.h>
typedef struct { int num, den; } Q;
typedef struct { Q primaries[3][2], white[2], min_lum, max_lum; int has_primaries, has_luminance; } M;
typedef struct { int type; unsigned char *data; size_t size; void *metadata, *buf; } SD;
typedef struct { SD *sd; int n; } Frame;
"""
AVUTIL = TYPES + r"""
void *av_frame_get_side_data(const void *f, int type) {
  const Frame *fr = f;
  for (int i = 0; i < fr->n; i++) if (fr->sd[i].type == type) return &fr->sd[i];
  return 0;
}
const char *av_frame_side_data_name(int t) {
  return t == 3 ? "Other" : t == 7 ? "Mastering display metadata" : t == 9 ? "Content light level metadata" : 0;
}
"""
AVFILTER = "void *av_frame_get_side_data(const void *, int);\nvoid *filt_get(const void *f, int t) { return av_frame_get_side_data(f, t); }\n"
PROG = TYPES + r"""
#include <stdio.h>
#include <stdlib.h>
void *filt_get(const void *, int);
int main(int argc, char **argv) {
  M other = {.max_lum = {123, 1}, .has_primaries = 1, .has_luminance = 1};
  M real = {.max_lum = {40000000, 10000}, .has_primaries = 1, .has_luminance = 1};  /* 4000 nits */
  unsigned cll[2] = {555, 222};
  SD a[] = {{3, (void *)&other, sizeof other}, {7, (void *)&real, sizeof real}, {9, (void *)&cll, sizeof cll}};
  Frame fa = {a, 3}, fb = {a, 1};  /* A: real data; B: only the type 3 entry */
  for (int i = 1; i < argc; i++) {
    SD *s = filt_get(argv[i][0] == 'A' ? &fa : &fb, atoi(argv[i] + 1));
    if (s && s->type == 9) printf("9 %u,%u\n", ((unsigned *)s->data)[0], ((unsigned *)s->data)[1]);
    else if (s) printf("%d %d/%d\n", s->type, ((M *)s->data)->max_lum.num, ((M *)s->data)->max_lum.den);
    else puts("NULL");
  }
}
"""


@pytest.fixture(scope="module", params=["plt", "got"])
def prog(request, tmp_path_factory):
    d = str(tmp_path_factory.mktemp(request.param))

    def cc(*args):
        subprocess.run([CC, *args], check=True, capture_output=True, cwd=d)
    for name, text in (("avu.c", AVUTIL), ("avf.c", AVFILTER), ("p.c", PROG)):
        with open(os.path.join(d, name), "w") as f:
            f.write(text)
    cc("-O2", "-shared", "-fPIC", "-nostdlib", "-fno-stack-protector", "-o", "shim.so", SRC)  # as the deploy job builds it
    cc("-shared", "-fPIC", "-Wl,-soname,libavutil.so.58", "-o", "libavutil.so.58", "avu.c")
    # -fno-plt: the call goes through a GLOB_DAT slot instead of a JUMP_SLOT one
    cc("-shared", "-fPIC", *(["-fno-plt"] if request.param == "got" else []), "-Wl,-soname,libavfilter.so.9",
       "-o", "libavfilter.so.9", "avf.c", "-L.", "-l:libavutil.so.58", "-Wl,-rpath," + d)
    cc("-o", "prog", "p.c", "-L.", "-l:libavfilter.so.9", "-Wl,-rpath," + d)
    return d


def run(d, *queries, shim=True, peak=None, cll=None):
    env = {k: v for k, v in os.environ.items() if k not in ("LD_PRELOAD", "PLEX_HDR_PEAK", "PLEX_HDR_CLL")}
    if shim:
        env["LD_PRELOAD"] = os.path.join(d, "shim.so")
    if peak:
        env["PLEX_HDR_PEAK"] = peak
    if cll:
        env["PLEX_HDR_CLL"] = cll
    out = subprocess.run([os.path.join(d, "prog"), *queries], env=env, check=True, capture_output=True, text=True)
    return out.stdout.split("\n")[:-1]


@pytest.mark.skipif(not CC, reason="no C compiler")
def test_without_the_shim_a_frame_without_mastering_data_gets_none(prog):
    assert run(prog, "B7", shim=False) == ["NULL"]


@pytest.mark.skipif(not CC, reason="no C compiler")
def test_a_frame_without_mastering_data_gets_defaults_then_the_last_seen(prog):
    assert run(prog, "B7") == ["7 10000000/10000"]  # nothing seen yet: HDR10 defaults, 1000 nits
    assert run(prog, "A7", "B7") == ["7 40000000/10000"] * 2  # real data untouched, then remembered
    assert run(prog, "A3", "A9") == ["3 123/1", "9 555,222"]  # other types, content light level included, untouched


@pytest.mark.skipif(not CC, reason="no C compiler")
def test_peak_overrides_every_frame(prog):
    assert run(prog, "A7", "B7", "A9", "A3", peak="300") == ["7 3000000/10000"] * 2 + ["9 555,222", "3 123/1"]


@pytest.mark.skipif(not CC, reason="no C compiler")
def test_content_light_level_given_to_every_frame(prog):
    assert run(prog, "A9", "B9", "A7", cll="400") == ["9 400,100"] * 2 + ["7 40000000/10000"]
    assert run(prog, "B9", "A3", cll="1000,300") == ["9 1000,300", "3 123/1"]
