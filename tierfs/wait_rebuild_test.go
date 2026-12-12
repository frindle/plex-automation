package tierfs

// The live stitch: while the runner rebuilds a lost middle from another
// release it lists chunks only as they are built, and appends `wait` lines in
// between. A player read must keep waiting on those lines, past the stall
// limit, and never go to the remote, which has nothing for a lost row.

import (
	"bytes"
	"syscall"
	"testing"
	"time"
)

func TestWaitLinesKeepAPlayerWaitingPastTheStallLimit(t *testing.T) {
	w := wSetup(t)
	// wait lines every 100 ms against a 600 ms limit: a busy CI runner can delay one write by a few
	// hundred ms, and the 1.2 s of lines still waits well past the limit
	w.s.cfg.FillStall = 600 * time.Millisecond
	w.s.cfg.NoFill = 600 * time.Millisecond
	h := w.open(t)
	off := w.m.HeadLen + 5*w.m.ChunkSize
	type res struct {
		b   []byte
		err syscall.Errno
	}
	done := make(chan res, 1)
	w.fillLine(t, "wait")
	go func() { b, e := w.readAs(ctxPid(playerPid), h, off, 4096); done <- res{b, e} }()
	for i := 0; i < 12; i++ {
		time.Sleep(100 * time.Millisecond)
		w.fillLine(t, "wait")
	}
	select {
	case r := <-done:
		t.Fatalf("the read ended (%v) while the rebuild said wait", r.err)
	default:
	}
	if h.fill.has(off) {
		t.Fatal("a wait line listed a chunk")
	}
	if n := w.rs.reqCount(); n != 0 {
		t.Fatalf("a waiting player read made %d remote requests", n)
	}
	w.promoteChunk(t, off)
	r := <-done
	if r.err != 0 || !bytes.Equal(r.b, w.data[off:off+4096]) {
		t.Fatalf("read after the chunk: errno %v, equal=%v", r.err, bytes.Equal(r.b, w.data[off:off+4096]))
	}
	if w.s.m.FillStalls.Load() != 0 {
		t.Error("a stall was counted while the rebuild said wait")
	}
}

// When the wait lines stop (the runner died mid-rebuild) the stall limit
// applies again.
func TestWaitLinesThatStopLetTheStallLimitApply(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.FillStall = 300 * time.Millisecond
	h := w.open(t)
	off := w.m.HeadLen + 6*w.m.ChunkSize
	w.fillLine(t, "wait")
	start := time.Now()
	b, e := w.readAs(ctxPid(playerPid), h, off, 4096)
	if e != 0 || !bytes.Equal(b, w.data[off:off+4096]) {
		t.Fatalf("errno %v, equal=%v", e, bytes.Equal(b, w.data[off:off+4096]))
	}
	if el := time.Since(start); el < 250*time.Millisecond || el > 5*time.Second {
		t.Errorf("fell back after %v", el)
	}
	if w.s.m.FillStalls.Load() != 1 {
		t.Errorf("stalls = %d, want 1", w.s.m.FillStalls.Load())
	}
}
