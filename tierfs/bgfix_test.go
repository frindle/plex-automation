package tierfs

// Tests for the second review round of the reader-class and byte-budget work.

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
)

const (
	alignPid     = 7001
	mediainfoPid = 7003
	optimizePid  = 7006
	downloadPid  = 7007
)

var optimizeArgs = []string{"Plex Transcoder", "-i", "/data/movie.mkv", "-codec:0", "h264", "-f", "mp4", "/data/Plex Versions/Optimized for TV/movie.mp4"}
var downloadArgs = []string{"Plex Transcoder", "-i", "/data/movie.mkv", "-codec:0", "h264", "-f", "mp4", "/transcode/Sync/dl.mp4"}

// bgSetup is wSetup with a reader set that holds the ones this round is about.
func bgSetup(t *testing.T) *wEnv {
	t.Helper()
	w := wSetup(t)
	proc := fakeProc(t, map[uint32][2]string{
		scanPid:      {"Plex Media Scan", "1"},
		otherPid:     {"rsync", "1"},
		alignPid:     {"watch-align", "1"},
		7002:         {"ffprobe", "1"},
		mediainfoPid: {"mediainfo", "1"},
		7004:         {"Sonarr", "1"},
		7005:         {"Radarr", "1"},
		optimizePid:  {"Plex Transcoder", "100"},
		downloadPid:  {"Plex Transcoder", "100"},
		streamPid:    {"Plex Transcoder", "100"},
	})
	writeCmdline(t, proc, optimizePid, optimizeArgs)
	writeCmdline(t, proc, downloadPid, downloadArgs)
	writeCmdline(t, proc, streamPid, dashArgs)
	w.s.class = newClassifier(proc, DefaultBackgroundComms)
	return w
}

func (w *wEnv) spend() { w.s.bgBudget.Charge(1 << 40) }

// Blocker: with the budget spent, reading the head of an offloaded file must not write a want
// (the runner would promote the whole file from the provider with no budget).
func TestSpentBudgetHeadReadWritesNoWant(t *testing.T) {
	for _, limit := range []int64{-1, 1 << 20} { // TIERFS_BG_BYTES_PER_DAY=0, and a spent day
		w := bgSetup(t)
		w.s.bgBudget = newByteBudget(limit)
		w.spend()
		for _, pid := range []uint32{scanPid, otherPid, 7002, mediainfoPid, optimizePid} {
			h := w.open(t)
			for off := int64(0); off < w.m.HeadLen; off += 1 << 20 {
				if _, errno := w.readAs(ctxPid(pid), h, off, 1<<20); errno != 0 {
					t.Fatalf("pid %d: head read: %v", pid, errno)
				}
			}
		}
		if got := w.wants(t); len(got) != 0 {
			t.Fatalf("limit %d: background readers wrote wants %v", limit, got)
		}
		if w.rs.reqCount() != 0 {
			t.Fatalf("limit %d: %d remote requests with the budget spent", limit, w.rs.reqCount())
		}
	}
}

// A listed player still asks for the middle at the end of the head, and a Plex stream on its first read.
func TestHeadReadWantsStillWriteForPlayers(t *testing.T) {
	w := bgSetup(t)
	w.spend()
	h := w.open(t)
	if _, errno := w.readAs(ctxPid(streamPid), h, 0, 4096); errno != 0 {
		t.Fatal(errno)
	}
	if got := w.wants(t); len(got) != 1 {
		t.Fatalf("stream wants = %v", got)
	}
}

