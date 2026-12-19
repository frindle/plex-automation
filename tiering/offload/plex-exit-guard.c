/* plex-exit-guard: preloaded into Plex's transcoder by the wrapper (plex-transcoder-wrap.sh) for OpenCL chains only.
 * Plex's bundled Intel compute runtime (24.52) aborts while the process tears down (reference_tracked_object.h:134)
 * after a Quick Sync HDR tone-mapped transcode has written everything, and Plex reads the SIGABRT as a failed job and
 * redoes the rest on the CPU (jobs 1979-1981, 12-19). Once main has returned or exit() was called, abort() exits with
 * the code the transcoder chose instead. An abort before that is untouched.
 * Built without libc (-nostdlib): its symbols come from the transcoder's own libc (musl or glibc).
 * Build: cc -O2 -shared -fPIC -nostdlib -fno-stack-protector -o plex-exit-guard.so plex-exit-guard.c */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <unistd.h>

static volatile int done, code;
static int (*real_main)(int, char **, char **);

void exit(int c) {
  if (!done) { code = c; done = 1; }
  ((void (*)(int))dlsym(RTLD_NEXT, "exit"))(c);
  _exit(c);
}

void abort(void) {
  if (done) _exit(code);
  ((void (*)(void))dlsym(RTLD_NEXT, "abort"))();
  _exit(134);
}

static int guard_main(int argc, char **argv, char **envp) {
  int c = real_main(argc, argv, envp);
  code = c; done = 1;
  return c;
}

/* glibc passes 7 arguments, musl 6: forwarding 7 is harmless on x86_64 and aarch64 (the 7th is ignored) */
typedef int (*start_fn)(int (*)(int, char **, char **), int, char **, void (*)(void), void (*)(void), void (*)(void),
                        void *);
int __libc_start_main(int (*m)(int, char **, char **), int argc, char **argv, void (*a)(void), void (*b)(void),
                      void (*c)(void), void *d) {
  real_main = m;
  return ((start_fn)dlsym(RTLD_NEXT, "__libc_start_main"))(guard_main, argc, argv, a, b, c, d);
}
