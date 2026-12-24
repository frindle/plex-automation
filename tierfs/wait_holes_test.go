package tierfs

// Player reads must never return the stub's unfilled holes as data, and the
// fill file view must cope with torn lines and replaced files.

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
)

// With the manifest gone for some other reason (dir remounted empty, manual
// cleanup) the stub may still have holes: with no fill file the read goes to
// the remote, which checks every chunk, and never returns a hole as data.
func TestWaitManifestMissingWithHolesReadsTheRemote(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	os.Remove(filepath.Join(w.mdir, w.m.ID+".json"))
	start := time.Now()
	off := w.m.HeadLen + 7*w.m.ChunkSize
	reqs := w.rs.reqCount()
	b, errno := w.readAs(ctxPid(playerPid), h, off, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off:off+4096]) {
		t.Fatalf("read of a hole with the manifest gone: %v", errno)
	}
	if w.rs.reqCount() == reqs {
		t.Error("the hole was not read from the remote")
	}
	if time.Since(start) > 3*time.Second {
		t.Error("the read was not quick")
	}
	// Head and tail data are real and still served.
	if b, errno := w.readAs(ctxPid(playerPid), h, 0, 4096); errno != 0 || !bytes.Equal(b, w.data[:4096]) {
		t.Fatalf("head read: %v", errno)
	}
}

// With a fill file present the read waits for the chunk instead.
func TestWaitManifestMissingWithHolesWaitsForFill(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	off := w.m.HeadLen + 7*w.m.ChunkSize
	w.fillLine(t, fmt.Sprint(w.m.HeadLen)) // the file exists, chunk `off` is not listed
	os.Remove(filepath.Join(w.mdir, w.m.ID+".json"))
	type res struct {
		b []byte
		e syscall.Errno
	}
	done := make(chan res, 1)
	go func() { b, e := w.readAs(ctxPid(playerPid), h, off, 4096); done <- res{b, e} }()
	select {
	case r := <-done:
		t.Fatalf("read returned %v on a hole", r.e)
	case <-time.After(400 * time.Millisecond):
	}
	w.promoteChunk(t, off)
	r := <-done
	if r.e != 0 || !bytes.Equal(r.b, w.data[off:off+4096]) {
		t.Fatalf("after fill: %v", r.e)
	}
}

func TestWaitHoleInDetection(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	mid := w.m.HeadLen + 3*w.m.ChunkSize
	if !h.holeIn(h.stubFile(), mid, 4096) {
		t.Fatal("an unfilled middle is a hole")
	}
	if h.holeIn(h.stubFile(), 0, 4096) {
		t.Fatal("the head is data")
	}
	w.promoteChunk(t, mid)
	if h.holeIn(h.stubFile(), mid, 4096) || h.holeIn(h.stubFile(), mid, w.m.ChunkSize) {
		t.Fatal("a written chunk is data")
	}
	if !h.holeIn(h.stubFile(), mid, w.m.ChunkSize+1) {
		t.Fatal("a range reaching into the next, unwritten chunk has a hole")
	}
}

func TestFillViewIgnoresPartialLine(t *testing.T) {
	p := filepath.Join(t.TempDir(), "x.fill")
	f, err := os.OpenFile(p, os.O_WRONLY|os.O_APPEND|os.O_CREATE, 0o644)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	v := newFillView(p)
	f.WriteString("4194304\n8388")
	v.refresh(time.Now())
	if !v.has(4194304) || v.has(8388) {
		t.Fatalf("partial line counted: %v", v.have)
	}
	f.WriteString("608\nfail")
	v.refresh(time.Now())
	if !v.has(8388608) || v.has(8388) || v.isFailed() {
		t.Fatalf("after completing the line: %v failed=%v", v.have, v.isFailed())
	}
	f.WriteString("ed 8388608\n")
	v.refresh(time.Now())
	if !v.isFailed() {
		t.Fatal("completed failed line not seen")
	}
}

