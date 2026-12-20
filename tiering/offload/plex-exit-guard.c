/* plex-exit-guard: preloaded into Plex's transcoder by the wrapper (plex-transcoder-wrap.sh) for OpenCL chains only.
 * Plex's bundled Intel compute runtime (24.52) aborts while the transcoder cleans up (reference_tracked_object.h:134,
 * an OpenCL object released once too often) after a Quick Sync HDR tone-mapped transcode has written everything, and
 * Plex reads the SIGABRT as a failed job and redoes the rest on the CPU (jobs 1979-1985, 12-19).
 * Plex's libavutil loads Intel's runtime (libigdrcl.so, from Plex's Drivers folder) with dlopen and calls it through
 * pointers, so its OpenCL calls cannot be interposed (job 1986). Two rules instead. Once the transcoder itself has
 * written its output's trailer (av_write_trailer returned >= 0 to a call from the transcoder's binary; the segment
 * muxer's own per-segment trailers do not count), an abort() called from Intel's runtime exits 0: the output is
 * complete and flushed. And once main has returned or exit() was called, abort() exits with the code the transcoder
 * chose (a driver destructor at exit). Any other abort is untouched.
 * Read errors (EIO) on an offloaded input: with PLEX_READ_GUARD set by the wrapper (the listed -i paths, one per line), a
 * read/pread/readv that fails with EIO on an fd that is one of those files is remembered, and an exit code 0 then
 * becomes 74 (EX_IOERR). ffmpeg's demuxer ends the input at a read error other than EAGAIN as if the file had ended and
 * exits 0, so Plex took a cut-short conversion for a finished one (smoke 2349: 893 s of 4287 s kept as available). Other
 * exit codes stay. No -xerror: that stops at any damaged frame.
 * Test runs only: when /tmp/plex-exit-guard.log exists, what it did is appended there.
 * Built without libc (-nostdlib): its symbols come from the transcoder's own libc (musl or glibc).
 * Build: cc -O2 -shared -fPIC -nostdlib -fno-stack-protector -o plex-exit-guard.so plex-exit-guard.c */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <sys/uio.h>
#include <unistd.h>

static volatile int done, code, ended, ioerr;
static int logfd = -1;
static int (*real_main)(int, char **, char **);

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

static const char *lib_of(void *addr) {
  Dl_info d;
  return addr && dladdr(addr, &d) && d.dli_fname ? d.dli_fname : "?";
}

static int intel_runtime(const char *path) {  /* basename starts with libigdrcl */
  const char *b = path, *w = "libigdrcl";
  for (const char *c = path; *c; c++) if (*c == '/') b = c + 1;
  while (*w && *b == *w) { b++; w++; }
  return !*w;
}

__attribute__((constructor)) static void init(void) {
  logfd = open("/tmp/plex-exit-guard.log", O_WRONLY | O_APPEND | O_CLOEXEC);
  say("loaded, pid ", getpid());
}

static int final(int c) {
  if (c == 0 && ioerr) { say("read error on an offloaded input: exit ", 74); return 74; }
  return c;
}

void exit(int c) {
  c = final(c);
  if (!done) { code = c; done = 1; }
  say("exit() with ", c);
  ((void (*)(int))dlsym(RTLD_NEXT, "exit"))(c);
  _exit(c);
}

void abort(void) {
  const char *by = lib_of(__builtin_return_address(0));
  say(by, 0);
  say("abort() called; after exit: ", done);
  if (done) _exit(code);
  if (ended && intel_runtime(by)) { say("Intel runtime abort after the output was finished: exit ", 0); _exit(0); }
  ((void (*)(void))dlsym(RTLD_NEXT, "abort"))();
  _exit(134);
}

static int guard_main(int argc, char **argv, char **envp) {
  int c = final(real_main(argc, argv, envp));
  code = c; done = 1;
  say("main returned ", c);
  return c;
}

/* an EIO on fd that is one of the PLEX_READ_GUARD paths (newline separated) is remembered; errno is kept */
static void note_eio(int fd) {
  const char *g = getenv("PLEX_READ_GUARD");
  char p[32] = "/proc/self/fd/", t[4096];
  int e = errno, i = 14, n;
  if (ioerr || !g || !*g) return;
  char d[12];
  int k = 0;
  do { d[k++] = (char)('0' + fd % 10); fd /= 10; } while (fd);
  while (k) p[i++] = d[--k];
  p[i] = 0;
  n = (int)readlink(p, t, sizeof t - 1);
  for (const char *l = g; n > 0 && *l;) {
    int m = 0;
    while (l[m] && l[m] != '\n') m++;
    if (m == n) {
      int j = 0;
      while (j < m && l[j] == t[j]) j++;
      if (j == m) { ioerr = 1; say("EIO on an offloaded input; path length ", n); break; }
    }
    l += m + (l[m] ? 1 : 0);
  }
  errno = e;
}

#define GUARD_READ(ret, name, decl, args)                          \
  ret name decl {                                                  \
    static ret (*real) decl;                                       \
    if (!real) real = (ret(*) decl)dlsym(RTLD_NEXT, #name);        \
    ret r = real args;                                             \
    if (r < 0 && errno == EIO) note_eio(fd);                       \
    return r;                                                      \
  }
GUARD_READ(ssize_t, read, (int fd, void *b, size_t n), (fd, b, n))
GUARD_READ(ssize_t, pread, (int fd, void *b, size_t n, off_t o), (fd, b, n, o))
#ifndef pread64  /* musl may make pread64 a macro for pread; long: the 64-bit offset without off64_t */
GUARD_READ(ssize_t, pread64, (int fd, void *b, size_t n, long o), (fd, b, n, o))
#endif
GUARD_READ(ssize_t, readv, (int fd, const struct iovec *v, int c), (fd, v, c))

/* glibc passes 7 arguments, musl 6: forwarding 7 is harmless on x86_64 and aarch64 (the 7th is ignored) */
typedef int (*start_fn)(int (*)(int, char **, char **), int, char **, void (*)(void), void (*)(void), void (*)(void),
                        void *);
int __libc_start_main(int (*m)(int, char **, char **), int argc, char **argv, void (*a)(void), void (*b)(void),
                      void (*c)(void), void *d) {
  real_main = m;
  say("main hooked ", argc);
  return ((start_fn)dlsym(RTLD_NEXT, "__libc_start_main"))(guard_main, argc, argv, a, b, c, d);
}

int av_write_trailer(void *s) {
  static int (*real)(void *);
  static int inner;
  Dl_info me, by;
  if (!real) real = (int (*)(void *))dlsym(RTLD_NEXT, "av_write_trailer");
  int r = real ? real(s) : -1;
  int from_exe = real_main && dladdr((void *)real_main, &me) && dladdr(__builtin_return_address(0), &by) &&
                 me.dli_fbase == by.dli_fbase;
  if (from_exe && r >= 0 && !ended) { ended = 1; say("output finished; trailer ", r); }
  else if (!from_exe && inner++ < 2) say("a muxer's own trailer (not the end) ", r);
  return r;
}
