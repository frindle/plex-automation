/* plex-hdr-meta: preloaded into Plex's transcoder by the wrapper (plex-transcoder-wrap.sh) when it swaps Plex's OpenCL
 * tone mapping for tonemap_vaapi. OpenCL tone mapping cannot go through a mid-stream SPS change (a stretch rebuilt with
 * Quick Sync): ffmpeg rebuilds the filter chain and Intel's OpenCL runtime aborts (rc 134); a VA-API-only chain is rebuilt
 * cleanly with -autoscale 0 (lab 2287). Plex's tonemap_vaapi refuses a frame without HDR10 mastering-display data ("No
 * mastering display data from input", EINVAL, job 1981), and Plex's decoder leaves it off frames after a seek, and a
 * rebuilt stretch may carry none. So libavfilter's GOT slot for av_frame_get_side_data is pointed here: a request for
 * mastering-display data on a frame without it gets the last data a frame did carry, or HDR10 defaults (BT.2020
 * primaries, D65, 1000 nits peak, 0.005 nits black). Every other call is passed through untouched.
 * PLEX_HDR_PEAK=<nits>: every frame's mastering data is handed over with that peak (lab 2302: Intel's curve ignores it).
 * PLEX_HDR_CLL=<MaxCLL>[,<MaxFALL>]: every frame gets that content light level (MaxFALL defaults to a quarter of MaxCLL);
 * Intel's driver bends its curve by MaxCLL, and with none it assumes 4000 nits, darker than Plex's OpenCL picture.
 * Test runs only: when /tmp/plex-hdr-meta.log exists, what it did is appended there.
 * Built without libc (-nostdlib), as plex-exit-guard.c: its symbols come from the transcoder's own libc and libavutil.
 * Build: cc -O2 -shared -fPIC -nostdlib -fno-stack-protector -o plex-hdr-meta.so plex-hdr-meta.c */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <link.h>
#include <stddef.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <unistd.h>

/* AVFrameSideData and AVMasteringDisplayMetadata as libavutil 58 lays them out */
typedef struct { int num, den; } Q;
typedef struct { Q primaries[3][2], white[2], min_lum, max_lum; int has_primaries, has_luminance; } Mastering;
typedef struct { int type; unsigned char *data; size_t size; void *metadata, *buf; } SideData;
typedef struct { unsigned max_cll, max_fall; } Light;

static int logfd = -1, md_type = -1, cll_type = -1, fakes, reals;
static long peak, cll_seen;
static Light light;
static SideData fake_light = {0, (unsigned char *)&light, sizeof light, 0, 0};
static void *(*real_get)(const void *, int);
static Mastering md = {{{{35400, 50000}, {14600, 50000}}, {{8500, 50000}, {39850, 50000}}, {{6550, 50000}, {2300, 50000}}},
                       {{15635, 50000}, {16450, 50000}}, {50, 10000}, {10000000, 10000}, 1, 1};
static SideData fake = {0, (unsigned char *)&md, sizeof md, 0, 0};

static void say(const char *s, long n) {
  if (logfd < 0) return;
  char b[32];
  int i = sizeof b, neg = n < 0;
  unsigned long u = neg ? -(unsigned long)n : (unsigned long)n;
  const char *e = s;
  while (*e) e++;
  write(logfd, s, e - s);
  b[--i] = '\n';
  do { b[--i] = (char)('0' + u % 10); u /= 10; } while (u && i > 1);
  if (neg) b[--i] = '-';
  write(logfd, b + i, sizeof b - i);
}

static int has(const char *s, const char *w) {
  for (; s && *s; s++) {
    const char *a = s, *b = w;
    while (*b && *a == *b) { a++; b++; }
    if (!*b) return 1;
  }
  return 0;
}

static int same(const char *a, const char *b) {
  while (*a && *a == *b) { a++; b++; }
  return *a == *b;
}

static void *hooked(const void *frame, int type) {
  SideData *sd = real_get(frame, type);
  if (type == cll_type) {
    if (sd && sd->data && sd->size >= sizeof light && cll_seen++ == 0) say("content light level on a frame, MaxCLL: ", ((Light *)sd->data)->max_cll);
    if (!light.max_cll) return sd;
    fake_light.type = cll_type;
    return &fake_light;
  }
  if (type != md_type) return sd;
  if (sd && sd->data && sd->size >= sizeof md) {
    const Mastering *m = (const Mastering *)sd->data;
    if (m->has_primaries && m->has_luminance) {
      md = *m;  /* shortcut: unlocked copy from filter threads; every frame of one stream carries the same values */
      if (peak) md.max_lum = (Q){(int)(peak * 10000), 10000};
      if (reals++ == 0) say("mastering data on a frame, peak nits x10000: ", m->max_lum.den ? (long)m->max_lum.num * 10000 / m->max_lum.den : -1);
    }
    if (!peak) return sd;
  } else if (fakes++ < 3) say(reals ? "a frame without mastering data got the last seen, call " : "a frame without mastering data got HDR10 defaults, call ", fakes);
  fake.type = md_type;
  return &fake;
}

