/* plex-pool-keep: preloaded into Plex's transcoder by the wrapper (plex-transcoder-wrap.sh) for files whose HEVC changes its
 * SPS mid-stream: a stretch rebuilt with Quick Sync has its own SPS (Intel's encoder cannot write an x265 original's, job 2269).
 * At the new SPS the decoder drops its VAAPI frame pool and sets up another; ffmpeg then rebuilds its filter chain, and with the
 * frames on the GPU that fails (rc 218 "Error reinitializing filters", lab 1672), so the wrapper had such files decoded on the CPU.
 * Here the decoder's later pool is swapped for its first when that one fits (same device and formats, pictures no larger, no
 * more surfaces): ffmpeg sees the same pool and keeps its chain, and the VAAPI decoder sets up its new context over the same
 * surfaces. Anything else is passed through untouched.
 * libavcodec reaches av_hwframe_ctx_init in libavutil through the dynamic linker, so this preloaded definition sees the call.
 * The decoder's call is told by its call site: the first VAAPI pool with preallocated surfaces that libavcodec sets up is the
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
#include <stdlib.h>
#include <unistd.h>

/* AVBufferRef's first two fields (the same in every libavutil) and AVHWFramesContext from device_ref on */
typedef struct { void *buffer; unsigned char *data; } BufRef;
typedef struct {
  void *device_ref, *device_ctx, *hwctx, *free, *user_opaque, *pool;
  int initial_pool_size, format, sw_format, width, height;
} Frames;

static int logfd = -1, ready, vaapi = -1000, skip = 8, pad, extra;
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

static int has(const char *s, const char *w) {
  for (; s && *s; s++) {
    const char *a = s, *b = w;
    while (*b && *a == *b) { a++; b++; }
    if (!*b) return 1;
  }
  return 0;
}

static Frames *frames(BufRef *r) { return (Frames *)(r->data + skip); }

__attribute__((constructor)) static void init(void) {
  logfd = open("/tmp/plex-pool-keep.log", O_WRONLY | O_APPEND | O_CLOEXEC);
  const char *p = getenv("PLEX_POOL_PAD");
  for (; p && *p >= '0' && *p <= '9' && pad < 4096; p++) pad = pad * 10 + (*p - '0');
  for (p = getenv("PLEX_POOL_EXTRA"); p && *p >= '0' && *p <= '9' && extra < 64; p++) extra = extra * 10 + (*p - '0');
  say("loaded, pid ", getpid());
}

static void setup(void) {
  ready = 1;
  real_init = (int (*)(BufRef *))dlsym(RTLD_NEXT, "av_hwframe_ctx_init");
  buf_ref = (BufRef * (*)(BufRef *)) dlsym(RTLD_DEFAULT, "av_buffer_ref");
  av_free_ = (void (*)(void *))dlsym(RTLD_DEFAULT, "av_free");
  unsigned (*ver)(void) = (unsigned (*)(void))dlsym(RTLD_DEFAULT, "avutil_version");
  int (*pix)(const char *) = (int (*)(const char *))dlsym(RTLD_DEFAULT, "av_get_pix_fmt");
  if (ver) skip = (ver() >> 16) < 59 ? 16 : 8; /* av_class, and before libavutil 59 an internal pointer */
  if (pix) vaapi = pix("vaapi");
  say("libavutil major ", ver ? (long)(ver() >> 16) : -1);
}

int av_hwframe_ctx_init(BufRef *ref) {
  void *site = __builtin_return_address(0);
  if (!ready) setup();
  if (!real_init) return -38; /* AVERROR(ENOSYS): cannot happen with libavutil loaded */
  Frames *f = frames(ref);
  if (!buf_ref || !av_free_ || f->format != vaapi || f->initial_pool_size <= 0) return real_init(ref);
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