// Major: the budget is charged with what the remote sent, not what the reader got. A reader
// that takes 4 KiB from several far-apart places fetches a verified chunk (or more) at each.
func TestBudgetChargesFetchedBytes(t *testing.T) {
	w := bgSetup(t)
	w.s.bgBudget = newByteBudget(1 << 40)
	h := w.open(t)
	var delivered int64
	for i := int64(0); i < 4; i++ {
		off := w.m.HeadLen + (i*10+1)*w.m.ChunkSize
		if _, errno := w.readAs(ctxPid(scanPid), h, off, 4096); errno != 0 {
			t.Fatal(errno)
		}
		delivered += 4096
	}
	if used := w.s.bgBudget.Used(); used < 4*w.m.ChunkSize {
		t.Fatalf("charged %d for %d delivered; the remote sent at least four chunks (%d)", used, delivered, 4*w.m.ChunkSize)
	}
}

// With a small budget a seeking reader is stopped after its first fetch: the stream cannot run on.
func TestBudgetStopsReadAheadAndSeeks(t *testing.T) {
	w := bgSetup(t)
	w.s.bgBudget = newByteBudget(1 << 20)
	h := w.open(t)
	if _, errno := w.readAs(ctxPid(scanPid), h, w.m.HeadLen+w.m.ChunkSize, 4096); errno != 0 {
		t.Fatal(errno)
	}
	time.Sleep(300 * time.Millisecond) // a stream that ignored the budget would be far ahead by now
	used := w.s.bgBudget.Used()
	if used > 2*w.m.ChunkSize {
		t.Fatalf("a 1 MiB budget let %d bytes through", used)
	}
	reqs := w.rs.reqCount()
	for _, pid := range []uint32{scanPid, otherPid} {
		if _, errno := w.readAs(ctxPid(pid), h, w.m.HeadLen+30*w.m.ChunkSize, 4096); errno != syscall.EIO {
			t.Fatalf("pid %d: %v, want EIO", pid, errno)
		}
	}
	if w.rs.reqCount() != reqs {
		t.Fatal("a refused read opened a remote stream")
	}
}

// The pre-warm stream of a background reader is charged too.
func TestPrewarmIsCharged(t *testing.T) {
	w := bgSetup(t)
	w.s.bgBudget = newByteBudget(1 << 40)
	h := w.open(t)
	if _, errno := w.readAs(ctxPid(scanPid), h, w.m.HeadLen-4096, 4096); errno != 0 {
		t.Fatal(errno)
	}
	waitFor(t, 5*time.Second, "the pre-warm fetch to be charged", func() bool { return w.s.bgBudget.Used() >= w.m.ChunkSize })
}

// The live switch's audio match is not refused when a backup has spent the day's budget.
func TestWatchAlignIsNotBudgeted(t *testing.T) {
	w := bgSetup(t)
	w.spend()
	h := w.open(t)
	off := w.m.HeadLen + 3*w.m.ChunkSize
	b, errno := w.readAs(ctxPid(alignPid), h, off, 4096)
	if errno != 0 || !bytes.Equal(b, w.data[off:off+4096]) {
		t.Fatalf("watch-align read with the budget spent: %v", errno)
	}
	if len(w.wants(t)) != 0 {
		t.Error("watch-align wrote a want")
	}
	used := w.s.bgBudget.Used()
	w.readAs(ctxPid(alignPid), h, off+5*w.m.ChunkSize, 4096)
	if w.s.bgBudget.Used() != used {
		t.Error("watch-align was charged")
	}
}

// Optimize is a background job; a download or sync conversion is a stream. Code, README and this test agree.
func TestClassifierOptimizeIsBackgroundDownloadIsStream(t *testing.T) {
	w := bgSetup(t)
	c := w.s.class
	for pid, want := range map[uint32]readerKind{optimizePid: readerBackground, downloadPid: readerStream, streamPid: readerStream,
		alignPid: readerAlign} {
		if got := c.kind(ctxPid(pid)); got != want {
			t.Errorf("pid %d: kind = %v, want %v", pid, got, want)
		}
	}
	if !analysisJob(optimizeArgs) || analysisJob(downloadArgs) {
		t.Error("analysisJob: optimize must be a job, a download must not")
	}
}