func TestFillViewReplacedFileStartsAgain(t *testing.T) {
	d := t.TempDir()
	p := filepath.Join(d, "x.fill")
	os.WriteFile(p, []byte("100\n200\nfailed 300\n"), 0o644)
	v := newFillView(p)
	v.refresh(time.Now())
	if !v.has(100) || !v.has(200) || !v.isFailed() {
		t.Fatal("first read")
	}
	// Replaced by a new file that is longer than the old read position, so
	// only the inode tells it apart.
	tmp := filepath.Join(d, "tmp")
	os.WriteFile(tmp, []byte("5000\n6000\n7000\n8000\n9000\n"), 0o644)
	if err := os.Rename(tmp, p); err != nil {
		t.Fatal(err)
	}
	v.refresh(time.Now())
	if v.has(100) || v.has(200) || v.isFailed() || !v.has(5000) || !v.has(9000) {
		t.Fatalf("view kept the old file: have=%v failed=%v", v.have, v.isFailed())
	}
}

// replaceStub does what the promote's stub rebuild does: a new inode at the stub path with the
// head and tail written and the middle a hole.
func replaceStub(t *testing.T, w *wEnv) {
	t.Helper()
	tmp := w.m.StubPath + ".new"
	nf, err := os.OpenFile(tmp, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o644)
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
}

// The promote rebuilds the stub (a new inode) after a player opened it, then fills the middle of
// the new file. The open handle must follow the path, not hand the player the old file's holes.
func TestWaitReplacedStubIsFollowedNotZeros(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	off := w.m.HeadLen + 5*w.m.ChunkSize
	replaceStub(t, w)
	w.promoteChunk(t, off) // fills the NEW inode and lists the chunk
	b, errno := w.readAs(ctxPid(playerPid), h, off, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off:off+4096]) {
		t.Fatalf("read after the stub was replaced: errno=%v ok=%v", errno, bytes.Equal(b, w.data[off:off+4096]))
	}
}

// Another read of the same handle (kernel readahead) switches it to the new stub between this
// read finding the stub replaced and reopening it: this read must still get the data, from
// the file the handle holds now, not EIO because the switch was not its own.
func TestWaitReplacedStubSwitchedByAnotherReadStillReads(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	off := w.m.HeadLen + 5*w.m.ChunkSize
	replaceStub(t, w)
	w.promoteChunk(t, off)
	testHookStubReplaced = func(h *handle) {
		if !h.switchStub(h.stubFile()) {
			t.Error("the other read did not switch")
		}
	}
	t.Cleanup(func() { testHookStubReplaced = nil })
	b, errno := w.readAs(ctxPid(playerPid), h, off, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off:off+4096]) {
		t.Fatalf("read after another read switched the stub: errno=%v", errno)
	}
}

// Concurrent player reads (kernel readahead) of a listed chunk after a stub replacement: one
// of them switches the handle to the new file, and the others must read that file, not fail
// with EIO because the switch was not theirs.
func TestWaitReplacedStubConcurrentReadsAllGetTheData(t *testing.T) {
	w := wSetup(t)
	const readers, rounds = 16, 25
	off := w.m.HeadLen + 5*w.m.ChunkSize
	var fails atomic.Int64
	for r := 0; r < rounds; r++ {
		h := w.open(t)
		replaceStub(t, w)
		w.promoteChunk(t, off)
		start := make(chan struct{})
		var wg sync.WaitGroup
		for i := 0; i < readers; i++ {
			wg.Add(1)
			go func(o int64) {
				defer wg.Done()
				<-start
				b, errno := w.readAs(ctxPid(playerPid), h, o, 4096)
				if errno != 0 || !bytes.Equal(b, w.data[o:o+4096]) {
					fails.Add(1)
				}
			}(off + int64(i)*4096)
		}
		close(start)
		wg.Wait()
	}
	if n := fails.Load(); n != 0 {
		t.Fatalf("%d of %d concurrent reads after a stub replacement failed", n, readers*rounds)
	}
}

