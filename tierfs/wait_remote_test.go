package tierfs

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
)

// Remote-first player reads (PlayerWaits off, as in production): a chunk the promote has not
// listed comes from the verified remote at once; a held chunk still waits for its rebuild; a
// remote that fails sends the read back to the wait.

func TestRemoteFirstUnlistedChunkDoesNotWait(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	h := w.open(t)
	off := w.m.HeadLen + 3*w.m.ChunkSize
	start := time.Now()
	b, errno := w.readAs(ctxPid(playerPid), h, off+100, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off+100:off+100+4096]) {
		t.Fatalf("errno %v", errno)
	}
	if el := time.Since(start); el > 2*time.Second {
		t.Errorf("took %v", el)
	}
	if got := w.wants(t); len(got) != 1 || got[0] != off {
		t.Errorf("want events = %v, want one at %d", got, off)
	}
	if w.s.m.RemoteFirst.Load() != 1 || w.s.m.WaitReads.Load() != 0 {
		t.Errorf("remote-first %d, waits %d", w.s.m.RemoteFirst.Load(), w.s.m.WaitReads.Load())
	}
	// Once the promote lists it, the stub serves it.
	w.promoteChunk(t, off)
	local := w.s.m.BytesLocal.Load()
	if _, errno := w.readAs(ctxPid(playerPid), h, off+8192, 4096); errno != 0 || w.s.m.BytesLocal.Load() != local+4096 {
		t.Fatalf("listed read: errno %v, local %d -> %d", errno, local, w.s.m.BytesLocal.Load())
	}
	if w.s.m.RemoteFirst.Load() != 1 {
		t.Errorf("a listed chunk went to the remote")
	}
}

// The promote finished under an open handle, as it does a few minutes into every film played from
// an offloaded file: the stub is whole and is L now, and the manifest, the chunk list and the fill
// file are gone. The file the handle holds serves the rest: the remote is not asked for a byte and
// no want goes out.
func TestRemoteFirstFinishedPromoteReadsTheFileNotTheRemote(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	h := w.open(t)
	w.promoteChunk(t, w.m.HeadLen) // the handle has seen a listing
	if _, errno := w.readAs(ctxPid(playerPid), h, w.m.HeadLen, 4096); errno != 0 {
		t.Fatal(errno)
	}
	f, err := os.OpenFile(w.m.StubPath, os.O_WRONLY, 0)
	if err != nil {
		t.Fatal(err)
	}
	f.WriteAt(w.data[w.m.HeadLen:w.m.MidEnd()], w.m.HeadLen)
	f.Close()
	if err := os.Rename(w.m.StubPath, filepath.Join(filepath.Dir(w.m.StubPath), "L.mkv")); err != nil {
		t.Fatal(err)
	}
	for _, n := range []string{".json", ".chunks", ".fill"} {
		os.Remove(filepath.Join(w.mdir, w.m.ID+n))
	}
	reqs, wants := w.rs.reqCount(), len(w.wants(t))
	for _, off := range []int64{w.m.HeadLen + 50<<20, w.m.HeadLen, w.m.MidEnd() - 4096} {
		b, errno := w.readAs(ctxPid(playerPid), h, off, 4096)
		if errno != 0 || !bytes.Equal(b, w.data[off:off+4096]) {
			t.Fatalf("read at %d after the promote: %v", off, errno)
		}
	}
	if got := w.rs.reqCount() - reqs; got != 0 || w.s.m.RemoteFirst.Load() != 0 || len(w.wants(t)) != wants {
		t.Errorf("a finished file made %d remote requests, %d remote-first reads, %d wants",
			got, w.s.m.RemoteFirst.Load(), len(w.wants(t))-wants)
	}
}