// An Optimize read of a whole offloaded file neither promotes nor outruns the budget.
func TestOptimizeReadIsBudgetedAndWritesNoWant(t *testing.T) {
	w := bgSetup(t)
	w.s.bgBudget = newByteBudget(1 << 20)
	h := w.open(t)
	off := w.m.HeadLen + 2*w.m.ChunkSize
	if _, errno := w.readAs(ctxPid(optimizePid), h, off, 4096); errno != 0 {
		t.Fatal(errno)
	}
	if _, errno := w.readAs(ctxPid(optimizePid), h, off+20*w.m.ChunkSize, 4096); errno != syscall.EIO {
		t.Fatalf("second read past the budget: %v, want EIO", errno)
	}
	if len(w.wants(t)) != 0 {
		t.Error("optimize wrote a want")
	}
}

// pid 0 is a request from another pid namespace: unknown, so never a player.
func TestPidZeroIsNotAPlayer(t *testing.T) {
	w := bgSetup(t)
	if k := w.s.class.kind(ctxPid(0)); k != readerOther {
		t.Fatalf("pid 0: kind = %v", k)
	}
}

// C21, second half: arr readers read head and tail from local bytes and never promote.
func TestArrReadersReadHeadAndTailLocally(t *testing.T) {
	for _, c := range []struct {
		name string
		pid  uint32
	}{{"ffprobe", 7002}, {"mediainfo", mediainfoPid}, {"Sonarr", 7004}, {"Radarr", 7005}} {
		t.Run(c.name, func(t *testing.T) {
			w := bgSetup(t)
			h := w.open(t)
			for _, r := range [][2]int64{{0, 1 << 20}, {w.m.HeadLen - 2<<20, 2 << 20}, {w.m.Size - w.m.TailLen, 1 << 20}, {w.m.Size - 4096, 4096}} {
				b, errno := w.readAs(ctxPid(c.pid), h, r[0], r[1])
				if errno != 0 || !bytes.Equal(b, w.data[r[0]:r[0]+r[1]]) {
					t.Fatalf("read %v: errno %v", r, errno)
				}
			}
			if got := w.wants(t); len(got) != 0 {
				t.Fatalf("%s wrote wants %v", c.name, got)
			}
		})
	}
}

// U7 (tierfs half): a player waiting on a promote that lists nothing gets the bytes from the
// remote after the stall time, not EIO after the long wait.
func TestPlayerWaitFallsBackToRemoteWhenPromoteStalls(t *testing.T) {
	w := bgSetup(t)
	w.s.cfg.FillStall = 300 * time.Millisecond
	w.s.cfg.WaitTimeout = 30 * time.Second
	h := w.open(t)
	off := w.m.HeadLen + 7*w.m.ChunkSize
	start := time.Now()
	b, errno := w.readAs(ctxPid(streamPid), h, off+100, 8192)
	if errno != 0 || !bytes.Equal(b, w.data[off+100:off+100+8192]) {
		t.Fatalf("errno %v", errno)
	}
	if el := time.Since(start); el > 5*time.Second {
		t.Errorf("took %v", el)
	}
	if got := w.wants(t); len(got) == 0 {
		t.Error("the want must still go out, for a runner that comes back")
	}
	if w.s.m.FillStalls.Load() != 1 || w.s.m.BytesRemote.Load() < 8192 || w.s.m.BytesLocal.Load() != 0 {
		t.Errorf("stalls %d remote %d local %d", w.s.m.FillStalls.Load(), w.s.m.BytesRemote.Load(), w.s.m.BytesLocal.Load())
	}
	// The next read does not wait out the stall again.
	start = time.Now()
	off2 := off + 3*w.m.ChunkSize
	if b, errno := w.readAs(ctxPid(streamPid), h, off2, 4096); errno != 0 || !bytes.Equal(b, w.data[off2:off2+4096]) {
		t.Fatalf("second read errno %v", errno)
	}
	if el := time.Since(start); el > 250*time.Millisecond {
		t.Errorf("second read waited %v", el)
	}
	// Once the promote lists a chunk again, reads come from the stub.
	w.promoteChunk(t, off2+w.m.ChunkSize)
	local := w.s.m.BytesLocal.Load()
	if _, errno := w.readAs(ctxPid(streamPid), h, off2+w.m.ChunkSize, 4096); errno != 0 || w.s.m.BytesLocal.Load() != local+4096 {
		t.Fatalf("read after the promote moved again: errno %v", errno)
	}
}

