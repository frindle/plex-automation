package tierfs

// The runner's terminal marker: a `failed` line it writes into the fill file
// of a row that nothing will fetch (failed by hand, lost, unobtainable), and
// takes out again by rewriting the file when the row can be fetched after
// all. A player read must end at once under the marker, whatever the wait
// timeout, and wait for the promote again once the marker is gone.

import (
	"bytes"
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"
)

func (w *wEnv) fillFile() string { return filepath.Join(w.mdir, w.m.ID+".fill") }

// rewriteFill replaces the fill file the way the runner drops its marker: a
// new file renamed over the old one, so the inode changes.
func (w *wEnv) rewriteFill(t *testing.T, body string) {
	t.Helper()
	tmp := w.fillFile() + ".tmp"
	if err := os.WriteFile(tmp, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(tmp, w.fillFile()); err != nil {
		t.Fatal(err)
	}
}

// The freeze: with the production wait timeout and no fill file when the read
// starts (a row failed before any promote ran), a marker written while the
// player waits ends the read within a few polls, not at the timeout.
func TestWaitMarkerEndsAProductionLengthWait(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.WaitTimeout = 900 * time.Second
	h := w.open(t)
	off := w.m.HeadLen + 4*w.m.ChunkSize
	if _, err := os.Stat(w.fillFile()); !os.IsNotExist(err) {
		t.Fatalf("a fill file exists before the read: %v", err)
	}
	done := make(chan syscall.Errno, 1)
	go func() { _, e := w.readAs(ctxPid(playerPid), h, off, 4096); done <- e }()
	select {
	case e := <-done:
		t.Fatalf("the read ended before the marker: %v", e)
	case <-time.After(300 * time.Millisecond):
	}
	marked := time.Now()
	w.fillLine(t, "failed 0")
	select {
	case e := <-done:
		if e != syscall.EIO {
			t.Fatalf("errno = %v, want EIO", e)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the read still waits 5 s after the marker")
	}
	if el := time.Since(marked); el > 3*time.Second {
		t.Errorf("EIO came %v after the marker", el)
	}
	if w.s.m.WaitTimeouts.Load() != 0 {
		t.Error("the read was counted as a timeout")
	}
	if w.rs.reqCount() != 0 {
		t.Error("remote was used")
	}
}

// A read that starts under the marker never waits: no want goes out (nothing
// would act on it) and the remote is not asked.
func TestWaitMarkerBeforeTheReadIsEIOAtOnce(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.WaitTimeout = 900 * time.Second
	w.fillLine(t, "failed 0")
	h := w.open(t)
	wants := w.s.m.WantEvents.Load()
	start := time.Now()
	_, errno := w.readAs(ctxPid(playerPid), h, w.m.HeadLen+2*w.m.ChunkSize, 4096)
	if errno != syscall.EIO {
		t.Fatalf("errno = %v, want EIO", errno)
	}
	if el := time.Since(start); el > time.Second {
		t.Errorf("EIO took %v", el)
	}
	if n := w.s.m.WantEvents.Load() - wants; n != 0 {
		t.Errorf("%d want(s) sent under the marker", n)
	}
	if w.rs.reqCount() != 0 {
		t.Error("remote was used")
	}
}

// Chunks listed before the marker are still served under it: only a read that
// would wait fails.
func TestWaitMarkerStillServesListedChunks(t *testing.T) {
	w := wSetup(t)
	off := w.m.HeadLen + w.m.ChunkSize
	w.promoteChunk(t, off)
	w.fillLine(t, "failed 0")
	h := w.open(t)
	b, errno := w.readAs(ctxPid(playerPid), h, off+10, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off+10:off+10+4096]) {
		t.Fatalf("listed chunk under the marker: errno %v", errno)
	}
	if _, errno := w.readAs(ctxPid(playerPid), h, off+w.m.ChunkSize, 4096); errno != syscall.EIO {
		t.Fatalf("unlisted chunk: errno = %v, want EIO", errno)
	}
}

// The row is fetchable again (a re-download, a mark undone by hand): the runner
// rewrites the fill file without the marker. The same open handle then waits
// again, and is served once the promote lists the chunk.
func TestWaitMarkerRemovedByRewriteWaitsAgain(t *testing.T) {
	w := wSetup(t)
	w.fillLine(t, "failed 0")
	h := w.open(t)
	off := w.m.HeadLen + 6*w.m.ChunkSize
	if _, errno := w.readAs(ctxPid(playerPid), h, off, 4096); errno != syscall.EIO {
		t.Fatalf("under the marker: errno = %v, want EIO", errno)
	}
	w.rewriteFill(t, "")
	done := make(chan syscall.Errno, 1)
	var got []byte
	go func() {
		b, e := w.readAs(ctxPid(playerPid), h, off+100, 4096)
		got = b
		done <- e
	}()
	select {
	case e := <-done:
		t.Fatalf("the read ended with the marker gone: %v", e)
	case <-time.After(400 * time.Millisecond):
	}
	w.promoteChunk(t, off)
	select {
	case e := <-done:
		if e != 0 || !bytes.Equal(got, w.data[off+100:off+100+4096]) {
			t.Fatalf("after the fill line: errno %v, equal=%v", e, bytes.Equal(got, w.data[off+100:off+100+4096]))
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the read was not served after the fill line")
	}
}