// finishedUnder writes the stub's middle except [hole, hole+chunk), which stays a hole, and removes
// the manifest, the chunk list and the fill file. With toL the stub path goes too, as the promote's
// last step does once L is the same inode. It returns the path that names the file.
func (w *wEnv) finishedUnder(t *testing.T, hole int64, toL bool) string {
	t.Helper()
	f, err := os.OpenFile(w.m.StubPath, os.O_WRONLY, 0)
	if err != nil {
		t.Fatal(err)
	}
	f.WriteAt(w.data[w.m.HeadLen:hole], w.m.HeadLen)
	f.WriteAt(w.data[hole+w.m.ChunkSize:w.m.MidEnd()], hole+w.m.ChunkSize)
	f.Close()
	p := w.m.StubPath
	if toL {
		p = filepath.Join(filepath.Dir(w.m.StubPath), "L.mkv")
		if err := os.Rename(w.m.StubPath, p); err != nil {
			t.Fatal(err)
		}
	}
	for _, n := range []string{".json", ".chunks", ".fill"} {
		os.Remove(filepath.Join(w.mdir, w.m.ID+n))
	}
	return p
}

// A finished file can keep a hole: ZFS with compression stores a record of zeros as one, and
// SEEK_DATA reports it. The handle serves L's bytes there, not an I/O error, and asks no remote.
func TestRemoteFirstFinishedPromoteServesAHoleInL(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	h := w.open(t)
	w.promoteChunk(t, w.m.HeadLen)
	if _, errno := w.readAs(ctxPid(playerPid), h, w.m.HeadLen, 4096); errno != 0 {
		t.Fatal(errno)
	}
	hole := w.m.HeadLen + 8*w.m.ChunkSize
	L := w.finishedUnder(t, hole, true)
	want, err := os.ReadFile(L)
	if err != nil {
		t.Fatal(err)
	}
	reqs := w.rs.reqCount()
	b, errno := w.readAs(ctxPid(playerPid), h, hole, 4096)
	if errno != 0 || !bytes.Equal(b, want[hole:hole+4096]) {
		t.Fatalf("read of the hole in L: %v", errno)
	}
	if got := w.rs.reqCount() - reqs; got != 0 {
		t.Errorf("a hole in L made %d remote requests", got)
	}
}

func TestRemoteFirstHeldChunkStillWaitsForTheRebuild(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	h := w.open(t)
	off := w.m.HeadLen + 5*w.m.ChunkSize
	w.fillLine(t, fmt.Sprintf("hold %d", off))
	done := make(chan readRes, 1)
	go func() { b, e := w.readAs(ctxPid(playerPid), h, off, 4096); done <- readRes{b, e} }()
	select {
	case r := <-done:
		t.Fatalf("the read ended (errno %v) while the chunk was held", r.err)
	case <-time.After(400 * time.Millisecond):
	}
	if w.rs.reqCount() != 0 || w.s.m.RemoteFirst.Load() != 0 {
		t.Fatalf("remote requests %d, remote-first %d", w.rs.reqCount(), w.s.m.RemoteFirst.Load())
	}
	nb := w.rebuild(t, off)
	w.fillLine(t, fmt.Sprint(off))
	w.fillLine(t, fmt.Sprintf("open %d", off))
	if r := <-done; r.err != 0 || !bytes.Equal(r.b, nb[:4096]) {
		t.Fatalf("errno %v, rebuilt=%v", r.err, bytes.Equal(r.b, nb[:4096]))
	}
}

func TestRemoteFirstBadRemoteFallsBackToTheWait(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	h := w.open(t)
	off := w.m.HeadLen + 4*w.m.ChunkSize
	w.rs.zeroLo.Store(off)
	w.rs.zeroHi.Store(off + w.m.ChunkSize)
	w.rs.zeroTimes.Store(1000)             // the chunk never verifies from the remote
	w.fillLine(t, fmt.Sprint(w.m.HeadLen)) // a promote is running, so the wait is not cut short
	done := make(chan readRes, 1)
	go func() { b, e := w.readAs(ctxPid(playerPid), h, off+100, 4096); done <- readRes{b, e} }()
	select {
	case r := <-done:
		t.Fatalf("the read ended (errno %v) before the promote listed the chunk", r.err)
	case <-time.After(600 * time.Millisecond):
	}
	w.promoteChunk(t, off)
	if r := <-done; r.err != 0 || !bytes.Equal(r.b, w.data[off+100:off+100+4096]) {
		t.Fatalf("errno %v", r.err)
	}
	if w.s.m.RemoteFirst.Load() != 1 || w.s.m.WaitReads.Load() != 1 {
		t.Errorf("remote-first %d, waits %d", w.s.m.RemoteFirst.Load(), w.s.m.WaitReads.Load())
	}
}