// A promote that is moving is never cut short by the stall time.
func TestPlayerWaitKeepsWaitingWhileThePromoteMoves(t *testing.T) {
	w := bgSetup(t)
	w.s.cfg.FillStall = 1500 * time.Millisecond
	h := w.open(t)
	off := w.m.HeadLen + 9*w.m.ChunkSize
	done := make(chan syscall.Errno, 1)
	go func() { _, e := w.readAs(ctxPid(streamPid), h, off, 4096); done <- e }()
	for i := int64(0); i < 6; i++ { // a line every 300 ms keeps the wait alive past the stall time
		time.Sleep(300 * time.Millisecond)
		w.promoteChunk(t, w.m.HeadLen+i*w.m.ChunkSize)
	}
	w.promoteChunk(t, off)
	if e := <-done; e != 0 {
		t.Fatal(e)
	}
	if w.rs.reqCount() != 0 || w.s.m.FillStalls.Load() != 0 {
		t.Errorf("requests %d stalls %d", w.rs.reqCount(), w.s.m.FillStalls.Load())
	}
}

// Minor: between the rebuilt stub's rename and the old fill file's removal the fill file lists
// chunks the new inode lacks. The player waits; it does not get EIO.
func TestPlayerWaitsThroughRenameBeforeFillRemoval(t *testing.T) {
	w := bgSetup(t)
	h := w.open(t)
	off := w.m.HeadLen + 4*w.m.ChunkSize
	w.promoteChunk(t, off) // listed, and in the old inode
	if _, errno := w.readAs(ctxPid(streamPid), h, off, 4096); errno != 0 {
		t.Fatal(errno)
	}
	// The promote renames a rebuilt sparse stub over the path, but the old fill file is still there.
	tmp := w.m.StubPath + ".new"
	nf, _ := os.Create(tmp)
	nf.Truncate(w.m.Size)
	nf.WriteAt(w.data[:w.m.HeadLen], 0)
	nf.WriteAt(w.data[w.m.Size-w.m.TailLen:], w.m.Size-w.m.TailLen)
	nf.Close()
	if err := os.Rename(tmp, w.m.StubPath); err != nil {
		t.Fatal(err)
	}
	type res struct {
		b []byte
		e syscall.Errno
	}
	done := make(chan res, 1)
	go func() { b, e := w.readAs(ctxPid(streamPid), h, off, 4096); done <- res{b, e} }()
	select {
	case r := <-done:
		t.Fatalf("returned at once with errno %v while the new stub has a hole", r.e)
	case <-time.After(400 * time.Millisecond):
	}
	os.Remove(filepath.Join(w.mdir, w.m.ID+".fill"))
	w.promoteChunk(t, off)
	r := <-done
	if r.e != 0 || !bytes.Equal(r.b, w.data[off:off+4096]) {
		t.Fatalf("errno %v, equal=%v", r.e, bytes.Equal(r.b, w.data[off:off+4096]))
	}
}

// Minor: a chunk is looked at for holes once per fd, not on every read.
func TestExactHoleCheckIsRememberedPerChunk(t *testing.T) {
	w := bgSetup(t)
	h := w.open(t)
	off := w.m.HeadLen + 2*w.m.ChunkSize
	w.promoteChunk(t, off)
	for i := 0; i < 3; i++ {
		if _, errno := w.readAs(ctxPid(streamPid), h, off+int64(i)*4096, 4096); errno != 0 {
			t.Fatal(errno)
		}
	}
	h.okMu.Lock()
	_, ok := h.okChunks[h.stubFile()][off]
	h.okMu.Unlock()
	if !ok {
		t.Fatal("the chunk was not remembered as whole")
	}
}