// While the stub is the file the handle opened, a read of a listed chunk does no SEEK_DATA: on
// ZFS that can wait for a txg sync on the stub the fill keeps dirty.
func TestWaitListedChunkOfTheSameStubDoesNoHoleCheck(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	off := w.m.HeadLen + 5*w.m.ChunkSize
	w.promoteChunk(t, off)
	b, errno := w.readAs(ctxPid(playerPid), h, off, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off:off+4096]) {
		t.Fatalf("read: errno=%v", errno)
	}
	if n := h.holeChecks.Load(); n != 0 {
		t.Fatalf("%d hole checks on a read of a listed chunk of the same stub", n)
	}
}

// rebuildStub does what a stub rebuild does (the promote's repair of a damaged head or tail, or
// the restub command): the old stub's fill file goes, then a new sparse stub is renamed in.
func rebuildStub(t *testing.T, w *wEnv) {
	t.Helper()
	if err := os.Remove(w.fillFile()); err != nil {
		t.Fatal(err)
	}
	replaceStub(t, w)
}

func isZeros(b []byte) bool { return len(b) > 0 && bytes.Equal(b, make([]byte, len(b))) }

// The handle saw a chunk listed for the stub it holds, then the stub was rebuilt under it. The
// old file still holds that chunk; the new one has a hole there. Every read of it must get the
// bytes: never EIO, never the new file's zeros.
func TestWaitRebuiltStubUnderAListedChunkStillServesIt(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	off := w.m.HeadLen + 5*w.m.ChunkSize
	w.promoteChunk(t, off)
	if b, errno := w.readAs(ctxPid(playerPid), h, off, 4096); errno != 0 || !bytes.Equal(b, w.data[off:off+4096]) {
		t.Fatalf("read before the rebuild: errno=%v", errno)
	}
	rebuildStub(t, w)
	for i := int64(0); i < 4; i++ {
		o := off + i*4096
		b, errno := w.readAs(ctxPid(playerPid), h, o, 4096)
		if errno != 0 || !bytes.Equal(b, w.data[o:o+4096]) {
			t.Fatalf("read %d after the rebuild: errno=%v zeros=%v", i, errno, isZeros(b))
		}
	}
}

// After the rebuild the promote fills another chunk of the new stub, and the handle follows the
// path to it. The chunk listed before is a hole in the new file: once the handle has switched,
// its old listing is gone, so a read of that chunk waits for the new fill file to list it.
func TestWaitSwitchedHandleWaitsForTheNewListing(t *testing.T) {
	w := wSetup(t)
	h := w.open(t)
	x, y := w.m.HeadLen+5*w.m.ChunkSize, w.m.HeadLen+9*w.m.ChunkSize
	w.promoteChunk(t, x)
	if _, errno := w.readAs(ctxPid(playerPid), h, x, 4096); errno != 0 {
		t.Fatalf("read before the rebuild: errno=%v", errno)
	}
	rebuildStub(t, w)
	w.promoteChunk(t, y) // the new stub and a new fill file
	if b, errno := w.readAs(ctxPid(playerPid), h, y, 4096); errno != 0 || !bytes.Equal(b, w.data[y:y+4096]) {
		t.Fatalf("read of the new stub's chunk: errno=%v zeros=%v", errno, isZeros(b))
	}
	type res struct {
		b []byte
		e syscall.Errno
	}
	done := make(chan res, 1)
	go func() { b, e := w.readAs(ctxPid(playerPid), h, x, 4096); done <- res{b, e} }()
	select {
	case r := <-done:
		t.Fatalf("read of a hole in the new stub returned errno=%v zeros=%v", r.e, isZeros(r.b))
	case <-time.After(400 * time.Millisecond):
	}
	w.promoteChunk(t, x)
	if r := <-done; r.e != 0 || !bytes.Equal(r.b, w.data[x:x+4096]) {
		t.Fatalf("after the new fill listed it: errno=%v zeros=%v", r.e, isZeros(r.b))
	}
}

