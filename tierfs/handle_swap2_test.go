package tierfs

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"
)

// rebuildStub does what the promote does to a damaged stub: a new sparse file
// with only the head and tail is renamed over the stub path, and the old fill
// file goes (a new cycle starts a new one).
func (w *wEnv) rebuildStub(t *testing.T) {
	t.Helper()
	tmp := w.m.StubPath + ".new"
	nf, err := os.Create(tmp)
	if err != nil {
		t.Fatal(err)
	}
	nf.Truncate(w.m.Size)
	nf.WriteAt(w.data[:w.m.HeadLen], 0)
	nf.WriteAt(w.data[w.m.Size-w.m.TailLen:], w.m.Size-w.m.TailLen)
	nf.Close()
	if err := os.Rename(tmp, w.m.StubPath); err != nil {
		t.Fatal(err)
	}
	os.Remove(filepath.Join(w.mdir, w.m.ID+".fill"))
}

// A player read a chunk that an earlier promote run listed. The promote is then
// resumed and rebuilds the stub: the chunk is a hole in the new inode. The
// handle's cached fill lines are from the old file; the read must wait for the
// new promote, never return the hole's zeros.
func TestPlayerNeverGetsZerosFromRebuiltStubWithStaleFill(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.WaitTimeout = 300 * time.Millisecond
	h := w.open(t)
	mid := w.m.HeadLen + 3*w.m.ChunkSize
	w.promoteChunk(t, mid)
	if b, errno := w.readAs(ctxPid(playerPid), h, mid, 4096); errno != 0 || !bytes.Equal(b, w.data[mid:mid+4096]) {
		t.Fatalf("first read: %v", errno)
	}
	w.rebuildStub(t) // no new fill line yet
	b, errno := w.readAs(ctxPid(playerPid), h, mid, 4096)
	if errno == 0 {
		t.Fatalf("a hole was served as data (zeros=%v)", bytes.Equal(b, make([]byte, 4096)))
	}
	if errno != syscall.EIO {
		t.Fatalf("errno %v", errno)
	}
	// Once the new promote lists the chunk, the same handle reads the new inode.
	w.promoteChunk(t, mid)
	if b, errno := w.readAs(ctxPid(playerPid), h, mid, 4096); errno != 0 || !bytes.Equal(b, w.data[mid:mid+4096]) {
		t.Fatalf("after the new fill: errno %v", errno)
	}
}

// The same with the fill file present from the start of the rebuild and a
// reader that is already waiting: the wait carries over the swap.
func TestPlayerWaitingAcrossRebuildGetsNewBytes(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	mid := w.m.HeadLen + 3*w.m.ChunkSize
	w.promoteChunk(t, mid)
	w.readAs(ctxPid(playerPid), h, mid, 4096)
	w.rebuildStub(t)
	type res struct {
		b []byte
		e syscall.Errno
	}
	done := make(chan res, 1)
	go func() { b, e := w.readAs(ctxPid(playerPid), h, mid, 4096); done <- res{b, e} }()
	select {
	case r := <-done:
		t.Fatalf("returned %v with the chunk a hole", r.e)
	case <-time.After(300 * time.Millisecond):
	}
	w.promoteChunk(t, mid)
	r := <-done
	if r.e != 0 || !bytes.Equal(r.b, w.data[mid:mid+4096]) {
		t.Fatalf("errno %v", r.e)
	}
}

// A handle that only reads its head and tail follows the rebuilt inode too.
func TestHeadAndTailReadsFollowRebuiltStub(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	// damage the old inode's head and tail in place, as a bad sector would
	f, err := os.OpenFile(w.m.StubPath, os.O_WRONLY, 0)
	if err != nil {
		t.Fatal(err)
	}
	f.WriteAt(bytes.Repeat([]byte{0xEE}, 4096), 0)
	f.WriteAt(bytes.Repeat([]byte{0xEE}, 4096), w.m.Size-4096)
	f.Close()
	w.rebuildStub(t)
	for _, off := range []int64{0, w.m.Size - 4096} {
		b, errno := w.readAs(ctxPid(scanPid), h, off, 4096)
		if errno != 0 || !bytes.Equal(b, w.data[off:off+4096]) {
			t.Fatalf("offset %d: errno %v, stale inode served", off, errno)
		}
	}
}