func TestRemoteFirstDownRemoteGivesWayAtOnce(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	h := w.open(t)
	off := w.m.HeadLen + 6*w.m.ChunkSize
	w.rs.failFirst.Store(1000)             // every request answers 503
	w.fillLine(t, fmt.Sprint(w.m.HeadLen)) // a promote is running, so the wait is not cut short
	done := make(chan readRes, 1)
	go func() { b, e := w.readAs(ctxPid(playerPid), h, off+100, 4096); done <- readRes{b, e} }()
	// The remote's retry window is 1.5 s: the read must be on the promote's wait well before it ends.
	deadline := time.Now().Add(700 * time.Millisecond)
	for w.s.m.WaitReads.Load() == 0 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if w.s.m.RemoteFirst.Load() != 1 || w.s.m.WaitReads.Load() != 1 {
		t.Fatalf("after %v: remote-first %d, waits %d", 700*time.Millisecond, w.s.m.RemoteFirst.Load(), w.s.m.WaitReads.Load())
	}
	w.promoteChunk(t, off)
	if r := <-done; r.err != 0 || !bytes.Equal(r.b, w.data[off+100:off+100+4096]) {
		t.Fatalf("errno %v", r.err)
	}
}

// A live stitch rebuilds a lost stretch from the last video cue before it, so it rewrites chunks
// before the lost one. A remote-first read must not hand out a chunk such a stretch could still
// rewrite: it waits until the remote has verified the chunks through cue_gap past it.

func cueGap(n int64) *int64 { return &n }

// setCueGap writes cue_gap into the served manifest, as the offload does.
func (w *wEnv) setCueGap(t *testing.T, n int64) {
	t.Helper()
	w.m.CueGap = cueGap(n)
	writeManifest(t, w.mdir, w.m)
	w.s.Reload()
	if en := w.s.get(w.m.Name()); en == nil || en.m.CueGap == nil || *en.m.CueGap != n {
		t.Fatal("cue_gap not loaded")
	}
}

func TestRemoteFirstBadChunkInsideTheCueLookaheadWaitsForThePromote(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	w.setCueGap(t, 2*w.m.ChunkSize)
	h := w.open(t)
	off := w.m.HeadLen + 4*w.m.ChunkSize
	bad := off + 2*w.m.ChunkSize // past the read, inside its lookahead
	w.rs.zeroLo.Store(bad)
	w.rs.zeroHi.Store(bad + w.m.ChunkSize)
	w.rs.zeroTimes.Store(1000)
	w.fillLine(t, fmt.Sprint(w.m.HeadLen)) // a promote is running, so the wait is not cut short
	done := make(chan readRes, 1)
	go func() { b, e := w.readAs(ctxPid(playerPid), h, off+100, 4096); done <- readRes{b, e} }()
	select {
	case r := <-done:
		t.Fatalf("the read ended (errno %v) with a bad chunk inside its cue lookahead", r.err)
	case <-time.After(600 * time.Millisecond):
	}
	w.promoteChunk(t, off)
	if r := <-done; r.err != 0 || !bytes.Equal(r.b, w.data[off+100:off+100+4096]) {
		t.Fatalf("errno %v", r.err)
	}
	if w.s.m.RemoteFirst.Load() != 1 || w.s.m.WaitReads.Load() != 1 {
		t.Errorf("remote-first %d, waits %d", w.s.m.RemoteFirst.Load(), w.s.m.WaitReads.Load())
	}
	// The next read whose lookahead holds the bad chunk goes straight to the wait: no remote request.
	reqs := w.rs.reqCount()
	off2 := off + w.m.ChunkSize
	go func() { b, e := w.readAs(ctxPid(playerPid), h, off2, 4096); done <- readRes{b, e} }()
	time.Sleep(300 * time.Millisecond)
	w.promoteChunk(t, off2)
	if r := <-done; r.err != 0 || !bytes.Equal(r.b, w.data[off2:off2+4096]) {
		t.Fatalf("second read: errno %v", r.err)
	}
	if w.rs.reqCount() != reqs || w.s.m.RemoteFirst.Load() != 1 {
		t.Errorf("second read: remote requests %d -> %d, remote-first %d", reqs, w.rs.reqCount(), w.s.m.RemoteFirst.Load())
	}
}

