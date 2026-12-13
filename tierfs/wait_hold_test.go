package tierfs

// The live stitch holds the chunks of a stretch it is about to rewrite: a `hold` line takes a
// listed chunk back from readers until the `open` line, so a reader at the fill front never
// gets original bytes spliced onto rebuilt ones, and a runner that restarts or pauses does not
// send the waiting read to the remote.

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"
)

// rebuild writes other bytes into the chunk at off, as the live stitch does, and returns them.
func (w *wEnv) rebuild(t *testing.T, off int64) []byte {
	t.Helper()
	f, err := os.OpenFile(w.m.StubPath, os.O_WRONLY, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	end := min(off+w.m.ChunkSize, w.m.MidEnd())
	nb := bytes.Repeat([]byte{0xA5}, int(end-off))
	if _, err := f.WriteAt(nb, off); err != nil {
		t.Fatal(err)
	}
	f.Sync()
	return nb
}

type readRes struct {
	b   []byte
	err syscall.Errno
}

func TestHeldChunkBlocksAListedReadUntilTheRebuiltBytesAreOpened(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	off := w.m.HeadLen + 3*w.m.ChunkSize
	w.promoteChunk(t, off) // the fill listed it with the original's bytes
	if b, e := w.readAs(ctxPid(playerPid), h, off, 4096); e != 0 || !bytes.Equal(b, w.data[off:off+4096]) {
		t.Fatalf("listed read: errno %v", e)
	}
	w.fillLine(t, fmt.Sprintf("hold %d", off)) // the stretch is rebuilt: the chunk is taken back
	done := make(chan readRes, 1)
	go func() { b, e := w.readAs(ctxPid(playerPid), h, off, 4096); done <- readRes{b, e} }()
	select {
	case r := <-done:
		t.Fatalf("a held chunk was read (errno %v, original=%v)", r.err, bytes.Equal(r.b, w.data[off:off+4096]))
	case <-time.After(300 * time.Millisecond):
	}
	nb := w.rebuild(t, off)
	w.fillLine(t, fmt.Sprintf("open %d", off))
	r := <-done
	if r.err != 0 || !bytes.Equal(r.b, nb[:4096]) {
		t.Fatalf("read after open: errno %v, rebuilt bytes=%v", r.err, bytes.Equal(r.b, nb[:4096]))
	}
	if w.rs.reqCount() != 0 {
		t.Errorf("%d remote requests", w.rs.reqCount())
	}
}

// A fill line for a chunk that is held does not release it: only `open` does.
func TestAFillLineDoesNotReleaseAHeldChunk(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	off := w.m.HeadLen + 4*w.m.ChunkSize
	w.fillLine(t, fmt.Sprintf("hold %d", off))
	w.promoteChunk(t, off) // the fill lists the original chunk after the hold
	done := make(chan readRes, 1)
	go func() { b, e := w.readAs(ctxPid(playerPid), h, off, 4096); done <- readRes{b, e} }()
	select {
	case r := <-done:
		t.Fatalf("a held chunk was read after a plain fill line (errno %v)", r.err)
	case <-time.After(300 * time.Millisecond):
	}
	w.fillLine(t, fmt.Sprintf("open %d", off))
	if r := <-done; r.err != 0 {
		t.Fatalf("errno %v", r.err)
	}
}

// The runner restarts (no fill lines for longer than the stall limit, no fill file at first) or is
// paused: a read at a held chunk keeps waiting and never goes to the remote.
func TestHeldChunkKeepsAReadWaitingWhenTheRunnerIsSilentOrPaused(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.FillStall = 150 * time.Millisecond
	w.s.cfg.NoFill = 150 * time.Millisecond
	pause := filepath.Join(t.TempDir(), "pause")
	if err := os.WriteFile(pause, nil, 0o644); err != nil {
		t.Fatal(err)
	}
	w.s.cfg.RunnerPauseFile = pause
	h := w.open(t)
	off := w.m.HeadLen + 5*w.m.ChunkSize
	w.fillLine(t, fmt.Sprintf("hold %d", off))
	done := make(chan readRes, 1)
	go func() { b, e := w.readAs(ctxPid(playerPid), h, off, 4096); done <- readRes{b, e} }()
	select {
	case r := <-done:
		t.Fatalf("the read ended (errno %v) while the chunk was held", r.err)
	case <-time.After(700 * time.Millisecond):
	}
	if w.rs.reqCount() != 0 || w.s.m.FillStalls.Load() != 0 || w.s.m.PausedRemote.Load() != 0 {
		t.Fatalf("remote requests %d, stalls %d, paused %d", w.rs.reqCount(), w.s.m.FillStalls.Load(), w.s.m.PausedRemote.Load())
	}
	nb := w.rebuild(t, off)
	w.fillLine(t, fmt.Sprint(off))
	w.fillLine(t, fmt.Sprintf("open %d", off))
	r := <-done
	if r.err != 0 || !bytes.Equal(r.b, nb[:4096]) {
		t.Fatalf("errno %v, rebuilt=%v", r.err, bytes.Equal(r.b, nb[:4096]))
	}
}

// The wait is bounded: a held chunk with no line for WaitTimeout ends the read with EIO.
func TestHeldChunkWaitIsBounded(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.WaitTimeout = 400 * time.Millisecond
	w.s.cfg.FillStall = 100 * time.Millisecond
	h := w.open(t)
	off := w.m.HeadLen + 6*w.m.ChunkSize
	w.fillLine(t, fmt.Sprintf("hold %d", off))
	_, e := w.readAs(ctxPid(playerPid), h, off, 4096)
	if e != syscall.EIO {
		t.Fatalf("errno %v, want EIO", e)
	}
	if w.rs.reqCount() != 0 {
		t.Errorf("%d remote requests", w.rs.reqCount())
	}
}
