package tierfs

// A pending manifest is a swapped or born release that was never hashed. Until a promote runs for it
// the remote is its only copy; beside one, the zeros of a lost segment are never served.

import (
	"bytes"
	"context"
	"fmt"
	"os"
	"path/filepath"
	"sync"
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

// The same when a killed promote left its fill file behind: nobody brings the bytes, so the gap is waited out.
func TestHandlePendingStreamOutlastsARemoteGapAfterAKilledPromote(t *testing.T) {
	w, h, off := pendingEnv(t)
	end := w.promoteRuns(t)
	w.promoteChunk(t, w.m.HeadLen+w.m.ChunkSize)
	end()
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
	time.AfterFunc(w.s.cfg.NoFill+time.Second, func() { // past the wait for a promote and the first try after it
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

// A reader the classifier does not call a stream keeps its one try, after the wait for a promote to start.
func TestHandlePendingOtherReaderIsNotHeld(t *testing.T) {
	w, h, off := pendingEnv(t)
	t0 := time.Now()
	if _, errno := w.readAs(ctxPid(playerPid), h, off, 4096); errno != syscall.EIO {
		t.Fatalf("errno %v, want EIO", errno)
	}
	if d := time.Since(t0); d > w.s.cfg.NoFill+failCooldown {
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

// The row's hash build can end while a handle opened before it still reads the remote. What a promote
// brings is read from the stub.
func TestHandlePendingStreamTakesWhatAPromoteBrought(t *testing.T) {
	w, h, off := pendingEnv(t)
	w.s.cfg.WaitTimeout = 6 * time.Second
	hashed := *h.m
	hashed.Pending = false
	w.s.mu.Lock()
	w.s.entries[hashed.Name()] = &entry{m: &hashed, ver: "hashed"}
	w.s.mu.Unlock()
	var wg sync.WaitGroup
	for i := range int64(12) { // they fail one after the other, the last ones after the first has seen the hashes
		at := off + i*w.m.ChunkSize
		w.promoteChunk(t, at-100)
		wg.Add(1)
		go func() {
			defer wg.Done()
			b, errno := w.readAs(ctxPid(streamPid), h, at, 4096)
			if errno != 0 || !bytes.Equal(b, w.data[at:at+4096]) {
				t.Errorf("read %d: errno %v", i, errno)
			}
		}()
	}
	wg.Wait()
	asked := time.Now() // the next read does not wait out the remote again
	if _, errno := w.readAs(ctxPid(streamPid), h, off+4096, 4096); errno != 0 || time.Since(asked) > time.Second {
		t.Errorf("the next read: errno %v after %v", errno, time.Since(asked))
	}
	if n := h.remote.Load(); n != 0 {
		t.Errorf("%d bytes of the stub counted as read from the remote", n)
	}
}

// promoteRuns holds the lock a running promote has on the manifest; its end is a promote that was killed.
func (w *wEnv) promoteRuns(t *testing.T) (end func()) {
	t.Helper()
	f, err := os.Open(filepath.Join(w.mdir, w.m.ID+".json"))
	if err != nil {
		t.Fatal(err)
	}
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { f.Close() })
	return func() { f.Close() }
}

// lostEnv: a handle on a pending manifest whose remote answers zeros in [lo, hi), for good.
func lostEnv(t *testing.T, lo, hi int64) (*wEnv, *handle) {
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	w.s.cfg.FillStall = 300 * time.Millisecond
	w.rs.zero(lo, hi, 1<<40)
	h := w.open(t)
	h.m.Pending, h.ck.pending, h.ck.sums = true, true, nil
	return w, h
}

// Beside a promote a lost segment's zeros never reach a player: the read waits for the rebuild, past the
// stall limit too, also when the segment only reaches into the chunk it reads, or the remote was down first.
func TestHandlePendingLostChunkWaitsForThePromote(t *testing.T) {
	first := wSetup(t).m
	at := first.HeadLen + 4*first.ChunkSize
	for name, c := range map[string]struct {
		lo, hi, off int64
		down        int64
	}{
		"whole chunk":     {at, at + first.ChunkSize, at + 100, 0},
		"its last bytes":  {at + first.ChunkSize - 50<<10, at + first.ChunkSize + 500<<10, at + first.ChunkSize - 8192, 0},
		"its first bytes": {at - 500<<10, at + 50<<10, at + 100, 0},
		"remote was down": {at, at + first.ChunkSize, at + 100, 1},
	} {
		t.Run(name, func(t *testing.T) {
			w, h := lostEnv(t, c.lo, c.hi)
			w.promoteRuns(t)
			w.promoteChunk(t, w.m.HeadLen)
			if name == "its first bytes" { // the stream came by the chunk before
				if _, errno := w.readAs(ctxPid(streamPid), h, at-2*w.m.ChunkSize, 4096); errno != 0 {
					t.Fatal(errno)
				}
			}
			w.rs.failFirst.Store(c.down)
			done := make(chan struct{})
			time.AfterFunc(1500*time.Millisecond, func() { w.promoteChunk(t, at); close(done) })
			b, errno := w.readAs(ctxPid(streamPid), h, c.off, 4096)
			if errno != 0 || !bytes.Equal(b, w.data[c.off:c.off+4096]) {
				t.Errorf("errno %v, zeros %v", errno, bytes.Equal(b, make([]byte, 4096)))
			}
			<-done
		})
	}
}

// With no promote there is nothing to wait for: the remote's answer is served, as the zeros may be the file's.
func TestHandlePendingLostChunkWithoutAPromoteIsServed(t *testing.T) {
	m := wSetup(t).m
	w, h := lostEnv(t, m.HeadLen, m.HeadLen+m.ChunkSize)
	b, errno := w.readAs(ctxPid(streamPid), h, m.HeadLen+100, 4096)
	if errno != 0 || !bytes.Equal(b, make([]byte, 4096)) {
		t.Fatalf("errno %v", errno)
	}
}

// A killed promote leaves its fill file behind: the lost chunk is served at once, as before there was a promote for
// such rows, also to a read that was waiting when it died. What the fill lists still comes from the stub.
func TestHandlePendingLostChunkOfAKilledPromoteIsServedAtOnce(t *testing.T) {
	m := wSetup(t).m
	lost := m.HeadLen + 2*m.ChunkSize
	for _, waiting := range []bool{false, true} {
		w, h := lostEnv(t, lost, lost+m.ChunkSize)
		w.s.cfg.FillStall = 10 * time.Second
		end := w.promoteRuns(t)
		w.promoteChunk(t, m.HeadLen)
		began, limit := time.Now(), time.Second
		if waiting {
			limit = 2 * time.Second
			time.AfterFunc(time.Second, end)
		} else {
			end()
		}
		b, errno := w.readAs(ctxPid(streamPid), h, lost+100, 4096)
		if d := time.Since(began); errno != 0 || !bytes.Equal(b, make([]byte, 4096)) || d > limit {
			t.Errorf("waiting %v: errno %v after %v", waiting, errno, d)
		}
		if len(w.wants(t)) == 0 {
			t.Errorf("waiting %v: no want for a new promote", waiting)
		}
		local := w.s.m.BytesLocal.Load()
		if _, errno := w.readAs(ctxPid(streamPid), h, m.HeadLen+100, 4096); errno != 0 || w.s.m.BytesLocal.Load() != local+4096 {
			t.Errorf("waiting %v: a listed chunk did not come from the stub, errno %v", waiting, errno)
		}
	}
}

// A promote that lives but lists nothing for the whole wait limit ends in the remote's bytes, not in an error.
func TestHandlePendingLostChunkIsServedAtTheWaitLimit(t *testing.T) {
	m := wSetup(t).m
	for _, stall := range []time.Duration{300 * time.Millisecond, time.Hour} { // below the limit, and off
		w, h := lostEnv(t, m.HeadLen, m.HeadLen+m.ChunkSize)
		w.s.cfg.WaitTimeout, w.s.cfg.FillStall = 2*time.Second, stall
		w.promoteRuns(t)
		w.fillLine(t, "wait")
		b, errno := w.readAs(ctxPid(streamPid), h, m.HeadLen+100, 4096)
		if errno != 0 || !bytes.Equal(b, make([]byte, 4096)) {
			t.Errorf("stall %v: errno %v", stall, errno)
		}
	}
}

// A promote that failed (no copy has the article, nothing to rebuild it from) leaves a failed line. The remote is
// then the stream's only copy again: all of it is served, not an error for the whole rest of the film.
func TestHandlePendingAfterAFailedPromoteIsServed(t *testing.T) {
	m := wSetup(t).m
	lost := m.HeadLen + 2*m.ChunkSize
	w, h := lostEnv(t, lost, lost+m.ChunkSize)
	w.fillLine(t, fmt.Sprintf("failed %d\n", lost))
	for _, off := range []int64{m.HeadLen + 100, lost + 100} {
		want := w.data[off : off+4096]
		if off > lost {
			want = make([]byte, 4096)
		}
		if b, errno := w.readAs(ctxPid(streamPid), h, off, 4096); errno != 0 || !bytes.Equal(b, want) {
			t.Errorf("offset %d: errno %v", off, errno)
		}
	}
}