func TestRemoteFirstBadChunkPastTheCueLookaheadIsNoBar(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	w.setCueGap(t, w.m.ChunkSize)
	h := w.open(t)
	off := w.m.HeadLen + 4*w.m.ChunkSize
	bad := off + 3*w.m.ChunkSize // the read's chunk, one more, and the cue's chunk come first
	w.rs.zeroLo.Store(bad)
	w.rs.zeroHi.Store(bad + w.m.ChunkSize)
	w.rs.zeroTimes.Store(1000)
	b, errno := w.readAs(ctxPid(playerPid), h, off+100, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off+100:off+100+4096]) {
		t.Fatalf("errno %v", errno)
	}
	if w.s.m.RemoteFirst.Load() != 1 || w.s.m.WaitReads.Load() != 0 {
		t.Errorf("remote-first %d, waits %d", w.s.m.RemoteFirst.Load(), w.s.m.WaitReads.Load())
	}
}

func TestRemoteFirstLookaheadReachesPastTheReadAhead(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	w.s.remote.cfg.ReadAhead = w.m.ChunkSize // smaller than the lookahead: the stream must still get there
	w.setCueGap(t, 5*w.m.ChunkSize)
	h := w.open(t)
	off := w.m.HeadLen + 2*w.m.ChunkSize
	start := time.Now()
	b, errno := w.readAs(ctxPid(playerPid), h, off, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off:off+4096]) {
		t.Fatalf("errno %v", errno)
	}
	if el := time.Since(start); el > 3*time.Second {
		t.Errorf("took %v", el)
	}
}

func TestRemoteFirstOffWhenTheCuesAreTooFarApart(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	w.setCueGap(t, cueAheadMax+1)
	h := w.open(t)
	off := w.m.HeadLen + 3*w.m.ChunkSize
	w.fillLine(t, fmt.Sprint(w.m.HeadLen))
	done := make(chan readRes, 1)
	go func() { b, e := w.readAs(ctxPid(playerPid), h, off, 4096); done <- readRes{b, e} }()
	time.Sleep(300 * time.Millisecond)
	w.promoteChunk(t, off)
	if r := <-done; r.err != 0 || !bytes.Equal(r.b, w.data[off:off+4096]) {
		t.Fatalf("errno %v", r.err)
	}
	if w.s.m.RemoteFirst.Load() != 0 || w.rs.reqCount() != 0 {
		t.Errorf("remote-first %d, remote requests %d", w.s.m.RemoteFirst.Load(), w.rs.reqCount())
	}
}

// cue_next: each chunk's own distance to the next video cue, in place of the file's longest one.
func TestRemoteFirstHoldsOnlyToTheNextCueWhenTheManifestHasThem(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	w.m.CueNext = bytes.Repeat([]byte{1}, int((w.m.MidEnd()-w.m.HeadLen+w.m.ChunkSize-1)/w.m.ChunkSize))
	w.m.CueNext[8] = 255          // its next cue is too far away
	w.setCueGap(t, cueAheadMax+1) // one long scene somewhere else in the file
	h := w.open(t)
	off := w.m.HeadLen + 4*w.m.ChunkSize
	w.rs.zeroLo.Store(off + 2*w.m.ChunkSize)
	w.rs.zeroHi.Store(off + 3*w.m.ChunkSize)
	w.rs.zeroTimes.Store(1000)
	b, errno := w.readAs(ctxPid(playerPid), h, off+100, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off+100:off+100+4096]) {
		t.Fatalf("errno %v", errno)
	}
	if w.s.m.RemoteFirst.Load() != 1 || w.s.m.WaitReads.Load() != 0 {
		t.Errorf("remote-first %d, waits %d", w.s.m.RemoteFirst.Load(), w.s.m.WaitReads.Load())
	}
	h.badRemote.Store(off + 2*w.m.ChunkSize)
	if _, ok := h.cueThrough(off+w.m.ChunkSize, off+w.m.ChunkSize+1); ok {
		t.Error("a read whose lookahead holds the bad chunk would be served")
	}
	far := w.m.HeadLen + 8*w.m.ChunkSize
	if _, ok := h.cueThrough(far, far+1); ok {
		t.Error("a read with its next cue too far away would be served remote-first")
	}
	next := h.m.CueNext
	h.m.CueNext = append(next[:len(next):len(next)], 0) // made for another head or tail: the file's longest distance decides
	if _, ok := h.cueThrough(off, off+1); ok {
		t.Error("a cue_next of another length was used")
	}
	h.m.CueNext = next
	h.badRemote.Store(-1)
	if end, ok := h.cueThrough(off, off+1); !ok || end != off+2*w.m.ChunkSize {
		t.Errorf("held through %d, want %d", end-off, 2*w.m.ChunkSize)
	}
	if end, ok := h.cueThrough(w.m.MidEnd()-1, w.m.MidEnd()); !ok || end != w.m.MidEnd() {
		t.Errorf("the last chunk is held past the middle: %d", end-w.m.MidEnd())
	}
}