// The fill file view tells a new fill file by its inode or a shorter size; a rebuild whose new
// fill file reuses the old inode number at the same length looks unchanged. A read waiting on
// the old stub must still notice the stub was replaced, follow it and read the new listing.
func TestWaitReplacedStubIsFollowedWhenTheFillFileLooksUnchanged(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.WaitTimeout = 3 * time.Second
	h := w.open(t)
	x, y := w.m.HeadLen+5*w.m.ChunkSize, w.m.HeadLen+9*w.m.ChunkSize
	if len(fmt.Sprint(x)) != len(fmt.Sprint(y)) {
		t.Fatal("the two offsets must list as lines of one length")
	}
	w.promoteChunk(t, x)
	if _, errno := w.readAs(ctxPid(playerPid), h, x, 4096); errno != 0 {
		t.Fatalf("read before the rebuild: errno=%v", errno)
	}
	replaceStub(t, w)
	sf, err := os.OpenFile(w.m.StubPath, os.O_WRONLY, 0)
	if err != nil {
		t.Fatal(err)
	}
	sf.WriteAt(w.data[y:y+w.m.ChunkSize], y)
	sf.Sync()
	sf.Close()
	ff, err := os.OpenFile(w.fillFile(), os.O_WRONLY|os.O_TRUNC, 0) // same inode, same length
	if err != nil {
		t.Fatal(err)
	}
	fmt.Fprintln(ff, y)
	ff.Close()
	b, errno := w.readAs(ctxPid(playerPid), h, y, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[y:y+4096]) {
		t.Fatalf("read of the new stub's chunk: errno=%v zeros=%v", errno, isZeros(b))
	}
}

// The promote finished under an open handle (the stub's inode became L), and the row was then
// offloaded again while the handle stayed open: the manifest is back and the stub is the file the
// handle holds, punched anew. The listing the handle kept names the chunk, which is a hole now:
// the read must get the bytes, never the zeros.
func TestWaitReoffloadUnderAnOpenHandleNeverServesTheHole(t *testing.T) {
	w := wSetup(t)
	w.s.cfg.NoFill = 200 * time.Millisecond
	h := w.open(t)
	off := w.m.HeadLen + 5*w.m.ChunkSize
	w.promoteChunk(t, off)
	if _, errno := w.readAs(ctxPid(playerPid), h, off, 4096); errno != 0 {
		t.Fatalf("read of the listed chunk: errno=%v", errno)
	}
	lib := filepath.Join(filepath.Dir(w.mdir), "L.mkv")
	if err := os.Link(w.m.StubPath, lib); err != nil {
		t.Fatal(err)
	}
	for _, p := range []string{filepath.Join(w.mdir, w.m.ID+".json"), w.fillFile(), w.m.StubPath} {
		if err := os.Remove(p); err != nil {
			t.Fatal(err)
		}
	}
	if b, errno := w.readAs(ctxPid(playerPid), h, off, 4096); errno != 0 || !bytes.Equal(b, w.data[off:off+4096]) {
		t.Fatalf("read after the promote finished: errno=%v", errno)
	}
	// Offloaded again: the manifest, the stub path on L's inode, then the middle punched out.
	writeManifest(t, w.mdir, w.m)
	if err := os.Link(lib, w.m.StubPath); err != nil {
		t.Fatal(err)
	}
	f, err := os.OpenFile(lib, os.O_WRONLY, 0)
	if err != nil {
		t.Fatal(err)
	}
	f.Truncate(w.m.HeadLen)
	f.Truncate(w.m.Size)
	f.WriteAt(w.data[w.m.MidEnd():], w.m.MidEnd())
	f.Sync()
	f.Close()
	b, errno := w.readAs(ctxPid(playerPid), h, off, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off:off+4096]) {
		t.Fatalf("read after the second offload: errno=%v zeros=%v", errno, isZeros(b))
	}
}
