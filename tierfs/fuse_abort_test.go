package tierfs

import (
	"bufio"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
)

// A FUSE test reads from a mount that its own process serves. If the server
// side stops answering, the reader sits uninterruptibly in the kernel and the
// dead mount can hang other tools. These helpers abort the mount's FUSE
// connection (which fails pending requests with ECONNABORTED) and detach the
// mount. They never touch a connection they cannot show is this mount's own.

// abortedMounts records mountpoints that were taken down on purpose, so cleanup
// does not report the failed unmount that follows as a second error.
var abortedMounts sync.Map

// fuseConnID returns the FUSE connection id for a mount's st_dev: the minor
// number of the device, decoded the way glibc's minor() does on Linux.
func fuseConnID(dev uint64) uint64 {
	return (dev & 0xff) | ((dev >> 12) & 0xffffff00)
}

// parseMountInfo finds mnt in /proc/self/mountinfo content and returns its
// device (major, minor) and filesystem type. It reads text only, so it cannot
// hang on a dead FUSE mount.
func parseMountInfo(info, mnt string) (major, minor uint64, fstype string, ok bool) {
	sc := bufio.NewScanner(strings.NewReader(info))
	for sc.Scan() {
		f := strings.Fields(sc.Text())
		sep := -1
		for i, s := range f {
			if s == "-" {
				sep = i
				break
			}
		}
		if sep < 0 || sep+1 >= len(f) || len(f) < 5 {
			continue
		}
		if strings.ReplaceAll(f[4], `\040`, " ") != mnt {
			continue
		}
		mm := strings.SplitN(f[2], ":", 2)
		if len(mm) != 2 {
			continue
		}
		ma, err1 := strconv.ParseUint(mm[0], 10, 64)
		mi, err2 := strconv.ParseUint(mm[1], 10, 64)
		if err1 != nil || err2 != nil {
			continue
		}
		major, minor, fstype, ok = ma, mi, f[sep+1], true // last entry wins (topmost mount)
	}
	return
}

// mountConnID returns the connection id of the FUSE mount at mnt, from
// mountinfo. ok is false when mnt is not a tierfs mount on an anonymous
// (major 0) device.
func mountConnID(mnt string) (id uint64, ok bool) {
	b, err := os.ReadFile("/proc/self/mountinfo")
	if err != nil {
		return 0, false
	}
	major, minor, fstype, found := parseMountInfo(string(b), mnt)
	if !found || major != 0 || fstype != "fuse.tierfs" {
		return 0, false
	}
	return minor, true
}

func abortPath(id uint64) string {
	return "/sys/fs/fuse/connections/" + strconv.FormatUint(id, 10) + "/abort"
}

// canAbort says whether the abort file for id exists, is owned by this
// (non-root) user and can be opened for writing. It does not write.
func canAbort(id uint64) error {
	if os.Geteuid() == 0 {
		return errors.New("running as root")
	}
	var st syscall.Stat_t
	if err := syscall.Stat(abortPath(id), &st); err != nil {
		return err
	}
	if int(st.Uid) != os.Geteuid() {
		return fmt.Errorf("owned by uid %d", st.Uid)
	}
	f, err := os.OpenFile(abortPath(id), os.O_WRONLY, 0)
	if err != nil {
		return err
	}
	return f.Close()
}

// abortAndDetach aborts FUSE connection id and lazily unmounts mnt. The abort
// happens only if mnt is still listed as a tierfs mount on device 0:id and the
// abort file is this user's; otherwise it only unmounts. It returns what it
// did and whether a mount is still listed afterwards.
func abortAndDetach(mnt string, id uint64, haveID bool) (did string, leftBehind bool) {
	var out []string
	aborted := false
	if cur, ok := mountConnID(mnt); !haveID || !ok || cur != id {
		out = append(out, "not aborting (mount id unknown or changed)")
	} else if err := canAbort(id); err != nil {
		out = append(out, fmt.Sprintf("not aborting connection %d: %v", id, err))
	} else if err := os.WriteFile(abortPath(id), []byte("1"), 0); err != nil {
		out = append(out, fmt.Sprintf("abort connection %d: %v", id, err))
	} else {
		aborted = true
		out = append(out, fmt.Sprintf("aborted connection %d", id))
	}
	bin := "fusermount3"
	if _, err := exec.LookPath(bin); err != nil {
		bin = "fusermount"
	}
	unmounted := false
	if b, err := exec.Command(bin, "-uz", mnt).CombinedOutput(); err != nil {
		out = append(out, fmt.Sprintf("%s -uz: %v %s", bin, err, b))
	} else {
		unmounted = true
		out = append(out, "lazy-unmounted")
	}
	if aborted || unmounted {
		abortedMounts.Store(mnt, true)
	}
	_, left := mountConnID(mnt)
	return fmt.Sprint(out), left
}