func TestManifestRejectsANegativeCueGap(t *testing.T) {
	m := buildManifest(100<<20, "/s/"+testID+".mkv")
	m.ChunksB3 = string(bytes.Repeat([]byte("a"), 64))
	m.CueGap = cueGap(-1)
	if err := m.Validate(); err == nil {
		t.Fatal("a negative cue_gap validated")
	}
	m.CueGap = cueGap(0)
	if err := m.Validate(); err != nil {
		t.Fatalf("cue_gap 0: %v", err)
	}
}

// A chunk the remote cannot verify (a lost, wrong or corrupt article) while a promote is running
// (it has listed another chunk): the read waits for the promote under the wait timeout, as for a
// gone chunk, and is never cut short to the remote, which has nothing to serve. This read, and the next ones of the
// same chunk, must not get EIO at the no-fill or stall limit.
func TestRemoteFirstBadRemoteWaitsPastNoFillAndStall(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	w.s.cfg.NoFill = 200 * time.Millisecond
	w.s.cfg.FillStall = 300 * time.Millisecond
	h := w.open(t)
	off := w.m.HeadLen + 4*w.m.ChunkSize
	w.rs.zeroLo.Store(off)
	w.rs.zeroHi.Store(off + w.m.ChunkSize)
	w.rs.zeroTimes.Store(1000) // the chunk never verifies from the remote
	w.promoteChunk(t, w.m.HeadLen)
	var done [2]chan readRes
	for i := range done {
		done[i] = make(chan readRes, 1)
		go func(i int) {
			time.Sleep(time.Duration(i) * 700 * time.Millisecond) // the second read comes after the first limit passed
			b, e := w.readAs(ctxPid(playerPid), h, off+100, 4096)
			done[i] <- readRes{b, e}
		}(i)
	}
	select {
	case r := <-done[0]:
		t.Fatalf("the read ended (errno %v) before the promote listed the chunk", r.err)
	case <-time.After(1500 * time.Millisecond):
	}
	w.promoteChunk(t, off)
	for i := range done {
		if r := <-done[i]; r.err != 0 || !bytes.Equal(r.b, w.data[off+100:off+100+4096]) {
			t.Fatalf("read %d: errno %v", i, r.err)
		}
	}
}

// A read that begins waiting before the promote's fill file exists (the promote creates it after
// its head/tail check) becomes patient once the file appears: no EIO at the no-fill or stall limit.
// A failed line still ends the wait at once.
func TestRemoteFirstBadRemoteWaitsForAPromoteThatStartsAfterTheRead(t *testing.T) {
	for _, failed := range []bool{false, true} {
		w := wSetup(t)
		w.s.cfg.PlayerWaits = false
		w.s.cfg.NoFill = 500 * time.Millisecond
		w.s.cfg.FillStall = 300 * time.Millisecond
		h := w.open(t)
		off := w.m.HeadLen + 4*w.m.ChunkSize
		w.rs.zero(off, off+w.m.ChunkSize, 1000)
		done := make(chan readRes, 1)
		go func() {
			b, e := w.readAs(ctxPid(playerPid), h, off+100, 4096)
			done <- readRes{b, e}
		}()
		for i := 0; w.s.m.WaitingReads.Load() != 1; i++ {
			if i > 500 {
				t.Fatal("the read never began waiting")
			}
			time.Sleep(10 * time.Millisecond)
		}
		if failed {
			w.fillLine(t, fmt.Sprintf("failed %d", off))
			select {
			case r := <-done:
				if r.err == 0 {
					t.Fatal("a failed line served the read")
				}
			case <-time.After(300 * time.Millisecond):
				t.Fatal("a failed line did not end the wait at once")
			}
			continue
		}
		w.fillLine(t, "wait") // the promote's file appears after the wait began
		select {
		case r := <-done:
			t.Fatalf("the read ended (errno %v) before the promote listed the chunk", r.err)
		case <-time.After(1500 * time.Millisecond):
		}
		w.promoteChunk(t, off)
		if r := <-done; r.err != 0 || !bytes.Equal(r.b, w.data[off+100:off+100+4096]) {
			t.Fatalf("errno %v", r.err)
		}
	}
}

