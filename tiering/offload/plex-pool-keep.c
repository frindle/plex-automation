/* plex-pool-keep: preloaded into Plex's transcoder by the wrapper (plex-transcoder-wrap.sh) for files whose HEVC changes its
 * SPS mid-stream: a stretch rebuilt with Quick Sync has its own SPS (Intel's encoder cannot write an x265 original's, job 2269).
 * At the new SPS the decoder drops its VAAPI frame pool and sets up another; ffmpeg then rebuilds its filter chain, and with the
 * frames on the GPU that fails (rc 218 "Error reinitializing filters", lab 1672), so the wrapper had such files decoded on the CPU.
 * Here the decoder's later pool is swapped for its first when that one fits (same device and formats, pictures no larger, no
 * more surfaces): ffmpeg sees the same pool and keeps its chain, and the VAAPI decoder sets up its new context over the same
 * surfaces. Anything else is passed through untouched.
 * libavcodec reaches av_hwframe_ctx_init in libavutil through its GOT. A preloaded definition of the same name did not see
 * the call in Plex's transcoder (labs 2276, 2290: loaded, never called), so the constructor also writes the hook into the
 * GOT slots libavcodec and libavfilter hold for it (dl_iterate_phdr, their JUMP_SLOT and GLOB_DAT relocations).
 * The decoder's call is told by its call site: the first VAAPI pool that libavcodec sets up is the
 * decoder's (ffmpeg opens the encoder later, on the first filtered frame).
 * PLEX_POOL_PAD=N: the first pool's pictures are rounded up to a multiple of N, so a stretch coded a few lines taller still fits
 * (an x265 1080p original codes 1080 lines; Intel's encoder may code 1088). PLEX_POOL_EXTRA=N: N more surfaces in the first pool
 * only, for a stretch whose stream keeps more reference pictures (a VA-API pool never grows, and -extra_hw_frames pads every pool).
 * Test runs only: when /tmp/plex-pool-keep.log exists, what it did is appended there.
 * Built without libc (-nostdlib), as plex-exit-guard.c: its symbols come from the transcoder's own libc and libavutil.
 * Build: cc -O2 -shared -fPIC -nostdlib -fno-stack-protector -o plex-pool-keep.so plex-pool-keep.c */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <link.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <unistd.h>

/* AVBufferRef's first two fields (the same in every libavutil) and AVHWFramesContext from device_ref on */
typedef struct { void *buffer; unsigned char *data; } BufRef;
typedef struct {
  void *device_ref, *device_ctx, *hwctx, *free, *user_opaque, *pool;
  int initial_pool_size, format, sw_format, width, height;
} Frames;

static int logfd = -1, ready, vaapi = -1000, skip = 8, pad, extra, calls;
static void *dec_site;
static BufRef *kept; /* our own reference to the decoder's first pool, held to the end of the process */
static int (*real_init)(BufRef *);
static BufRef *(*buf_ref)(BufRef *);
static void (*av_free_)(void *);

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

static void says(const char *a, const char *b) {
  if (logfd < 0) return;
  const char *e = a;
  while (*e) e++;
  write(logfd, a, e - a);
  for (e = b; e && *e; e++) {}
  if (b) write(logfd, b, e - b);
  write(logfd, "\n", 1);
}

static const char *base(const char *p) {
  const char *b = p;
  for (; p && *p; p++)
    if (*p == '/') b = p + 1;
  return b;
}

static int same(const char *a, const char *b) {
  while (*a && *a == *b) { a++; b++; }
  return *a == *b;
}

static int has(const char *s, const char *w) {
  for (; s && *s; s++) {
    const char *a = s, *b = w;
    while (*b && *a == *b) { a++; b++; }
    if (!*b) return 1;
  }
  return 0;
}

static Frames *frames(BufRef *r) { return (Frames *)(r->data + skip); }

static void setup(void) {
  ready = 1;
  if (!real_init) real_init = (int (*)(BufRef *))dlsym(RTLD_NEXT, "av_hwframe_ctx_init");
  buf_ref = (BufRef * (*)(BufRef *)) dlsym(RTLD_DEFAULT, "av_buffer_ref");
  av_free_ = (void (*)(void *))dlsym(RTLD_DEFAULT, "av_free");
  unsigned (*ver)(void) = (unsigned (*)(void))dlsym(RTLD_DEFAULT, "avutil_version");
  int (*pix)(const char *) = (int (*)(const char *))dlsym(RTLD_DEFAULT, "av_get_pix_fmt");
  if (ver) skip = (ver() >> 16) < 59 ? 16 : 8; /* av_class, and before libavutil 59 an internal pointer */
  if (pix) vaapi = pix("vaapi");
  say("libavutil major ", ver ? (long)(ver() >> 16) : -1);
}