// startFuseWatchdog aborts and detaches the mount after d unless the returned
// stop function runs first. stop waits for the watchdog to finish.
func startFuseWatchdog(t *testing.T, mnt string, id uint64, haveID bool, d time.Duration) (stop func()) {
	quit := make(chan struct{})
	done := make(chan struct{})
	go func() {
		defer close(done)
		select {
		case <-quit:
		case <-time.After(d):
			did, left := abortAndDetach(mnt, id, haveID)
			t.Logf("fuse watchdog fired after %v: %s", d, did)
			if left {
				t.Errorf("fuse mount %s is still listed after the watchdog", mnt)
			}
		}
	}()
	return func() {
		select {
		case <-quit:
		default:
			close(quit)
		}
		<-done
	}
}

// watchdogDelay is how long a test may run before the watchdog fires: its
// deadline minus 30 s, or 5 min when there is none. With under about 45 s
// left it reports false, so a healthy mount is not aborted under a short
// -timeout.
func watchdogDelay(t *testing.T) (time.Duration, bool) {
	if dl, ok := t.Deadline(); ok {
		rem := time.Until(dl)
		if rem < 45*time.Second {
			t.Logf("fuse watchdog off: only %v until the test deadline", rem.Round(time.Second))
			return 0, false
		}
		return rem - 30*time.Second, true
	}
	return 5 * time.Minute, true
}

func TestFuseConnID(t *testing.T) {
	cases := []struct{ dev, want uint64 }{
		{0x2c, 0x2c},      // major 0, minor 44
		{0x10002c, 0x12c}, // major 0, minor 300 (high minor bits sit at bit 20)
		{0x2b, 43},        // small minor
		{0x0000_0000_0000_0000, 0},
		{0xabc_00, 0},              // major only
		{(0x12 << 8) | 0x34, 0x34}, // major 0x12, minor 0x34
		{1<<44 | 0x7, 0x7},         // high major bits are not part of the minor
	}
	for _, c := range cases {
		if got := fuseConnID(c.dev); got != c.want {
			t.Errorf("fuseConnID(%#x) = %#x, want %#x", c.dev, got, c.want)
		}
	}
}

func TestParseMountInfo(t *testing.T) {
	info := "36 25 0:44 / /tmp/a\\040b/mnt rw,nosuid - fuse.tierfs tierfs rw\n" +
		"37 25 8:1 / /tmp/other rw - ext4 /dev/sda1 rw\n"
	ma, mi, ft, ok := parseMountInfo(info, "/tmp/a b/mnt")
	if !ok || ma != 0 || mi != 44 || ft != "fuse.tierfs" {
		t.Errorf("got %d:%d %q %v", ma, mi, ft, ok)
	}
	if _, _, _, ok := parseMountInfo(info, "/tmp/none"); ok {
		t.Error("found a mount that is not listed")
	}
}

func TestFuseWatchdogFreesReader(t *testing.T) {
	// The remote never answers, so a read of unfetched data blocks in the
	// kernel waiting on the server. The watchdog must free it with
	// ECONNABORTED, long before the remote Window could turn it into EIO.
	release := make(chan struct{})
	hang := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-release:
		case <-r.Context().Done():
		}
	}))
	t.Cleanup(hang.Close) // runs last, after release is closed
	e := startFuse(t, func(c *Config) {
		c.Remote.Base = hang.URL
		c.Remote.Window = 60 * time.Second
	})
	t.Cleanup(func() { close(release) }) // runs before startFuse's cleanup

	mnt := e.srv.cfg.Mount
	id, ok := mountConnID(mnt)
	if !ok {
		t.Skip("mount not found in mountinfo as a tierfs mount")
	}
	if err := canAbort(id); err != nil {
		t.Skipf("cannot abort connection %d here: %v", id, err)
	}
	stop := startFuseWatchdog(t, mnt, id, true, 2*time.Second)
	defer stop()

	res := make(chan error, 1)
	start := time.Now()
	go func() {
		f, err := os.Open(e.path)
		if err != nil {
			res <- err
			return
		}
		defer f.Close()
		// Well inside the hole between the stub head and tail.
		_, err = f.ReadAt(make([]byte, 1<<20), e.m.Size/2)
		res <- err
	}()
	select {
	case err := <-res:
		if !errors.Is(err, syscall.ECONNABORTED) {
			t.Fatalf("read returned %v after %v, want ECONNABORTED", err, time.Since(start))
		}
		if d := time.Since(start); d > 20*time.Second {
			t.Errorf("reader freed only after %v", d)
		}
	case <-time.After(20 * time.Second):
		t.Fatal("reader still blocked 20s after the watchdog should have fired")
	}
}