// With no promote (no fill file) a chunk the remote cannot verify does not hold the read for the
// wait timeout: the no-fill limit hands it back to the remote, and once the remote verifies it the
// mark is cleared, so later reads are remote-first again. A stall remembered earlier does not
// stop the retry while a promote is running: that read keeps waiting.
func TestBadRemoteIsRetriedWithoutAPromoteAndClearedOnAVerify(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	w.s.cfg.NoFill = 200 * time.Millisecond
	w.s.cfg.FillStall = 300 * time.Millisecond
	h := w.open(t)
	off := w.m.HeadLen + 4*w.m.ChunkSize
	w.rs.zero(off, off+w.m.ChunkSize, 1000)
	start := time.Now()
	if _, errno := w.readAs(ctxPid(playerPid), h, off+100, 4096); errno == 0 {
		t.Fatal("a chunk that never verifies was served")
	}
	if el := time.Since(start); el > 3*time.Second {
		t.Fatalf("waited %v with no promote", el)
	}
	if h.badRemote.Load() != off {
		t.Fatalf("badRemote = %d, want %d", h.badRemote.Load(), off)
	}
	// A promote runs and the stall is remembered: the bad chunk still waits.
	w.promoteChunk(t, w.m.HeadLen)
	// Take in the promote's listing first, so the read's own refresh finds no progress newer
	// than the stall: only patience, not fresh progress, keeps the read out of the stall branch.
	h.fill.refresh(time.Now())
	h.stalledAt.Store(time.Now().UnixNano())
	res := make(chan syscall.Errno, 1)
	go func() { _, e := w.readAs(ctxPid(playerPid), h, off+100, 4096); res <- e }()
	select {
	case e := <-res:
		t.Fatalf("the read ended (errno %v) while a promote runs", e)
	case <-time.After(time.Second):
	}
	w.promoteChunk(t, off)
	if e := <-res; e != 0 {
		t.Fatalf("errno %v", e)
	}
	// The remote heals: a clean verify clears the mark.
	w.rs.zero(0, 0, 0)
	h.badRemote.Store(off + w.m.ChunkSize)
	n := off + w.m.ChunkSize + 100
	if b, e := w.readAs(ctxPid(playerPid), h, n, 4096); e != 0 || !bytes.Equal(b, w.data[n:n+4096]) {
		t.Fatalf("errno %v", e)
	}
	if h.badRemote.Load() != -1 {
		t.Errorf("badRemote = %d after a clean verify", h.badRemote.Load())
	}
}

