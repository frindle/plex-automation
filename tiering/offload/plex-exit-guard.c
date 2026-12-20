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
 * Read errors: with PLEX_READ_GUARD (a marker file path) set by the wrapper (for listed, offloaded inputs only), an av_read_frame that returns
 * AVERROR(EIO) is remembered and an exit code 0 then becomes 74 (EX_IOERR) and the marker file is touched (the wrapper then refuses a CPU rerun). A read that fails with EIO (tierfs over a
 * stretch it cannot rebuild) comes back from the demuxer that way, and ffmpeg ends that input as if the file had ended
 * and exits 0, so Plex took a cut-short conversion for a finished one (smoke 2349: 893 s of 4287 s kept as available).
 * Other exit codes stay. Not -xerror: that stops at any damaged frame. (Hooking libc's read does not work: Plex's
 * transcoder never calls the preloaded read/open; its libavformat symbols are interposable.)
 * Test runs only: when /tmp/plex-exit-guard.log exists, what it did is appended there.
 * Built without libc (-nostdlib): its symbols come from the transcoder's own libc (musl or glibc).
 * Build: cc -O2 -shared -fPIC -nostdlib -fno-stack-protector -o plex-exit-guard.so plex-exit-guard.c */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <unistd.h>

static volatile int done, code, ended, ioerr;
static const char *watch;  /* PLEX_READ_GUARD: the marker file to leave when a read error ends the run */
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
  watch = getenv("PLEX_READ_GUARD");
  if (watch && !*watch) watch = 0;
  say("loaded, pid ", getpid());
}

static int final(int c) {
  if (c == 0 && ioerr) {
    int m = open(watch, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0666);  /* the wrapper refuses a software rerun for 10 min */
    if (m >= 0) close(m);
    say("read error on the input: exit ", 74);
    return 74;
  }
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

/* A demuxer read error comes back from av_read_frame as AVERROR(EIO) (-5); end of file is AVERROR_EOF. */
int av_read_frame(void *s, void *pkt) {
  static int (*real)(void *, void *);
  if (!real) real = (int (*)(void *, void *))dlsym(RTLD_NEXT, "av_read_frame");
  int r = real(s, pkt);
  if (r == -EIO && watch && !ioerr) { ioerr = 1; say("read error (EIO) from the demuxer", 0); }
  return r;
}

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