static inline int keep(BufRef *ref, void *site) {
  if (!ready) setup();
  if (!real_init) return -38; /* AVERROR(ENOSYS): cannot happen with libavutil loaded */
  Frames *f = frames(ref);
  if (logfd >= 0 && calls++ < 24) {  /* every call, so a run shows what the decoder asked for even when nothing is done */
    Dl_info c;
    says("call from ", dladdr(site, &c) ? base(c.dli_fname) : "?");
    say("  format ", f->format);
    say("  vaapi is ", vaapi);
    say("  sw_format ", f->sw_format);
    say("  width ", f->width);
    say("  height ", f->height);
    say("  surfaces ", f->initial_pool_size);
  }
  /* surfaces 0 is a pool that grows on demand (newer drivers); it is kept the same way */
  if (!buf_ref || !av_free_ || f->format != vaapi || f->initial_pool_size < 0) return real_init(ref);
  if (!dec_site) {
    Dl_info d;
    if (!dladdr(site, &d) || !has(d.dli_fname, "libavcodec")) return real_init(ref);
    dec_site = site;
    if (pad > 1) {
      f->width = (f->width + pad - 1) / pad * pad;
      f->height = (f->height + pad - 1) / pad * pad;
    }
    f->initial_pool_size += extra;
    int r = real_init(ref);
    if (r >= 0) kept = buf_ref(ref);
    say("decoder pool set up, width ", f->width);
    say("  height ", f->height);
    say("  surfaces ", f->initial_pool_size);
    say("  result ", r);
    return r;
  }
  if (site != dec_site || !kept) return real_init(ref);
  Frames *k = frames(kept);
  if (f->device_ctx != k->device_ctx || f->sw_format != k->sw_format || f->width > k->width || f->height > k->height ||
      f->initial_pool_size > k->initial_pool_size) {
    say("new decoder pool does not fit the first, a new one is set up; width ", f->width);
    say("  height ", f->height);
    say("  surfaces ", f->initial_pool_size);
    return real_init(ref);
  }
  BufRef *o = buf_ref(kept);
  if (!o) return real_init(ref);
  /* the caller's reference takes o's. shortcut: the new pool, never set up, is not freed (a few hundred bytes and a device
   * reference per SPS change, gone when the transcoder exits); free it if one process ever sees many changes */
  ref->buffer = o->buffer;
  ref->data = o->data;
  av_free_(o);
  say("new SPS: the decoder keeps its first pool, height ", f->height);
  return 0;
}

static int patch(struct dl_phdr_info *i, size_t sz, void *u);

__attribute__((constructor)) static void init(void) {
  logfd = open("/tmp/plex-pool-keep.log", O_WRONLY | O_APPEND | O_CLOEXEC);
  const char *p = getenv("PLEX_POOL_PAD");
  for (; p && *p >= '0' && *p <= '9' && pad < 4096; p++) pad = pad * 10 + (*p - '0');
  for (p = getenv("PLEX_POOL_EXTRA"); p && *p >= '0' && *p <= '9' && extra < 64; p++) extra = extra * 10 + (*p - '0');
  char exe[256];
  long n = readlink("/proc/self/exe", exe, sizeof exe - 1);
  exe[n > 0 ? n : 0] = 0;
  say("loaded, pid ", getpid());
  says("  exe ", base(exe));
  if (dlsym(RTLD_DEFAULT, "avcodec_version")) dl_iterate_phdr(patch, 0);
}

int av_hwframe_ctx_init(BufRef *ref) { return keep(ref, __builtin_return_address(0)); }

static int __attribute__((noinline)) hooked(BufRef *ref) { return keep(ref, __builtin_return_address(0)); }

/* glibc stores the dynamic section's addresses relocated, musl as linked */
#define AT(i, v) ((void *)((ElfW(Addr))(v) < (i)->dlpi_addr ? (i)->dlpi_addr + (ElfW(Addr))(v) : (ElfW(Addr))(v)))

static int patch(struct dl_phdr_info *i, size_t sz, void *u) {
  (void)sz; (void)u;
  if (!has(i->dlpi_name, "libavcodec") && !has(i->dlpi_name, "libavfilter")) return 0;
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
      if ((ty != R_X86_64_JUMP_SLOT && ty != R_X86_64_GLOB_DAT) || !si || !same(str + sym[si].st_name, "av_hwframe_ctx_init")) continue;
      void **slot = (void **)(i->dlpi_addr + r->r_offset);
      Dl_info w;
      says("  GOT slot in ", base(i->dlpi_name));
      says("    pointed into ", dladdr(*slot, &w) ? base(w.dli_fname) : "?");
      if (*slot == (void *)hooked) continue;
      if (*slot != (void *)av_hwframe_ctx_init && !real_init) real_init = (int (*)(BufRef *))*slot;
      /* shortcut: 4 KiB pages (x86_64); the page stays writable (RELRO is only a guard against stray writes) */
      if (mprotect((void *)((ElfW(Addr))slot & ~(ElfW(Addr))4095), 4096, PROT_READ | PROT_WRITE)) { say("    mprotect failed ", -1); continue; }
      *slot = (void *)hooked;
      say("    hooked, slot type ", ty);
    }
  return 0;
}
