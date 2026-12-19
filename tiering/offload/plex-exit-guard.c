/* plex-exit-guard: preloaded into Plex's transcoder by the wrapper (plex-transcoder-wrap.sh) for OpenCL chains only.
 * Plex's bundled Intel compute runtime (24.52) aborts while the transcoder cleans up (reference_tracked_object.h:134,
 * an OpenCL object released once too often) after a Quick Sync HDR tone-mapped transcode has written everything, and
 * Plex reads the SIGABRT as a failed job and redoes the rest on the CPU (jobs 1979-1985, 12-19).
 * Two layers. Once the transcoder itself has written its output's trailer, OpenCL releases are skipped: the process is
 * about to end and frees everything anyway (the segment muxer's own trailer per segment does not count: only a call
 * from the transcoder's binary). And once main has returned or exit() was called, abort() exits with the code the
 * transcoder chose (a driver destructor at exit). An abort before either is untouched.
 * Test runs only: when /tmp/plex-exit-guard.log exists, what it did is appended there.
 * Built without libc (-nostdlib): its symbols come from the transcoder's own libc (musl or glibc).
 * Build: cc -O2 -shared -fPIC -nostdlib -fno-stack-protector -o plex-exit-guard.so plex-exit-guard.c */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <unistd.h>

static volatile int done, code, ended, skipped;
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

__attribute__((constructor)) static void init(void) {
  logfd = open("/tmp/plex-exit-guard.log", O_WRONLY | O_APPEND | O_CLOEXEC);
  say("loaded, pid ", getpid());
}

void exit(int c) {
  if (!done) { code = c; done = 1; }
  say("exit() with ", c);
  ((void (*)(int))dlsym(RTLD_NEXT, "exit"))(c);
  _exit(c);
}

void abort(void) {
  say(lib_of(__builtin_return_address(0)), 0);
  say("abort() called; after exit: ", done);
  if (done) _exit(code);
  ((void (*)(void))dlsym(RTLD_NEXT, "abort"))();
  _exit(134);
}

static int guard_main(int argc, char **argv, char **envp) {
  int c = real_main(argc, argv, envp);
  code = c; done = 1;
  say("main returned ", c);
  return c;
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
  if (from_exe && r >= 0 && !ended) { ended = 1; say("output finished, OpenCL releases skipped from now; trailer ", r); }
  else if (!from_exe && inner++ < 2) say("a muxer's own trailer (not the end) ", r);
  return r;
}

/* An OpenCL release after the output is finished: skipped (CL_SUCCESS), the process frees it when it ends. */
#define RELEASE(name)                                                                     \
  int name(void *o) {                                                                     \
    static int (*real)(void *);                                                           \
    if (ended) { if (skipped++ < 3) say(#name " skipped, count ", skipped); return 0; }   \
    if (!real) real = (int (*)(void *))dlsym(RTLD_NEXT, #name);                           \
    return real ? real(o) : -30; /* CL_INVALID_VALUE */                                   \
  }
RELEASE(clReleaseContext)
RELEASE(clReleaseCommandQueue)
RELEASE(clReleaseMemObject)
RELEASE(clReleaseKernel)
RELEASE(clReleaseProgram)
RELEASE(clReleaseEvent)
RELEASE(clReleaseDevice)
RELEASE(clReleaseSampler)
