package tierfs

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"strconv"
	"sync"
	"syscall"
	"testing"
	"time"
)

// A FUSE test reads from a mount that its own process serves. If the server
// side stops answering, the reader sits uninterruptibly in the kernel and the
// dead mount can hang other tools. These helpers abort the mount's FUSE
// connection (which fails pending requests with ENOTCONN) and detach the mount.

// abortedMounts records mountpoints that were aborted on purpose, so cleanup
// does not report the failed unmount that follows as a second error.
var abortedMounts sync.Map

// fuseConnID returns the FUSE connection id for a mount's st_dev: the minor
// number of the device, decoded the way glibc's minor() does on Linux.
func fuseConnID(dev uint64) uint64 {
	return (dev & 0xff) | ((dev >> 12) & 0xffffff00)
}

// mountConnID reads the mountpoint's st_dev and returns its connection id.
// Call it while the mount still answers.
func mountConnID(mnt string) (uint64, error) {
	var st syscall.Stat_t
	if err := syscall.Stat(mnt, &st); err != nil {
		return 0, err
	}
	return fuseConnID(uint64(st.Dev)), nil
}

// abortAndDetach aborts FUSE connection id (when its control file exists and
// is writable) and lazily unmounts mnt. It returns what it did, for logging.
func abortAndDetach(mnt string, id uint64, haveID bool) string {
	abortedMounts.Store(mnt, true)
	var did []string
	if haveID {
		p := "/sys/fs/fuse/connections/" + strconv.FormatUint(id, 10) + "/abort"
		if err := os.WriteFile(p, []byte("1"), 0o200); err != nil {
			did = append(did, fmt.Sprintf("abort connection %d: %v", id, err))
		} else {
			did = append(did, fmt.Sprintf("aborted connection %d", id))
		}
	} else {
		did = append(did, "no connection id")
	}
	bin := "fusermount3"
	if _, err := exec.LookPath(bin); err != nil {
		bin = "fusermount"
	}
	if out, err := exec.Command(bin, "-uz", mnt).CombinedOutput(); err != nil {
		did = append(did, fmt.Sprintf("%s -uz: %v %s", bin, err, out))
	} else {
		did = append(did, "lazy-unmounted")
	}
	return fmt.Sprint(did)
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
			t.Logf("fuse watchdog fired after %v: %s", d, abortAndDetach(mnt, id, haveID))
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
// deadline minus 30 s, or 5 min when there is none.
func watchdogDelay(t *testing.T) time.Duration {
	d := 5 * time.Minute
	if dl, ok := t.Deadline(); ok {
		d = time.Until(dl) - 30*time.Second
	}
	if d < time.Second {
		d = time.Second
	}
	return d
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

func TestFuseWatchdogFreesReader(t *testing.T) {
	// The remote never answers, so a read of unfetched data blocks in the
	// kernel waiting on the server. The watchdog must free it.
	release := make(chan struct{})
	hang := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-release:
		case <-r.Context().Done():
		}
	}))
	defer hang.Close()
	e := startFuse(t, func(c *Config) { c.Remote.Base = hang.URL })
	t.Cleanup(func() { close(release) }) // runs before startFuse's cleanup

	id, err := mountConnID(e.srv.cfg.Mount)
	if err != nil {
		t.Fatal(err)
	}
	stop := startFuseWatchdog(t, e.srv.cfg.Mount, id, true, 2*time.Second)
	defer stop()

	res := make(chan error, 1)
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
		if err == nil {
			t.Skip("read was served locally; nothing blocked")
		}
		t.Logf("reader freed: %v", err)
	case <-time.After(20 * time.Second):
		t.Fatal("reader still blocked 20s after the watchdog should have fired")
	}
}