// Nit: bytes a player gets from the remote after the stub's name is gone are remote bytes.
func TestStubGoneReadCountsAsRemote(t *testing.T) {
	w := bgSetup(t)
	h := w.open(t)
	mid := w.m.HeadLen + 5*w.m.ChunkSize
	os.Remove(filepath.Join(w.mdir, w.m.ID+".json"))
	os.Remove(w.m.StubPath)
	if _, errno := w.readAs(ctxPid(streamPid), h, mid, 4096); errno != 0 {
		t.Fatal(errno)
	}
	if w.s.m.BytesLocal.Load() != 0 || w.s.m.BytesRemote.Load() != 4096 {
		t.Fatalf("local %d remote %d", w.s.m.BytesLocal.Load(), w.s.m.BytesRemote.Load())
	}
	if countEv(readEvents(t, w.events), "remote_read") != 1 {
		t.Error("want one remote_read event")
	}
}

// Minor: a demoted stream is frozen: it fetches no more than the piece already in flight.
func TestFrozenStreamFetchesNothingMore(t *testing.T) {
	data := randomData(streamTestSize, 5)
	rs := newRangeServer(t, data)
	r := newTestRemote(t, rs, func(c *RemoteConfig) { c.ReadAhead = 64 << 20 })
	s := r.newVerifiedStream("x", testRemote, 0, streamTestSize, nil)
	defer s.Close()
	s.freeze()
	time.Sleep(600 * time.Millisecond)
	s.mu.Lock()
	end := s.end
	s.mu.Unlock()
	if end > 2*unitSize {
		t.Fatalf("a frozen stream fetched %d bytes", end)
	}
	s.unfreeze()
	waitFor(t, 5*time.Second, "an unfrozen stream to fetch", func() bool {
		s.mu.Lock()
		defer s.mu.Unlock()
		return s.end > 4*unitSize
	})
}

// U4 repro: a pending manifest whose real media holds a zero run gave EIO to every reader.
func TestPendingManifestWithRealZeroRunIsServed(t *testing.T) {
	data := randomData(200<<20+777, 41)
	zeroLo := int64(60 << 20)
	for i := zeroLo; i < zeroLo+(256<<10); i++ {
		data[i] = 0
	}
	rs := newRangeServer(t, data)
	e := rvSetup(t, data, rs.URL, nil, func(m *Manifest) { m.Pending, m.ChunksB3 = true, "" })
	h := e.open(t)
	for _, off := range []int64{zeroLo - 4096, zeroLo + 1000, zeroLo + (200 << 10)} {
		b, errno := e.read(h, off, 8192)
		if errno != 0 || !bytes.Equal(b, data[off:off+8192]) {
			t.Fatalf("offset %d: errno %v", off, errno)
		}
	}
}

func TestSecondaryStreamNotFetchingWhileFrozenAtHandleLevel(t *testing.T) {
	w := bgSetup(t)
	h := w.open(t)
	a := w.m.HeadLen + w.m.ChunkSize
	if _, errno := w.readAs(ctxPid(scanPid), h, a, 4096); errno != 0 {
		t.Fatal(errno)
	}
	h.mu.Lock()
	first := h.st
	h.demoteStream()
	h.mu.Unlock()
	time.Sleep(300 * time.Millisecond)
	first.mu.Lock()
	end1 := first.end
	first.mu.Unlock()
	time.Sleep(300 * time.Millisecond)
	first.mu.Lock()
	end2 := first.end
	first.mu.Unlock()
	if end1 != end2 {
		t.Fatalf("a demoted stream kept fetching: %d -> %d", end1, end2)
	}
}

var _ = fmt.Sprint
var _ = strings.Contains