// The promote finished before the handle's next middle read: the stub path is
// gone and the old fd still has holes. The verified remote answers, not EIO.
func TestPlayerReadAfterPromoteRemovedStubPathUsesRemote(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	mid := w.m.HeadLen + 5*w.m.ChunkSize
	os.Remove(filepath.Join(w.mdir, w.m.ID+".json"))
	os.Remove(w.m.StubPath)
	b, errno := w.readAs(ctxPid(playerPid), h, mid, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[mid:mid+4096]) {
		t.Fatalf("errno %v", errno)
	}
}

// One failed read must not throw away the stream the other read position uses.
func TestDemoteWithoutCurrentStreamKeepsSecondary(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	a := w.m.HeadLen + w.m.ChunkSize
	if _, errno := w.readAs(ctxPid(scanPid), h, a, 4096); errno != 0 {
		t.Fatal(errno)
	}
	h.mu.Lock()
	h.demoteStream()
	sec := h.st2
	h.dropStream() // st is nil now, as after an errStreamClosed
	h.demoteStream()
	same, closed := h.st2 == sec, sec.ctx.Err() != nil
	h.mu.Unlock()
	if !same || closed {
		t.Fatalf("secondary kept=%v, closed=%v", same, closed)
	}
}

// A frozen secondary fetches nothing more; it is live again when a read comes back to it.
func TestDemotedStreamIsFrozenUntilPicked(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	a := w.m.HeadLen + w.m.ChunkSize
	if _, errno := w.readAs(ctxPid(scanPid), h, a, 4096); errno != 0 {
		t.Fatal(errno)
	}
	h.mu.Lock()
	first := h.st
	h.demoteStream()
	frozen := first.frozen.Load()
	h.pickStream(a)
	back := h.st == first && !first.frozen.Load()
	h.mu.Unlock()
	if !frozen || !back {
		t.Fatalf("frozen=%v back=%v", frozen, back)
	}
}

// An interrupted read leaves the handle's stream and its read-ahead alone.
func TestCancelledReadKeepsStream(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	a := w.m.HeadLen + w.m.ChunkSize
	if _, errno := w.readAs(ctxPid(scanPid), h, a, 4096); errno != 0 {
		t.Fatal(errno)
	}
	h.mu.Lock()
	st := h.st
	end := st.end
	h.mu.Unlock()
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	p := make([]byte, 4096)
	// Past what the stream holds, so the read has to wait and sees the cancel.
	err := h.readMid(ctx, p, end+4096, false)
	if err == nil {
		t.Skip("the stream had that data already")
	}
	h.mu.Lock()
	kept := h.st == st && st.ctx.Err() == nil
	h.mu.Unlock()
	if !kept {
		t.Fatalf("a cancelled read dropped the stream (err %v)", err)
	}
}

// A failed line goes away with the fill file it was in.
func TestFillViewFailedFlagGoesWithTheFile(t *testing.T) {
	p := filepath.Join(t.TempDir(), "x.fill")
	os.WriteFile(p, []byte("100\nfailed 100\n"), 0o644)
	v := newFillView(p)
	v.refresh(time.Now())
	if !v.isFailed() || !v.has(100) {
		t.Fatal("setup")
	}
	os.Remove(p)
	v.refresh(time.Now())
	if v.isFailed() || v.has(100) {
		t.Fatal("a removed fill file left its failed line and chunks in the view")
	}
	os.WriteFile(p, []byte("200\n"), 0o644)
	v.refresh(time.Now())
	if v.isFailed() || !v.has(200) {
		t.Fatalf("new file not read: failed=%v", v.isFailed())
	}
}
