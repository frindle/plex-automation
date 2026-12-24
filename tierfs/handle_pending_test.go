package tierfs

// A stream that reads a pending manifest (a swap linked the new file before its hashes were
// built) has no promote to wait on: the remote is its only copy.

import (
	"bytes"
	"context"
	"syscall"
	"testing"
	"time"

	"github.com/hanwen/go-fuse/v2/fuse"
)

func pendingEnv(t *testing.T) (*wEnv, *handle, int64) {
	t.Helper()
	w := wSetup(t)
	w.s.remote.cfg.Window = 300 * time.Millisecond
	h := w.open(t)
	h.m.Pending = true
	w.rs.failFirst.Store(1 << 40) // the remote answers 503 until a test says otherwise
	return w, h, w.m.HeadLen + 100
}

// A connection gap longer than the remote's own window is waited out, not answered as an error.
func TestHandlePendingStreamOutlastsARemoteGap(t *testing.T) {
	w, h, off := pendingEnv(t)
	time.AfterFunc(time.Second, func() { w.rs.failFirst.Store(0) })
	b, errno := w.readAs(ctxPid(streamPid), h, off, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off:off+4096]) {
		t.Fatalf("errno %v", errno)
	}
}

// Every remote slot taken for longer than the slot wait: waited out the same way, and the event
// that tells of the full slots still goes out.
func TestHandlePendingStreamOutlastsBusySlots(t *testing.T) {
	w, h, off := pendingEnv(t)
	w.rs.failFirst.Store(0)
	r := w.s.remote
	r.cfg.SlotWait = 300 * time.Millisecond
	for i := 0; i < cap(r.sem); i++ {
		r.sem <- struct{}{}
	}
	time.AfterFunc(time.Second, func() {
		for i := 0; i < cap(r.sem); i++ {
			<-r.sem
		}
	})
	b, errno := w.readAs(ctxPid(streamPid), h, off, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off:off+4096]) {
		t.Fatalf("errno %v", errno)
	}
	if n := countEv(readEvents(t, w.events), "slot_timeout"); n != 1 {
		t.Fatalf("slot_timeout events = %d, want 1", n)
	}
}

// The wait has an end: no new try starts after the player wait limit, so the error comes within
// one pause and one remote window of it.
func TestHandlePendingStreamErrorAfterTheWaitLimit(t *testing.T) {
	w, h, off := pendingEnv(t)
	w.s.cfg.WaitTimeout = 3 * time.Second
	t0 := time.Now()
	_, errno := w.readAs(ctxPid(streamPid), h, off, 4096)
	d := time.Since(t0)
	if errno != syscall.EIO {
		t.Fatalf("errno %v, want EIO", errno)
	}
	if limit := w.s.cfg.WaitTimeout + failCooldown + w.s.remote.cfg.Window; d < w.s.cfg.WaitTimeout || d > limit+3*time.Second {
		t.Errorf("the error came after %v, want between %v and %v", d, w.s.cfg.WaitTimeout, limit)
	}
}

// A reader the classifier does not call a stream keeps its one try.
func TestHandlePendingOtherReaderIsNotHeld(t *testing.T) {
	w, h, off := pendingEnv(t)
	t0 := time.Now()
	if _, errno := w.readAs(ctxPid(playerPid), h, off, 4096); errno != syscall.EIO {
		t.Fatalf("errno %v, want EIO", errno)
	}
	if d := time.Since(t0); d > failCooldown {
		t.Errorf("a listed player's read was held %v", d)
	}
}

// A read the kernel interrupts (the player closed or seeked away) ends at once.
func TestHandlePendingStreamCancelledReadEndsAtOnce(t *testing.T) {
	w, h, off := pendingEnv(t)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan syscall.Errno, 1)
	go func() {
		_, errno := w.readAs(fuse.NewContext(ctx, &fuse.Caller{Pid: streamPid}), h, off, 4096)
		done <- errno
	}()
	time.Sleep(time.Second) // past the first window: the read is in its pause between tries
	select {
	case errno := <-done:
		t.Fatalf("the read ended before it was cancelled: %v", errno)
	default:
	}
	cancel()
	select {
	case errno := <-done:
		if errno != syscall.EINTR {
			t.Errorf("errno %v, want EINTR", errno)
		}
	case <-time.After(500 * time.Millisecond):
		t.Fatal("a cancelled read was still held after 500 ms")
	}
}