// The remote is slow to bring the chunks up to the next cue, and the promote, which reads the same place over more
// connections, lists the chunk first: the stub serves it at once. A chunk a rebuild holds is still not served.
func TestRemoteFirstTakesTheStubWhenThePromoteIsSooner(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	w.s.remote.cfg.Window = 20 * time.Second // slow, not gone
	w.setCueGap(t, 3*w.m.ChunkSize)
	h := w.open(t)
	off := w.m.HeadLen + 4*w.m.ChunkSize
	next := off + w.m.ChunkSize
	w.rs.stopAt.Store(next)
	defer w.rs.stopAt.Store(0)
	done := make(chan readRes, 1)
	go func() { b, e := w.readAs(ctxPid(playerPid), h, off+100, 4096); done <- readRes{b, e} }()
	beside := make(chan readRes, 1) // the kernel's read-ahead: it waits for the first read's lock
	go func() { b, e := w.readAs(ctxPid(playerPid), h, off+8192, 4096); beside <- readRes{b, e} }()
	for end := time.Now().Add(2 * time.Second); w.rs.reqCount() == 0; time.Sleep(5 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatal("the remote was not asked")
		}
	}
	w.fillLine(t, fmt.Sprintf("hold %d", off))
	w.promoteChunk(t, off)
	select {
	case r := <-done:
		t.Fatalf("served (errno %v) before the chunk was open", r.err)
	case <-time.After(300 * time.Millisecond):
	}
	local := w.s.m.BytesLocal.Load()
	w.fillLine(t, fmt.Sprintf("open %d", off))
	select {
	case r := <-done:
		if r.err != 0 || !bytes.Equal(r.b, w.data[off+100:off+100+4096]) {
			t.Fatalf("errno %v", r.err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("the read waits for the remote although the promote has the chunk")
	}
	if r := <-beside; r.err != 0 || !bytes.Equal(r.b, w.data[off+8192:off+8192+4096]) {
		t.Fatalf("the read beside it: errno %v", r.err)
	}
	if got := w.s.m.BytesLocal.Load() - local; got != 8192 {
		t.Errorf("%d bytes from the stub", got)
	}
	for end := time.Now().Add(2 * time.Second); w.s.m.ActiveStreams.Load() != 0; time.Sleep(5 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatal("the slow stream still holds its connection")
		}
	}
	// The next chunk is not listed: the remote serves it, from a stream of its own.
	w.rs.stopAt.Store(0)
	before := len(w.rs.startOffsets())
	b, errno := w.readAs(ctxPid(playerPid), h, next+100, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[next+100:next+100+4096]) {
		t.Fatalf("errno %v", errno)
	}
	if got := w.rs.startOffsets()[before:]; slices.Min(got) != next {
		t.Errorf("requests start at %v, want the first at %d", got, next)
	}
}

// A read that was called off while it waited for another read of the handle asks the remote for nothing.
func TestACalledOffReadOpensNoStream(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	ctx, stop := context.WithCancel(ctxPid(playerPid))
	stop()
	err := h.readMid(ctx, make([]byte, 4096), w.m.HeadLen, false)
	if !errors.Is(err, context.Canceled) || h.cur.Load() != nil {
		t.Errorf("err %v, a stream: %v", err, h.cur.Load() != nil)
	}
}

// A first read a viewer waited long for says in one line where the time went, and a quick jump has its line too.
func TestASlowFirstReadIsLoggedWithWhereTheTimeWent(t *testing.T) {
	old := longWait
	longWait = 200 * time.Millisecond
	defer func() { longWait = old }()
	var mu sync.Mutex
	var out bytes.Buffer
	log.SetOutput(writerFunc(func(p []byte) (int, error) { mu.Lock(); defer mu.Unlock(); return out.Write(p) }))
	defer log.SetOutput(os.Stderr)
	w := wSetup(t)
	w.s.cfg.PlayerWaits = false
	w.m.CueNext = bytes.Repeat([]byte{3}, int(w.m.NumChunks()))
	w.setCueGap(t, 3*w.m.ChunkSize)
	h := w.open(t)
	off := w.m.HeadLen + 4*w.m.ChunkSize
	w.rs.stopAt.Store(off + w.m.ChunkSize)
	time.AfterFunc(400*time.Millisecond, func() { w.rs.stopAt.Store(0) })
	quick := off + 20*w.m.ChunkSize
	for _, o := range []int64{off, off + 4096, quick, quick + 4096} { // every second one finds it all there
		if _, errno := w.readAs(ctxPid(playerPid), h, o, 4096); errno != 0 {
			t.Fatal(errno)
		}
	}
	mu.Lock()
	defer mu.Unlock()
	want := regexp.MustCompile(fmt.Sprintf(`read \w+: offset %d took 0\.\ds, served by the remote: slot 0\.0s, first byte 0\.\ds, last byte 0\.[4-9]s, 16 of 16 MiB to the next jump point, [89] requests over [2-8] connections brought 1[67] MiB, \d streams in use, cue_next true\n`, off))
	if got := out.String(); len(want.FindAllString(got, -1)) != 1 || strings.Count(got, " took ") != 2 || strings.Count(got, fmt.Sprintf("offset %d took", quick)) != 1 {
		t.Errorf("log: %q", got)
	}
}

type writerFunc func([]byte) (int, error)

func (f writerFunc) Write(p []byte) (int, error) { return f(p) }