/* glibc stores the dynamic section's addresses relocated, musl as linked */
#define AT(i, v) ((void *)((ElfW(Addr))(v) < (i)->dlpi_addr ? (i)->dlpi_addr + (ElfW(Addr))(v) : (ElfW(Addr))(v)))

static int patch(struct dl_phdr_info *i, size_t sz, void *u) {
  (void)sz; (void)u;
  if (!has(i->dlpi_name, "libavfilter")) return 0;
  ElfW(Dyn) *d = 0;
  for (int k = 0; k < i->dlpi_phnum; k++)
    if (i->dlpi_phdr[k].p_type == PT_DYNAMIC) d = (ElfW(Dyn) *)(i->dlpi_addr + i->dlpi_phdr[k].p_vaddr);
  if (!d) return 0;
  ElfW(Sym) *sym = 0;
  const char *str = 0;
  ElfW(Rela) *rel[2] = {0, 0};
  size_t len[2] = {0, 0};
  for (; d->d_tag != DT_NULL; d++) {
    if (d->d_tag == DT_SYMTAB) sym = AT(i, d->d_un.d_ptr);
    else if (d->d_tag == DT_STRTAB) str = AT(i, d->d_un.d_ptr);
    else if (d->d_tag == DT_JMPREL) rel[0] = AT(i, d->d_un.d_ptr);
    else if (d->d_tag == DT_PLTRELSZ) len[0] = d->d_un.d_val;
    else if (d->d_tag == DT_RELA) rel[1] = AT(i, d->d_un.d_ptr);
    else if (d->d_tag == DT_RELASZ) len[1] = d->d_un.d_val;
  }
  if (!sym || !str) return 0;
  for (int t = 0; t < 2; t++)
    for (size_t k = 0; rel[t] && k < len[t] / sizeof(ElfW(Rela)); k++) {
      ElfW(Rela) *r = rel[t] + k;
      unsigned ty = ELF64_R_TYPE(r->r_info), si = ELF64_R_SYM(r->r_info);
      if ((ty != R_X86_64_JUMP_SLOT && ty != R_X86_64_GLOB_DAT) || !si || !same(str + sym[si].st_name, "av_frame_get_side_data")) continue;
      void **slot = (void **)(i->dlpi_addr + r->r_offset);
      /* shortcut: 4 KiB pages (x86_64); the page stays writable (RELRO is only a guard against stray writes) */
      if (mprotect((void *)((ElfW(Addr))slot & ~(ElfW(Addr))4095), 4096, PROT_READ | PROT_WRITE)) { say("mprotect failed, slot type ", ty); continue; }
      *slot = (void *)hooked;
      say("hooked libavfilter's slot, type ", ty);
    }
  return 0;
}

__attribute__((constructor)) static void init(void) {
  logfd = open("/tmp/plex-hdr-meta.log", O_WRONLY | O_APPEND | O_CLOEXEC);
  say("loaded, pid ", getpid());
  real_get = (void *(*)(const void *, int))dlsym(RTLD_DEFAULT, "av_frame_get_side_data");
  const char *(*name)(int) = (const char *(*)(int))dlsym(RTLD_DEFAULT, "av_frame_side_data_name");
  /* the enum value by its name, in case Plex's libavutil numbers its side data differently */
  for (int t = 0; name && t < 64; t++) {
    const char *n = name(t);
    if (n && same(n, "Mastering display metadata")) md_type = t;
    if (n && same(n, "Content light level metadata")) cll_type = t;
  }
  for (const char *e = getenv("PLEX_HDR_PEAK"); e && *e >= '0' && *e <= '9' && peak < 10000; e++) peak = peak * 10 + (*e - '0');
  if (peak) md.max_lum = (Q){(int)(peak * 10000), 10000};
  const char *e = getenv("PLEX_HDR_CLL");
  for (; e && *e >= '0' && *e <= '9' && light.max_cll < 10000; e++) light.max_cll = light.max_cll * 10 + (*e - '0');
  for (e = e && *e == ',' ? e + 1 : 0; e && *e >= '0' && *e <= '9' && light.max_fall < 10000; e++) light.max_fall = light.max_fall * 10 + (*e - '0');
  if (light.max_cll && !light.max_fall) light.max_fall = light.max_cll / 4;
  say("mastering display side data type ", md_type);
  say("MaxCLL told to tone mapping (0: the frame's own) ", light.max_cll);
  say("peak nits told to tone mapping (0: the frame's own) ", peak);
  if (real_get && md_type >= 0) dl_iterate_phdr(patch, 0);
}

__attribute__((destructor)) static void fini(void) {
  say("frames with mastering data ", reals);
  say("frames given it ", fakes);
}
